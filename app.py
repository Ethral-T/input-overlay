"""Input Overlay - tray app entry point (this is what the .exe runs).

Starts the capture/web server in a background thread and shows a system-tray icon:
  click / "Open settings"  -> settings page in your browser
  "Running on port N"      -> the port the server actually bound (greyed out)
  "Active preset"          -> switch which preset the base OBS URL shows
  "Copy OBS URL"           -> copies the http Browser Source URL on that port
  "Copy OBS file path"     -> copies the file:/// address OBS should keep
  "Open themes folder"     -> where you drop extra themes
  "Start with Windows"     -> toggles autostart for the current user
  "Quit"

A second launch does not look at the port. It asks the copy that is already running
(the redirect file says which port, and /api/id has to answer as this program) and
opens Settings. A different program sitting on the usual port is not that copy.
"""
import argparse
import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import config

FROZEN = getattr(sys, "frozen", False)
APP_NAME = "InputOverlay"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"

# A windowed (no-console) exe has no stdout/stderr; send prints somewhere useful instead of crashing.
LOG_PATH = config.APP_DIR / "log.txt"
LOG_LIMIT = 1_000_000          # the log is cut back to empty once it grows past this many bytes


class _TrimmedLog:
    """Line-buffered UTF-8 log file that trims itself: when it grows past LOG_LIMIT it is emptied and a marker line is written.
    Several threads print at once (server, controller, tray), so every write is under a lock."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.f = open(path, "a", buffering=1, encoding="utf-8")

    def write(self, text):
        with self.lock:
            n = self.f.write(text)
            if self.f.tell() > LOG_LIMIT:            # tell() is cheap: it doesn't touch the disk or re-read the file
                self.f.truncate(0)                   # append mode, so the next write lands at the new end (the start)
                self.f.write("--- log trimmed ---\n")
            return n

    def flush(self):
        with self.lock:
            self.f.flush()

    def isatty(self):                                # print() and some libraries ask for this
        return False

    def __getattr__(self, name):                     # anything else (encoding, fileno, ...) comes from the real file
        return getattr(self.f, name)


if sys.stdout is None or sys.stderr is None or FROZEN:
    config.APP_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_PATH.exists() and LOG_PATH.stat().st_size > 512_000:
        LOG_PATH.write_text("", encoding="utf-8")
    sys.stdout = sys.stderr = _TrimmedLog(LOG_PATH)
    print(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} start ---")

import server  # noqa: E402  (after stdout is sorted out)


def _warn_tray_menu(pystray):
    """Say so when the Linux tray backend cannot show Quit, Copy URL or Start at login."""
    if sys.platform == "win32":
        return
    module = pystray.Icon.__module__
    if module.endswith("._xorg") or not getattr(pystray.Icon, "HAS_MENU", True):
        print("[tray] no menu: install python3-gi, gir1.2-gtk-3.0 and "
              "gir1.2-ayatanaappindicator3-0.1 (or gir1.2-appindicator3-0.1). "
              "On GNOME, enable the AppIndicator extension. "
              "Until then the icon has no Quit, Copy URL or Start at login.")
    elif module.endswith("._gtk"):
        print("[tray] using the GTK status icon. On GNOME that icon is hidden; "
              "install AppIndicator and enable the AppIndicator extension so the menu is visible.")


def copy_to_clipboard(text):
    # URLs are plain ASCII once percent-encoded.
    data = text.encode("ascii", "ignore")
    if sys.platform == "win32":
        clip = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "clip.exe"      # full path: never a look-alike found in another folder
        subprocess.run([str(clip)], input=data, creationflags=subprocess.CREATE_NO_WINDOW, check=False)
        return
    # wl-copy exits non-zero on X11 (there is no Wayland compositor), and a failure used
    # to stop the search before xclip. Only offer it when this session is actually Wayland.
    commands = []
    if os.environ.get("WAYLAND_DISPLAY"):
        commands.append(["wl-copy"])
    commands += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    for cmd in commands:
        try:
            result = subprocess.run(cmd, input=data, check=False, timeout=3)
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            return
    print(text)


# ---- autostart (HKCU Run key, current user only) -------------------------------------------------
def _autostart_command():
    if sys.platform == "win32" and FROZEN:
        return f'"{sys.executable}"'
    if sys.platform == "win32":
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        return f'"{pythonw if pythonw.exists() else sys.executable}" "{Path(__file__).resolve()}"'
    return f'"{sys.executable}" "{Path(__file__).resolve()}"'


def _xdg_config_home():
    raw = os.environ.get("XDG_CONFIG_HOME")
    return Path(raw) if raw else Path.home() / ".config"


def _autostart_desktop():
    return _xdg_config_home() / "autostart" / "input-overlay.desktop"


def _desktop_value(text, key):
    """Value of one desktop-entry key, compared case-insensitively, or None."""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("[") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        if name.strip().lower() == key:
            return value.strip().lower()
    return None


def autostart_enabled():
    if sys.platform != "win32":
        path = _autostart_desktop()
        if not path.is_file():
            return False
        text = path.read_text(errors="replace")
        # Hidden=true is how a desktop session disables an autostart entry without deleting it.
        if _desktop_value(text, "hidden") == "true":
            return False
        if _desktop_value(text, "x-gnome-autostart-enabled") == "false":
            return False
        return True
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, APP_NAME)[0] == _autostart_command()
    except OSError:
        return False


def set_autostart(on):
    if sys.platform != "win32":
        path = _autostart_desktop()
        if on:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                "[Desktop Entry]\nType=Application\nName=Input Overlay\n"
                f"Exec={_autostart_command()}\nX-GNOME-Autostart-enabled=true\n",
                encoding="utf-8")
        elif path.exists():
            path.unlink()
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, _autostart_command())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except FileNotFoundError:
                pass


def _tell_user(problem):
    """A windowed program has no console: print it, and on Windows show it in a message box too."""
    print(problem)
    with contextlib.suppress(Exception):
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, problem, "Input Overlay", 0x10)


def _open_settings(base):
    webbrowser.open(base.rstrip("/") + "/settings")


# ---- main ----------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Input Overlay")
    server.add_network_args(ap)
    args = ap.parse_args()
    problem = server.lan_setup(args)
    if problem:
        _tell_user(problem)
        return

    # Already running means THIS program answered /api/id on the port in the redirect file.
    # A foreign program on the usual port is not that, and must not send us into Settings and quit.
    action, info = server.claim_instance()
    if action == "open":
        print(f"Input Overlay is already running; opening settings ({info})")
        _open_settings(info)
        return
    if action == "busy":
        _tell_user(info)
        return

    scheme = "https" if server.LAN["ssl"] else "http"
    first_run = not config.CONFIG_PATH.exists()
    ready = threading.Event()
    args.ready = ready
    holder = {"error": None}

    def run_server():
        try:
            # claim_instance already decided we are the one copy, so serve() must not claim again.
            asyncio.run(server.serve(args))
        except SystemExit as e:
            holder["error"] = e.code if isinstance(e.code, str) else "The server stopped."
        except Exception as e:  # noqa: BLE001
            print("server crashed:", repr(e))
            os._exit(1)
        finally:
            ready.set()

    threading.Thread(target=run_server, daemon=True).start()
    if not ready.wait(15):
        _tell_user("Input Overlay did not start in time.")
        return
    if holder["error"]:
        text = holder["error"]
        prefix = "already-running "
        if text.startswith(prefix):
            print(text)
            _open_settings(text[len(prefix):])
            return
        _tell_user(text)
        sys.exit(1)

    shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
    base = f"{scheme}://{shown}:{args.port}"
    run_tray(base, first_run, args)


def run_tray(base, first_run, args):
    import pystray
    from appicon import make_icon
    _warn_tray_menu(pystray)

    def open_settings(*_):
        _open_settings(base)

    cfg = config.shared()                      # same object the server uses, so the menu is always current

    def active_items():
        for n in list(cfg.presets):
            yield pystray.MenuItem(n, lambda *_a, n=n: server.set_active(n), checked=lambda item, n=n: cfg.active == n, radio=True)

    def pinned_items():
        for n in list(cfg.presets):
            url = f"{base}/?preset={urllib.parse.quote(n)}"
            yield pystray.MenuItem(n, lambda *_a, u=url: copy_to_clipboard(u))

    def open_themes_folder(*_):
        server.open_folder(server.themes.Themes(server.ROOT / "themes").ensure_user_dir())

    def open_update_page(*_):
        url = server.update_snapshot()["url"]
        if url:
            webbrowser.open(url)

    def toggle_autostart(icon, item):
        set_autostart(not autostart_enabled())

    def quit_app(icon, item):
        icon.stop()
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: f"Update available: {server.update_snapshot()['latest']}", open_update_page,
                         visible=lambda item: server.update_snapshot()["available"]),
        pystray.MenuItem(lambda item: f"Running on port {args.port}", None, enabled=False),
        pystray.MenuItem("Open settings", open_settings, default=True),
        pystray.MenuItem("Active preset", pystray.Menu(active_items)),
        pystray.MenuItem("Copy OBS URL", lambda *_: copy_to_clipboard(base + "/")),
        pystray.MenuItem("Copy OBS file path", lambda *_: copy_to_clipboard(server.obs_file_url())),
        pystray.MenuItem("Copy URL pinned to a preset", pystray.Menu(pinned_items)),
        pystray.MenuItem("Open themes folder", open_themes_folder),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start with Windows" if sys.platform == "win32" else "Start at login",
                         toggle_autostart, checked=lambda item: autostart_enabled()),
        pystray.MenuItem("Quit", quit_app),
    )
    icon = pystray.Icon(APP_NAME, make_icon(64), "Input Overlay", menu)

    def after_start(icon):
        icon.visible = True
        if first_run:
            open_settings()
        try:
            icon.notify(f"Running on port {args.port}. Right-click the tray icon to copy the OBS file path.", "Input Overlay")
        except Exception:  # noqa: BLE001 - notifications are best-effort
            pass

    icon.run(after_start)


if __name__ == "__main__":
    main()
