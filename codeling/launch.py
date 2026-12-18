"""Starts what the TUI needs for one project directory: the model server (llama-server) and the daemon.
Only processes started here are ever stopped. If a port is already serving, that server is reused and left running.

Environment:
  CODELING_LLAMA       the llama-server binary (default: llama-server on PATH, else ~/bin/llama/llama-server)
  CODELING_LLAMA_ARGS  all its arguments except --port; adds a "custom" model that becomes the default,
                       e.g. "-m /models/x.gguf --jinja -c 8192"
The models offered in settings are the default (Qwen2.5-Coder-7B, fetched by llama-server if not cached) plus every .gguf in the Hugging Face cache.
"""
import atexit
import glob
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx

from codeling.cloud import CLOUD_MODELS

PKG_PARENT = Path(__file__).resolve().parent.parent  # the folder that holds the codeling package
HF_CACHE = Path.home() / ".cache/huggingface/hub"
DEFAULT_MODEL = "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF:Q4_K_M"
SMOLLM3_TEMPLATE = str(PKG_PARENT / "codeling/smollm3-tools.jinja")


def is_up(port, host="localhost"):
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def models():
    """The models the user can pick: [{id, label, args, thinks}]. args are llama-server arguments without --port; thinks = has a thinking mode."""
    out = []
    if custom := os.environ.get("CODELING_LLAMA_ARGS"):
        out.append(dict(id="custom", label="custom (CODELING_LLAMA_ARGS)", args=shlex.split(custom), thinks=False))
    out.append(dict(id="default", label="Qwen2.5-Coder-7B-Instruct Q4_K_M (default)", args=["-hf", DEFAULT_MODEL, "--jinja", "-c", "8192"], thinks=False))
    for f in sorted(glob.glob(str(HF_CACHE / "models--*/snapshots/*/*.gguf"))):
        name = Path(f).name
        shard = re.search(r"-(\d+)-of-\d+\.gguf$", name)
        if "mmproj" in name or (shard and int(shard.group(1)) != 1):  # a vision projector, or a later piece of a split model (llama loads the rest itself)
            continue
        repo = Path(f).parents[2].name.removeprefix("models--").replace("--", "/")
        if repo == "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF" and "q4_k_m" in name.lower():
            continue  # that is the default entry
        smol = "smollm3" in f.lower()
        args = ["-m", f, "--jinja", *(["--chat-template-file", SMOLLM3_TEMPLATE] if smol else []), "-c", "8192"]
        out.append(dict(id=f, label=f"{repo}: {name}", args=args, thinks=smol))
    return out + CLOUD_MODELS


def pick_model(model_id):
    entries = models()
    return next((e for e in entries if e["id"] == model_id), next(e for e in entries if not e.get("cloud")))


def llama_binary():
    """The llama-server command as a list, or None."""
    binary = os.environ.get("CODELING_LLAMA") or shutil.which("llama-server") or str(Path.home() / "bin/llama/llama-server")
    return [binary] if Path(binary).exists() or shutil.which(binary) else None


class Launcher:
    def __init__(self, root, daemon_port=8765, model_port=8080, llama=None, model=None):
        self.root, self.daemon_port, self.model_port = Path(root).resolve(), daemon_port, model_port
        self.llama = llama  # the server command, for tests; else worked out from the environment
        self.model = model  # id of the chosen model (see models()); None = the default
        self.last_local = None  # the last local model chosen, for a local executor while a cloud model is in use; None = the default
        self.logs = Path(tempfile.mkdtemp(prefix="codeling-"))
        self.procs: dict[str, subprocess.Popen] = {}  # only what we started
        atexit.register(self.stop)

    def _spawn(self, name, cmd):
        log = open(self.logs / f"{name}.log", "wb")
        self.procs[name] = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=PKG_PARENT,
                                            env={**os.environ, "PYTHONPATH": str(PKG_PARENT)}, start_new_session=True)  # own session: a Ctrl+C in the terminal does not hit it

    async def start(self):
        """Starts the daemon and the model server unless they are already up. Returns [(message, style)] to show the user."""
        import asyncio
        out = []
        if is_up(self.daemon_port):
            out.append((f"daemon already running on port {self.daemon_port}; using it", "yellow"))
        else:
            self._spawn("daemon", [sys.executable, "-m", "codeling.daemon", str(self.root), "--port", str(self.daemon_port), "--model", f"http://localhost:{self.model_port}"])
            for _ in range(100):  # up to 20 s
                if is_up(self.daemon_port) or self.procs["daemon"].poll() is not None:
                    break
                await asyncio.sleep(0.2)
            out.append((f"daemon started for {self.root} (log: {self.logs / 'daemon.log'})" if is_up(self.daemon_port)
                        else f"the daemon did not start; see {self.logs / 'daemon.log'}", "dim" if is_up(self.daemon_port) else "bold red"))
        if is_up(self.model_port):
            out.append((f"a model server is already running on port {self.model_port}; using it", "yellow"))
        else:
            out += self._start_model()
        return out

    def _start_model(self, local=False):
        binary = self.llama or llama_binary()
        if binary is None:
            return [("model server not started: no llama-server found; set CODELING_LLAMA", "bold red")]
        entry = pick_model(self.model)
        if local and entry.get("cloud"):  # a local executor while a cloud model is in use
            entry = pick_model(self.last_local)
        if entry.get("cloud"):
            return [(f"using {entry['label']}; no local model server needed", "dim")]
        self._spawn("model", [*binary, *entry["args"], "--port", str(self.model_port)])
        return [(f"model server starting with {entry['label']}; it can take a while to load (log: {self.logs / 'model.log'})", "dim")]

    async def switch_model(self, model_id):
        """Restarts the model server we started with another model. A server we did not start is left alone."""
        self.model = model_id
        entry = pick_model(model_id)
        if not entry.get("cloud"):
            self.last_local = model_id
        if entry.get("cloud"):  # the local server keeps running, so a plan can still pick "local model" as its executor
            return [(f"using {entry['label']}; the local model server keeps running for local executors", "dim")]
        if (p := self.procs.get("model")) is None:
            if is_up(self.model_port):
                return [(f"can't switch models: the server on port {self.model_port} was not started by Codeling. Stop it, then restart Codeling.", "bold red")]
        else:
            self._kill(p)
            del self.procs["model"]
        return self._start_model()

    async def ensure_local(self):
        """A local executor was chosen: start the local model server unless one is up (ours or somebody else's). Returns [(message, style)]."""
        if "model" in self.procs or is_up(self.model_port):
            return []
        return self._start_model(local=True)

    async def model_ready(self, give_up=1800):
        """Waits until the model server we started answers /health. Returns None when ready, else why not."""
        import asyncio
        async with httpx.AsyncClient(timeout=2) as c:
            for _ in range(give_up):
                if (p := self.procs.get("model")) and p.poll() is not None:
                    return f"the model server exited (code {p.returncode}); see {self.logs / 'model.log'}"
                try:
                    if (await c.get(f"http://localhost:{self.model_port}/health")).status_code == 200:
                        return None
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(1)
        return "the model server did not become ready"

    @staticmethod
    def _kill(p):  # each started process leads its own group (start_new_session), so its children (the daemon's tool server) go too
        def signal_group(sig):
            try:
                os.killpg(p.pid, sig)
            except ProcessLookupError:
                pass

        if p.poll() is None:
            signal_group(signal.SIGTERM)
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            signal_group(signal.SIGKILL)

    def stop(self):
        for p in list(self.procs.values()):
            self._kill(p)
        self.procs.clear()
