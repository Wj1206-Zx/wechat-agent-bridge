"""Windowless Windows background watchdog for WeChat Agent Bridge.

Intended to be launched by `pythonw.exe` via Windows `HKCU\\...\\Run` or
`deploy/windows_autostart.ps1`. Features:
- Single-instance Windows named mutex (prevents duplicate iLink pollers)
- Clean standalone environment (strips ephemeral Antigravity Desktop LS env vars)
- Rotating UTF-8 logs under `data/logs/bridge.log` (all on project drive)
- Zero console windows (`CREATE_NO_WINDOW`) and automatic crash restart
"""

from __future__ import annotations

import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = PROJECT_ROOT / "data" / "logs"
LOG_FILE = LOG_DIR / "bridge.log"
WATCHDOG_PID_FILE = LOG_DIR / "watchdog.pid"
BRIDGE_PID_FILE = LOG_DIR / "bridge.pid"
STOP_SENTINEL = LOG_DIR / ".stop"
MUTEX_NAME = "Local\\WeChatAgentBridgeWatchdog"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _acquire_single_instance_mutex() -> int | None:
    if sys.platform != "win32":
        return 1
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        return None
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return int(handle)


def _setup_logger() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("wechat_bridge_watchdog")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)
    return logger


def _build_bridge_env() -> dict[str, str]:
    env = dict(os.environ)
    # Strip ephemeral Antigravity Desktop session vars so the standalone daemon
    # always runs via durable `agy` CLI and survives Antigravity Desktop restarts.
    env.pop("ANTIGRAVITY_LS_ADDRESS", None)
    env.pop("ANTIGRAVITY_CSRF_TOKEN", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    agy_dir = Path("D:/tools/agy")
    if agy_dir.is_dir():
        cur_path = env.get("PATH", "")
        parts = [p for p in cur_path.split(os.pathsep) if p]
        if str(agy_dir).lower() not in {p.lower() for p in parts}:
            env["PATH"] = os.pathsep.join([str(agy_dir), *parts])
    return env


def _write_pid(path: Path, pid: int) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(pid), encoding="utf-8")
    except OSError:
        pass


def _remove_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _terminate_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate child process and its descendants (important for Windows venv launcher stubs)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=5,
                check=False,
            )
            return
        except Exception:
            pass
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass


def main() -> int:
    mutex = _acquire_single_instance_mutex()
    if mutex is None:
        return 0

    os.chdir(PROJECT_ROOT)
    logger = _setup_logger()
    _remove_file(STOP_SENTINEL)
    _write_pid(WATCHDOG_PID_FILE, os.getpid())

    venv_python = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    python_exe = str(venv_python) if venv_python.is_file() else sys.executable

    stop_requested = False
    active_proc: subprocess.Popen[str] | None = None

    def _handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        if active_proc is not None and active_proc.poll() is None:
            _terminate_tree(active_proc)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info("Watchdog started (pid=%s, root=%s)", os.getpid(), PROJECT_ROOT)
    backoff = 3.0

    try:
        while not stop_requested and not STOP_SENTINEL.exists():
            cmd = [python_exe, "-u", "-m", "wechat_agent_bridge.cli"]
            started_at = time.monotonic()
            logger.info("Launching wechat-bridge: %s", " ".join(cmd))

            kwargs: dict[str, object] = {}
            if sys.platform == "win32":
                kwargs["creationflags"] = CREATE_NO_WINDOW

            try:
                active_proc = subprocess.Popen(
                    cmd,
                    cwd=str(PROJECT_ROOT),
                    env=_build_bridge_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    **kwargs,
                )
            except Exception as exc:
                logger.exception("Failed to spawn wechat-bridge: %s", exc)
                time.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue

            _write_pid(BRIDGE_PID_FILE, active_proc.pid)
            logger.info("wechat-bridge running (pid=%s)", active_proc.pid)

            assert active_proc.stdout is not None
            try:
                for line in active_proc.stdout:
                    cleaned = line.rstrip("\r\n")
                    if cleaned:
                        logger.info("[bridge] %s", cleaned)
                    if stop_requested or STOP_SENTINEL.exists():
                        break
            finally:
                if stop_requested or STOP_SENTINEL.exists():
                    if active_proc.poll() is None:
                        _terminate_tree(active_proc)
                rc = active_proc.wait()
                _remove_file(BRIDGE_PID_FILE)
                active_proc = None

            elapsed = time.monotonic() - started_at
            if stop_requested or STOP_SENTINEL.exists():
                logger.info("Stop requested; watchdog exiting cleanly (bridge rc=%s).", rc)
                break

            if elapsed >= 60.0:
                backoff = 3.0
            logger.warning(
                "wechat-bridge exited unexpectedly (rc=%s, uptime=%.1fs); restarting in %.1fs...",
                rc,
                elapsed,
                backoff,
            )
            deadline = time.monotonic() + backoff
            while time.monotonic() < deadline:
                if stop_requested or STOP_SENTINEL.exists():
                    break
                time.sleep(0.5)
            backoff = min(backoff * 2, 30.0)
    finally:
        _remove_file(BRIDGE_PID_FILE)
        _remove_file(WATCHDOG_PID_FILE)
        _remove_file(STOP_SENTINEL)
        if sys.platform == "win32" and mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
