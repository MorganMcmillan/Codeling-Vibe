import asyncio
import shutil
import socket
import sys
import textwrap


from codeling.app import CodelingApp
from codeling.launch import Launcher, is_up

FAKE_LLAMA = textwrap.dedent('''
    import sys
    from http.server import BaseHTTPRequestHandler, HTTPServer
    port = int(sys.argv[sys.argv.index("--port") + 1])
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
        def log_message(self, *a): pass
    HTTPServer(("localhost", port), H).serve_forever()
''')


def free_port():
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


async def test_a_local_executor_starts_the_local_server_when_a_cloud_model_is_in_use(tmp_path, monkeypatch):
    import codeling.launch as launch
    monkeypatch.setattr(launch, "models", lambda: [dict(id="default", label="A", args=["--a"], thinks=False), dict(id="c", label="C", args=[], thinks=True, cloud=True)])
    root, llama = project(tmp_path)
    L = Launcher(root, free_port(), free_port(), llama=llama, model="c")
    try:
        assert (await L.start())[-1][0].startswith("using C") and "model" not in L.procs  # cloud: no local server yet
        msgs = await L.ensure_local()
        assert "--a" in L.procs["model"].args and "A" in msgs[0][0]
        first = L.procs["model"]
        assert await L.ensure_local() == [] and L.procs["model"] is first  # already running: nothing to do
    finally:
        L.stop()


def project(tmp_path):
    root = tmp_path / "proj"
    shutil.copytree("sample_project", root)
    fake = tmp_path / "fake_llama.py"
    fake.write_text(FAKE_LLAMA)
    return root, [sys.executable, str(fake)]


async def until_down(port, secs=10):
    for _ in range(secs * 10):
        if not is_up(port):
            return True
        await asyncio.sleep(0.1)
    return False


async def test_launcher_starts_both_waits_for_the_model_and_stops_only_what_it_started(tmp_path):
    root, llama = project(tmp_path)
    dp, mp = free_port(), free_port()
    L = Launcher(root, dp, mp, llama=llama)
    try:
        msgs = await L.start()
        assert is_up(dp) and set(L.procs) == {"daemon", "model"} and any("daemon started" in m for m, _ in msgs)
        assert await L.model_ready(give_up=20) is None  # the model server answers /health
    finally:
        L.stop()
    assert await until_down(dp) and await until_down(mp) and not L.procs  # both gone, daemon's tool server with them


async def test_a_server_that_is_already_running_is_reused_and_left_alone(tmp_path):
    root, llama = project(tmp_path)
    mp = free_port()
    other = await asyncio.start_server(lambda r, w: w.close(), "localhost", mp)  # someone else's model server
    L = Launcher(root, free_port(), mp, llama=llama)
    try:
        msgs = await L.start()
        assert "model" not in L.procs and any("already running" in m for m, _ in msgs)
    finally:
        L.stop()
    assert is_up(mp)  # not ours, not stopped
    other.close()


def test_models_are_the_default_plus_cached_gguf_files(monkeypatch, tmp_path):
    import codeling.launch as launch
    hub = tmp_path / "hub"
    for repo, files in {"acme--tiny-GGUF": ["tiny-q4.gguf", "mmproj-tiny.gguf", "big-00001-of-00002.gguf", "big-00002-of-00002.gguf"],
                        "ggml-org--SmolLM3-3B-GGUF": ["SmolLM3-Q4_K_M.gguf"],
                        "Qwen--Qwen2.5-Coder-7B-Instruct-GGUF": ["qwen2.5-coder-7b-instruct-q4_k_m-00001-of-00002.gguf"]}.items():
        d = hub / f"models--{repo}" / "snapshots" / "abc"
        d.mkdir(parents=True)
        for f in files:
            (d / f).write_text("")
    monkeypatch.setattr(launch, "HF_CACHE", hub)
    monkeypatch.delenv("CODELING_LLAMA_ARGS", raising=False)
    ms = [m for m in launch.models() if not m.get("cloud")]  # the cloud models come after the local ones
    assert [m["label"] for m in ms] == ["Qwen2.5-Coder-7B-Instruct Q4_K_M (default)", "acme/tiny-GGUF: big-00001-of-00002.gguf",  # later shards, projectors and the default's own file are not listed
                                        "acme/tiny-GGUF: tiny-q4.gguf", "ggml-org/SmolLM3-3B-GGUF: SmolLM3-Q4_K_M.gguf"]
    assert ms[0]["args"][:2] == ["-hf", launch.DEFAULT_MODEL] and ms[0]["thinks"] is False
    smol = ms[-1]
    assert smol["thinks"] and "--chat-template-file" in smol["args"] and smol["args"][0] == "-m"  # SmolLM3 gets its template and thinking
    assert "--chat-template-file" not in ms[2]["args"] and not ms[2]["thinks"]
    assert launch.pick_model("nonsense")["id"] == "default" and launch.pick_model(smol["id"]) == smol
    monkeypatch.setenv("CODELING_LLAMA_ARGS", "-m /x.gguf --jinja")
    ms = launch.models()
    assert ms[0]["id"] == "custom" and ms[0]["args"] == ["-m", "/x.gguf", "--jinja"] and launch.pick_model(None)["id"] == "custom"  # the custom one becomes the default


def test_llama_binary_is_found_or_explained(monkeypatch, tmp_path):
    from codeling.launch import llama_binary
    monkeypatch.setenv("CODELING_LLAMA", str(tmp_path / "missing"))
    assert llama_binary() is None
    exe = tmp_path / "llama"
    exe.write_text("")
    monkeypatch.setenv("CODELING_LLAMA", str(exe))
    assert llama_binary() == [str(exe)]


async def test_switching_models_restarts_only_a_server_we_started(tmp_path, monkeypatch):
    import codeling.launch as launch
    monkeypatch.setattr(launch, "models", lambda: [dict(id="default", label="A", args=["--a"], thinks=False), dict(id="b", label="B", args=["--b"], thinks=False), dict(id="c", label="C", args=[], thinks=True, cloud=True)])
    root, llama = project(tmp_path)
    mp = free_port()
    L = Launcher(root, free_port(), mp, llama=llama)
    try:
        await L.start()
        first = L.procs["model"]
        assert await L.model_ready(give_up=20) is None
        msgs = await L.switch_model("b")
        assert L.model == "b" and L.procs["model"] is not first and first.poll() is not None  # the old one is gone, a new one runs
        assert "--b" in L.procs["model"].args and "B" in msgs[0][0]
        assert await L.model_ready(give_up=20) is None
        local = L.procs["model"]
        msgs = await L.switch_model("c")  # a cloud planner: the local server stays up for a local executor
        assert L.model == "c" and L.procs["model"] is local and local.poll() is None and "keeps running" in msgs[0][0]
    finally:
        L.stop()
    other = await asyncio.start_server(lambda r, w: w.close(), "localhost", (mp := free_port()))  # a server somebody else started
    M = Launcher(root, free_port(), mp, llama=llama)
    msgs = await M.switch_model("b")
    assert "model" not in M.procs and "not started by Codeling" in msgs[0][0] and is_up(mp)  # refused, and theirs is untouched
    other.close()


async def test_the_tui_starts_the_daemon_and_model_itself_and_stops_them_on_exit(tmp_path):
    root, llama = project(tmp_path)
    dp, mp = free_port(), free_port()
    L = Launcher(root, dp, mp, llama=llama)
    app = CodelingApp(f"ws://localhost:{dp}", settings_path=tmp_path / "s.json", launcher=L, root=root)
    async with app.run_test(size=(140, 50)) as pilot:
        for _ in range(300):  # daemon startup (and the file list over the socket) takes a few seconds
            if app.query_one("#files").option_count:
                break
            await pilot.pause(0.1)
        assert app.query_one("#files").option_count > 0
        for _ in range(100):
            if any("model server ready" in str(w.render()) for w in app.main.query("#log Static")):
                break
            await pilot.pause(0.2)
        assert any("model server ready" in str(w.render()) for w in app.main.query("#log Static"))
    assert await until_down(dp) and await until_down(mp)


async def test_warns_when_a_reused_daemon_serves_another_folder(tmp_path):
    from codeling.daemon import Daemon
    import websockets
    other = tmp_path / "other"
    shutil.copytree("sample_project", other)
    d = Daemon(other, object())
    async with websockets.serve(d.serve, "localhost", 0) as srv:
        app = CodelingApp(f"ws://localhost:{srv.sockets[0].getsockname()[1]}", settings_path=tmp_path / "s.json", root=tmp_path / "mine")
        async with app.run_test(size=(140, 50)) as pilot:
            for _ in range(100):
                if any("This daemon serves" in str(w.render()) for w in app.main.query("#log Static")):
                    break
                await pilot.pause(0.1)
            assert any("This daemon serves" in str(w.render()) and str(other) in str(w.render()) for w in app.main.query("#log Static"))
