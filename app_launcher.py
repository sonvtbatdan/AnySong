"""
AnySong desktop launcher.

Starts the ACE-Step turbo engine, optional gemini_service, and AnySong FastAPI
backend in hidden background processes, then opens the UI in a pywebview window.
Closing the window cleanly terminates all spawned child process trees.
"""

import atexit
import ctypes
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent
ENGINE_DIR = ROOT / "engine" / "ACE-Step-1.5"
BACKEND_DIR = ROOT / "backend"
GEMINI_DIR = ROOT / "gemini_service"
LOG_DIR = ROOT / "logs"
ICON_PATH = ROOT / "assets" / "anysong.ico"

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AnySong.Desktop.1")
except Exception:
    pass

BACKEND_URL = "http://127.0.0.1:8877"
CREATE_NO_WINDOW = 0x08000000

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

_procs: list[subprocess.Popen] = []
_log_files: list = []
_killed = False


def _spawn(args, cwd=None, env=None, log_name: str | None = None):
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    log_handle = None
    if log_name:
        LOG_DIR.mkdir(exist_ok=True)
        log_handle = open(LOG_DIR / f"{log_name}.log", "w", encoding="utf-8", errors="replace")
        _log_files.append(log_handle)
    proc = subprocess.Popen(
        args,
        cwd=str(cwd) if cwd else None,
        env=merged_env,
        creationflags=CREATE_NO_WINDOW,
        stdout=log_handle if log_handle else subprocess.DEVNULL,
        stderr=subprocess.STDOUT if log_handle else subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    _procs.append(proc)
    return proc


def _kill_all():
    """Idempotent process-tree termination for all spawned services."""
    global _killed
    if _killed:
        return
    _killed = True

    for proc in _procs:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                creationflags=CREATE_NO_WINDOW,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    _procs.clear()

    for f in _log_files:
        try:
            f.close()
        except Exception:
            pass
    _log_files.clear()


atexit.register(_kill_all)


def _is_healthy_once(url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _wait_healthy(url: str, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _is_healthy_once(url, timeout=1.5):
            return True
        time.sleep(0.25)
    return False


def _engine_api_cmd(port: int) -> list[str]:
    direct_exe = ENGINE_DIR / ".venv" / "Scripts" / "acestep-api.exe"
    if direct_exe.is_file():
        return [str(direct_exe), "--host", "127.0.0.1", "--port", str(port)]
    return ["uv", "run", "acestep-api", "--host", "127.0.0.1", "--port", str(port)]


def _start_backend_services():
    # Engine runs single-model (xl-turbo) with LM & CPU offload disabled for 16GB Windows stability.
    # engine_base (8002) is spawned on-demand by backend/app.py only during Extract/Complete.
    _spawn(
        _engine_api_cmd(8001),
        cwd=ENGINE_DIR,
        env={
            "ACESTEP_CONFIG_PATH": "acestep-v15-xl-turbo",
            "ACESTEP_INIT_LLM": "false",
            "ACESTEP_OFFLOAD_TO_CPU": "false",
        },
        log_name="engine_turbo",
    )

    gemini_python = GEMINI_DIR / ".venv" / "Scripts" / "pythonw.exe"
    if gemini_python.exists():
        _spawn([str(gemini_python), "service.py"], cwd=GEMINI_DIR, log_name="gemini_service")

    backend_python = BACKEND_DIR / ".venv" / "Scripts" / "python.exe"
    _spawn(
        [str(backend_python), "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", "8877"],
        cwd=BACKEND_DIR,
        log_name="backend",
    )


def main():
    if not (BACKEND_DIR / ".venv" / "Scripts" / "python.exe").exists():
        ctypes.windll.user32.MessageBoxW(
            0,
            "Chua setup xong AnySong - chay run.bat truoc (no se tu cai dat).",
            "AnySong",
            0x10,
        )
        sys.exit(1)

    background = "--background" in sys.argv
    server_only = "--server-only" in sys.argv

    # Prevent duplicate spawns if AnySong is already listening on port 8877.
    if _is_healthy_once(f"{BACKEND_URL}/api/health", timeout=1.0):
        if not background and not server_only:
            LOG_DIR.mkdir(exist_ok=True)
            (LOG_DIR / "show_window.flag").write_text("1", encoding="utf-8")
        sys.exit(0)

    _start_backend_services()

    if not _wait_healthy(f"{BACKEND_URL}/api/health"):
        ctypes.windll.user32.MessageBoxW(
            0,
            "Backend AnySong khong khoi dong duoc trong thoi gian cho. "
            "Kiem tra bang cach chay scripts\\start.ps1 truc tiep de xem loi chi tiet.",
            "AnySong",
            0x10,
        )
        _kill_all()
        sys.exit(1)

    if server_only:
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
        finally:
            _kill_all()
        return

    import webview  # noqa: E402

    window = webview.create_window(
        "AnySong",
        BACKEND_URL,
        width=1440,
        height=920,
        min_size=(1000, 650),
        hidden=background,
    )
    if background:
        def _watch_show_flag():
            flag = LOG_DIR / "show_window.flag"
            while True:
                time.sleep(0.5)
                if flag.exists():
                    try:
                        flag.unlink()
                        window.show()
                    except Exception:
                        pass

        threading.Thread(target=_watch_show_flag, daemon=True).start()

    webview.start(icon=str(ICON_PATH) if ICON_PATH.exists() else None)
    _kill_all()


if __name__ == "__main__":
    main()
