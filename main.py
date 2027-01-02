"""Entry point for GameLingo with --self-check, sanitized crash hooks, and Windows single-instance guard."""

from __future__ import annotations

import ctypes
import datetime
import importlib
import re
import sys
import threading
import traceback
from pathlib import Path

_SECRET_PATTERNS = (
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),
    re.compile(r"voice_[0-9A-Za-z_\-]+"),
)

_SINGLE_INSTANCE_MUTEX_NAME = "Local\\GameLingo_SingleInstance_Mutex"
_ERROR_ALREADY_EXISTS = 183
_MB_OK = 0x00000000
_MB_ICONINFORMATION = 0x00000040
_MUTEX_HANDLE = None


def redact_crash_text(text: str) -> str:
    """Strip API keys and custom voice IDs from crash tracebacks before logging."""
    out = text or ""
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _crash_log_path() -> Path:
    try:
        from gamelingo.config import resolve_app_dir

        return resolve_app_dir() / "gamelingo-crash.log"
    except Exception:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent / "gamelingo-crash.log"
        return Path(__file__).resolve().parent / "gamelingo-crash.log"


def _write_crash_log(context: str, exc_type, exc_value, exc_tb) -> None:
    try:
        raw_tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        safe_tb = redact_crash_text(raw_tb)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = f"=== [{ts}] {context} ===\n{safe_tb}\n"
        path = _crash_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        if sys.stderr is not None:
            try:
                sys.stderr.write(entry)
                sys.stderr.flush()
            except Exception:
                pass
    except Exception:
        pass


def install_crash_hooks() -> None:
    """Install sanitized global hooks for main-thread and worker-thread unhandled exceptions."""

    def _sys_hook(exc_type, exc_value, exc_tb) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        _write_crash_log("Unhandled Exception (MainThread)", exc_type, exc_value, exc_tb)

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is not None and issubclass(args.exc_type, SystemExit):
            return
        tname = getattr(args.thread, "name", "WorkerThread")
        _write_crash_log(f"Unhandled Exception ({tname})", args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _sys_hook
    threading.excepthook = _thread_hook


def acquire_single_instance_mutex() -> bool:
    """Ensure only one GameLingo desktop instance runs at a time on Windows.

    Returns True when this process owns the mutex (or on non-Windows platforms),
    or False when another instance is already running.
    """
    global _MUTEX_HANDLE
    if sys.platform != "win32" or not hasattr(ctypes, "WinDLL"):
        return True
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_mutex = kernel32.CreateMutexW
        create_mutex.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        create_mutex.restype = wintypes.HANDLE

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        ctypes.set_last_error(0)
        handle = create_mutex(None, False, _SINGLE_INSTANCE_MUTEX_NAME)
        last_err = ctypes.get_last_error()
        if not handle:
            return True
        if last_err == _ERROR_ALREADY_EXISTS:
            close_handle(handle)
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def _notify_already_running() -> None:
    if sys.platform == "win32" and hasattr(ctypes, "WinDLL"):
        try:
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32")
            msgbox = user32.MessageBoxW
            msgbox.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
            msgbox.restype = ctypes.c_int
            msgbox(None, "GameLingo 已在运行中，请勿重复启动。", "GameLingo", _MB_OK | _MB_ICONINFORMATION)
            return
        except Exception:
            pass
    if sys.stderr is not None:
        print("GameLingo 已在运行中，请勿重复启动。", file=sys.stderr, flush=True)


def run_self_check() -> int:
    """Smoke-test bundled dependencies and Silero VAD model asset (used by CI frozen checks)."""
    required_modules = (
        "gamelingo",
        "numpy",
        "requests",
        "websockets",
        "pyaudiowpatch",
        "onnxruntime",
    )
    errors: list[str] = []
    for mod_name in required_modules:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            errors.append(f"{mod_name}: {exc}")

    silero_path = None
    if not errors:
        try:
            from gamelingo.vad import resolve_silero_model_path

            silero_path = resolve_silero_model_path()
            if silero_path is None or not silero_path.is_file():
                errors.append("silero_vad.onnx not found")
        except Exception as exc:
            errors.append(f"silero_vad check failed: {exc}")

    if errors:
        if sys.stderr is not None:
            print("SELF-CHECK FAILED: " + "; ".join(errors), file=sys.stderr, flush=True)
        return 1

    from gamelingo import __version__

    if sys.stdout is not None:
        print(f"OK GameLingo v{__version__} (silero={silero_path})", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if "--self-check" in args:
        return run_self_check()

    install_crash_hooks()
    if not acquire_single_instance_mutex():
        _notify_already_running()
        return 0

    from gamelingo.app import launch

    launch()
    return 0


if __name__ == "__main__":
    sys.exit(main())
