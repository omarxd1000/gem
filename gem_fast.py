"""Stdlib-only fast client for gemd.py with transparent fallback to gem_cli_v2.py."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
_VENV_CAND = APP_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
VENV_PY = str(_VENV_CAND) if _VENV_CAND.exists() else sys.executable
V2_SCRIPT = str(APP_DIR / "gem_cli_v2.py")
DAEMON_SCRIPT = str(APP_DIR / "gemd.py")
SOCK_PATH = Path.home() / ".cache" / "gemini-web" / "gemd.sock"
CONFIG_PATH = Path.home() / ".config" / "gemini-web" / "config.json"

_FALLBACK_FLAGS = {
    "-i",
    "--interactive",
    "-a",
    "--agent",
    "--compare",
    "--multi",
    "--setup",
    "--from-browser",
    "--from-brave",
    "--models",
    "-f",
    "--file",
    "-v",
    "--verbose",
    "--no-stream",
    "-h",
    "--help",
    "--version",
    "--resume",
    "--sessions",
}

_TASK_CUES = (
    "run ",
    "bash",
    "file",
    "read",
    "write",
    "edit",
    "create",
    "build",
    "fix",
    "make",
    "open",
    "list",
    "check",
    "find",
    "search",
    "delete",
    "install",
    "move",
    "sort",
    "test",
    "debug",
    "git",
    "code",
    "script",
    "app",
    "gui",
    "python",
    "http",
    "ssh",
    "@",
    "/",
    "./",
    "~/",
    "`",
)


def _exec_v2() -> None:
    if os.name == "nt":
        raise SystemExit(subprocess.call([VENV_PY, V2_SCRIPT, *sys.argv[1:]]))
    os.execv(VENV_PY, [VENV_PY, V2_SCRIPT, *sys.argv[1:]])


def _load_cfg() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _connect_daemon(timeout: float = 2.0) -> socket.socket | None:
    if not SOCK_PATH.exists():
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(str(SOCK_PATH))
        return s
    except OSError:
        s.close()
        return None


def _ensure_daemon() -> socket.socket | None:
    s = _connect_daemon(timeout=60.0)
    if s is not None:
        return s
    try:
        subprocess.Popen(
            [VENV_PY, DAEMON_SCRIPT],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None
    deadline = time.monotonic() + 3.5
    while time.monotonic() < deadline:
        s = _connect_daemon(timeout=60.0)
        if s is not None:
            return s
        time.sleep(0.05)
    return None


def _cmd_status() -> int:
    if os.name == "nt" or not hasattr(socket, "AF_UNIX"):
        print("gemd: unsupported on Windows (direct mode)")
        return 0
    s = _connect_daemon(timeout=2.0)
    if s is None:
        print("gemd: stopped")
        return 0
    try:
        s.sendall(b'{"cmd":"ping"}\n')
        line = s.makefile("r", encoding="utf-8").readline()
        data = json.loads(line) if line else {}
        print(f"gemd: running (pid={data.get('pid', '?')})")
    except Exception:
        print("gemd: stopped")
    finally:
        s.close()
    return 0


def _cmd_stop() -> int:
    if os.name == "nt" or not hasattr(socket, "AF_UNIX"):
        print("gemd: unsupported on Windows (direct mode)")
        return 0
    s = _connect_daemon(timeout=2.0)
    if s is None:
        print("gemd: already stopped")
        return 0
    try:
        s.sendall(b'{"cmd":"stop"}\n')
        s.makefile("r", encoding="utf-8").readline()
        print("gemd: stopped")
    except Exception:
        print("gemd: stopped")
    finally:
        s.close()
    return 0


def _parse_fast_args(argv: list[str]) -> tuple[bool, str | None, bool, bool, str]:
    """Return (eligible, model, raw, no_agent, cli_prompt)."""
    model = None
    raw = os.environ.get("GEM_RAW") == "1"
    no_agent = False
    pos: list[str] = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _FALLBACK_FLAGS or a.startswith("--compare=") or a.startswith("--file=") or a.startswith("--from-browser="):
            return False, None, False, False, ""
        if a in ("-m", "--model"):
            if i + 1 >= len(argv):
                return False, None, False, False, ""
            model = argv[i + 1]
            i += 2
            continue
        if a.startswith("--model="):
            model = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--raw":
            raw = True
            i += 1
            continue
        if a == "--no-agent":
            no_agent = True
            i += 1
            continue
        if a.startswith("-"):
            return False, None, False, False, ""
        pos.append(a)
        i += 1
    return True, model, raw, no_agent, " ".join(pos).strip()


def main() -> int:
    argv = sys.argv[1:]
    if argv == ["--daemon-status"]:
        return _cmd_status()
    if argv == ["--daemon-stop"]:
        return _cmd_stop()

    if os.name == "nt" or not hasattr(socket, "AF_UNIX"):
        _exec_v2()

    cfg = _load_cfg()
    if not cfg.get("daemon_enabled", True):
        _exec_v2()

    ok, model, raw, no_agent, cli_prompt = _parse_fast_args(argv)
    if not ok:
        _exec_v2()

    piped = ""
    if not sys.stdin.isatty():
        piped = sys.stdin.read().strip()
    prompt = f"{cli_prompt}\n\n{piped}" if (cli_prompt and piped) else (cli_prompt or piped)
    if not prompt:
        _exec_v2()

    low_p = prompt.lower().strip()
    casual = len(low_p) < 60 and not any(c in low_p for c in _TASK_CUES)
    qualifies = no_agent or raw or casual or (not cfg.get("agent_default", True))
    if not qualifies:
        _exec_v2()

    s = _ensure_daemon()
    if s is None:
        _exec_v2()

    printed = False
    try:
        req = {"prompt": prompt, "model": model, "stream": True}
        s.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        reader = s.makefile("r", encoding="utf-8", errors="replace")
        for line in reader:
            line = line.strip()
            if not line:
                continue
            msg = json.loads(line)
            mtype = msg.get("type")
            if mtype == "delta":
                txt = msg.get("text") or ""
                if txt:
                    print(txt, end="", flush=True)
                    printed = True
            elif mtype == "done":
                if not printed and msg.get("text"):
                    print(msg["text"])
                else:
                    print()
                return 0
            elif mtype == "error":
                if not printed:
                    s.close()
                    _exec_v2()
                print(f"\nError: {msg.get('message', 'daemon error')}", file=sys.stderr)
                return 1
    except Exception:
        if not printed:
            s.close()
            _exec_v2()
        return 1
    finally:
        try:
            s.close()
        except Exception:
            pass
    if not printed:
        _exec_v2()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
