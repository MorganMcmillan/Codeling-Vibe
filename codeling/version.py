"""A fingerprint of the backend code. The daemon records it at startup; the TUI compares it with the files on disk,
so a daemon that was started before the code changed is reported instead of silently running old behaviour."""
import hashlib
from pathlib import Path

BACKEND = ("agent.py", "daemon.py", "mcp_server.py", "locks.py", "version.py")


def code_stamp() -> str:
    h = hashlib.sha1()
    for name in BACKEND:
        h.update((Path(__file__).parent / name).read_bytes())
    return h.hexdigest()[:10]
