"""Windowed Base Engraver launcher. Uses the installed Python and Edge."""
import ctypes
from ctypes import wintypes
import msvcrt
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.environ["LOCALAPPDATA"]) / "PetUrnCustomizer" / "Desktop"
EDGE = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft/Edge/Application/msedge.exe"
user = ctypes.windll.user32
enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


def studio_windows():
    handles = set()
    title = ctypes.create_unicode_buffer(512)

    @enum_callback
    def collect(hwnd, _):
        if user.IsWindowVisible(hwnd):
            user.GetWindowTextW(hwnd, title, len(title))
            if title.value == "Pet Urn Studio":
                handles.add(hwnd)
        return True

    user.EnumWindows(collect, 0)
    return handles


def run_window(port, lock):
    existing = studio_windows()
    browser = subprocess.Popen([
        str(EDGE), f"--app=http://127.0.0.1:{port}",
        f"--user-data-dir={DATA / 'Profile'}", "--window-size=1320,860",
        "--no-first-run", "--no-default-browser-check", "--disable-background-mode",
    ])
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        opened = studio_windows() - existing
        if opened:
            hwnd = opened.pop()
            lock.seek(1)
            lock.write(str(hwnd).encode())
            lock.truncate()
            lock.flush()
            while user.IsWindow(hwnd):
                time.sleep(0.25)
            return
        if browser.poll() not in (None, 0):
            raise RuntimeError("Edge exited before opening the studio.")
        time.sleep(0.15)
    raise RuntimeError("The studio window did not open. Please close it and try again.")


def launch(lock):
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        lock.seek(1)
        saved = lock.read()
        if saved.isdigit() and int(saved) in studio_windows():
            hwnd = int(saved)
            if user.IsIconic(hwnd):
                user.ShowWindow(hwnd, 9)
            user.SetForegroundWindow(hwnd)
        return
    lock.truncate(1)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    import server

    class DesktopServer(server.ThreadingHTTPServer):
        # On Windows SO_REUSEADDR can share a live server's port.
        allow_reuse_address = False
        allow_reuse_port = False

    for port in (8010, 8020, 0):
        try:
            httpd = DesktopServer((server.HOST, port), server.Handler)
            break
        except OSError as exc:
            if not port or exc.winerror not in (10048, 10013):
                raise
    with httpd:
        server.engraver.get_base()
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            run_window(httpd.server_port, lock)
        finally:
            httpd.shutdown()


if __name__ == "__main__":
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        with (DATA / "window.lock").open("a+b") as lock:
            sys.stdout = sys.stderr = open(DATA / "launcher.log", "a", encoding="utf-8", buffering=1)
            try:
                launch(lock)
            except Exception:
                traceback.print_exc()
                raise
    except Exception as exc:
        user.MessageBoxW(None, f"{exc}\n\nLog folder: {DATA}", "Base Engraver", 0x10)
