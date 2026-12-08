"""The port the server binds, the OBS redirect file, and "already running".

These fail if the program still treats "the default port is taken" as "we are already running",
or if it keeps a hard-coded port after the socket has moved.
"""
import argparse
import asyncio
import contextlib
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

import app
import config
import server

ROOT = Path(__file__).resolve().parent.parent
# Text the structural scan looks at. README and tests are allowed to name the usual port.
_SCAN_EXT = {".py", ".html", ".js", ".css", ".md", ".yml", ".yaml", ".bat", ".txt", ".json", ".svg", ".spec"}
_SKIP_DIRS = {".git", "tests", "__pycache__", ".venv", "venv", "dist", "build", "lib", ".pytest_cache",
              "promo", "screenshots", "reports", "tools"}


def parsed(argv):
    ap = argparse.ArgumentParser()
    server.add_network_args(ap)
    return ap.parse_args(argv)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A settings folder of this test's own, so redirect files cannot leak between tests."""
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _restore_process_state():
    saved = dict(server.LAN)
    yield
    server.release_instance()
    server.LAN.clear()
    server.LAN.update(saved)
    server.hub.clients.clear()


def occupy(host, port):
    """A listening socket that is not Input Overlay. The caller closes it.

    SO_REUSEADDR lets this bind while an earlier connection to the same port is still in TIME_WAIT.
    It does not let a second listener share the port, so the server still sees the port as taken.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family is socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
    sock.bind((host, port))
    sock.listen(1)
    return sock


class Running:
    """A server whose event loop stays alive, so a later request is actually answered."""

    def __init__(self, argv):
        self.args = parsed(argv)
        self.ready = threading.Event()
        self.done = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._thread, daemon=True)
        self.thread.start()
        if not self.ready.wait(8):
            raise RuntimeError(self.error or "server did not start")
        if self.error:
            raise self.error

    def _thread(self):
        async def go():
            runner = await server.start_site(self.args)
            self.ready.set()
            while not self.done.is_set():
                await asyncio.sleep(0.02)
            await runner.cleanup()

        try:
            asyncio.run(go())
        except BaseException as e:  # SystemExit from a taken port, or a real crash
            self.error = e
            self.ready.set()

    def close(self):
        self.done.set()
        self.thread.join(8)
        if self.error:
            raise self.error


# ---------------------------------------------------------------- chosen port and the redirect file
def test_free_default_port_binds_it_and_the_redirect_points_at_it(home):
    site = Running([])
    try:
        assert site.args.port == server.DEFAULT_PORT
        assert server.LAN["port"] == server.DEFAULT_PORT
        text = (home / "obs-overlay.html").read_text(encoding="utf-8")
        assert f"127.0.0.1:{server.DEFAULT_PORT}/" in text
        assert "location.search" in text
        assert server.running_instance() == f"http://127.0.0.1:{server.DEFAULT_PORT}"
    finally:
        site.close()


def test_foreign_socket_gets_another_port_and_is_not_already_running(home):
    sock = occupy("127.0.0.1", server.DEFAULT_PORT)
    try:
        assert server.running_instance() is None
        action, _info = server.claim_instance(wait_tries=1, pause=0)
        assert action == "start"                         # launch, rather than opening Settings and quitting
        server.release_instance()
        site = Running([])
        try:
            assert site.args.port != server.DEFAULT_PORT
            text = (home / "obs-overlay.html").read_text(encoding="utf-8")
            assert f"127.0.0.1:{site.args.port}/" in text
            assert f":{server.DEFAULT_PORT}/" not in text
            assert server.running_instance() == f"http://127.0.0.1:{site.args.port}"
        finally:
            site.close()
    finally:
        sock.close()


def test_a_server_that_only_claims_our_name_is_not_us(home):
    """The app id on its own is not enough: the token in the redirect file has to match, or it is someone else."""
    async def run():
        holder = {}

        async def liar(_request):
            return web.json_response({"app": server.APP_ID, "port": holder["port"], "token": "not-ours"})

        application = web.Application()
        application.router.add_get("/api/id", liar)
        runner = web.AppRunner(application)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        holder["port"] = site._server.sockets[0].getsockname()[1]
        (home / "obs-overlay.html").write_text(
            server.obs_redirect_html(holder["port"], "http", "ab" * 16), encoding="utf-8")
        try:
            assert server.running_instance() is None
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_second_launch_opens_settings_and_does_not_start_another_server(home, monkeypatch):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    free = sock.getsockname()[1]
    sock.close()
    site = Running(["--port", str(free)])
    try:
        opened = []
        monkeypatch.setattr(app.webbrowser, "open", opened.append)

        def boom(*_a, **_k):
            raise AssertionError("a second server was started")

        monkeypatch.setattr(app, "run_tray", boom)
        monkeypatch.setattr(sys, "argv", ["app.py"])
        app.main()
        assert opened == [f"http://127.0.0.1:{free}/settings"]
        if free != server.DEFAULT_PORT:
            # SO_REUSEADDR ignores a leftover TIME_WAIT from an earlier test, and still fails if something is listening.
            probe = socket.socket()
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", server.DEFAULT_PORT))   # still free: nothing bound it for a second copy
            probe.close()
    finally:
        site.close()


def test_lock_stops_a_second_start_before_the_server_is_listening(home):
    action, _info = server.claim_instance(wait_tries=1, pause=0)
    assert action == "start"
    again, message = server.claim_instance(wait_tries=2, pause=0.01)
    assert again == "busy"
    assert message


def test_explicit_port_taken_does_not_fall_back(home):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(1)
    marker = home / "obs-overlay.html"
    marker.write_text("UNTOUCHED", encoding="utf-8")
    try:
        with pytest.raises(SystemExit) as ei:
            asyncio.run(server.start_site(parsed(["--port", str(port)])))
    finally:
        sock.close()
    message = ei.value.code
    assert isinstance(message, str)
    assert "already in use" in message
    assert "--port" in message
    assert "will not pick another" in message
    assert marker.read_text(encoding="utf-8") == "UNTOUCHED"


def test_explicit_default_number_does_not_fall_back_either(home):
    sock = occupy("127.0.0.1", server.DEFAULT_PORT)
    try:
        with pytest.raises(SystemExit) as ei:
            asyncio.run(server.start_site(parsed(["--port", str(server.DEFAULT_PORT)])))
    finally:
        sock.close()
    assert "will not pick another" in ei.value.code
    assert not (home / "obs-overlay.html").exists()


def test_lan_mode_taken_port_does_not_fall_back(home):
    sock = occupy("0.0.0.0", server.DEFAULT_PORT)
    marker = home / "obs-overlay.html"
    marker.write_text("UNTOUCHED", encoding="utf-8")
    try:
        with pytest.raises(SystemExit) as ei:
            asyncio.run(server.start_site(parsed(["--host", "0.0.0.0", "--allow-lan", "192.168.1.50"])))
    finally:
        sock.close()
    message = ei.value.code
    assert isinstance(message, str)
    assert "already in use" in message and "LAN" in message
    assert "will not pick another" in message and "redirect file" in message
    assert marker.read_text(encoding="utf-8") == "UNTOUCHED"


def test_passing_port_is_remembered_and_the_default_is_not():
    assert parsed([]).port == server.DEFAULT_PORT and parsed([]).port_explicit is False
    chosen = parsed(["--port", "9"])
    assert chosen.port == 9 and chosen.port_explicit is True
    assert server.DEFAULT_PORT == 8765


# ---------------------------------------------------------------- redirect file contents
def test_redirect_keeps_the_query_string():
    html = server.obs_redirect_html(5050, "http", "cd" * 16)
    assert 'location.replace("http://127.0.0.1:5050/" + location.search + location.hash);' in html
    assert '<meta http-equiv="refresh" content="0;url=http://127.0.0.1:5050/">' in html
    # The same expression the page runs: location.search already includes the "?", or is empty.
    base = "http://127.0.0.1:5050/"
    assert base + "?preset=Full&theme=pixel" + "" == "http://127.0.0.1:5050/?preset=Full&theme=pixel"
    assert base + "" + "" == "http://127.0.0.1:5050/"


def test_redirect_file_is_replaced_atomically(home, monkeypatch):
    dest = home / "obs-overlay.html"
    dest.write_text("OLD", encoding="utf-8")
    seen = {}
    real = os.replace

    def spy(src, dst):
        seen["dst"] = Path(dst)
        assert Path(dst) == dest
        assert dest.read_text(encoding="utf-8") == "OLD"          # the previous page is still intact
        body = Path(src).read_text(encoding="utf-8")
        assert "location.replace" in body and Path(src).name != dest.name
        return real(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    server.write_obs_redirect(5050, "http", "ab" * 16)
    assert seen["dst"] == dest
    assert "127.0.0.1:5050/" in dest.read_text(encoding="utf-8")
    assert list(home.glob(".obs-overlay-*")) == []


def test_a_failed_replace_leaves_the_old_redirect(home, monkeypatch):
    dest = home / "obs-overlay.html"
    dest.write_text("OLD", encoding="utf-8")

    def boom(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        server.write_obs_redirect(5050, "http", "ab" * 16)
    assert dest.read_text(encoding="utf-8") == "OLD"
    assert list(home.glob(".obs-overlay-*")) == []


# ---------------------------------------------------------------- CSP, Host / Origin, and the file:// load
def test_page_csp_uses_the_bound_port_not_a_spoofed_one():
    class Req:
        host = "127.0.0.1:9"
        secure = False
        app = {server.BOUND_PORT: 5050}

    csp = server.page_csp(Req(), "n")
    assert "ws://127.0.0.1:5050" in csp
    assert "127.0.0.1:9" not in csp


def test_guard_accepts_the_bound_port_and_rejects_others():
    async def run():
        async def ok(_request):
            return web.Response(text="ok")

        application = web.Application(middlewares=[server.guard])
        application[server.LOOPBACK_ONLY] = True
        application[server.BOUND_PORT] = 5050
        application.router.add_get("/", ok)
        application.router.add_get("/ws", ok)
        application.router.add_get("/api/x", ok)
        async with TestClient(TestServer(application)) as c:
            good = await c.get("/", headers={"Host": "127.0.0.1:5050", "Origin": "http://127.0.0.1:5050"})
            bad = await c.get("/", headers={"Host": "127.0.0.1:5051", "Origin": "http://127.0.0.1:5051"})
            usual = await c.get("/", headers={"Host": f"localhost:{server.DEFAULT_PORT}"})
            api = await c.get("/api/x", headers={"Host": "127.0.0.1:5050", "Sec-Fetch-Site": "cross-site", "Origin": "null"})
            # What Chrome sends for a top-level load from the local file: no Origin, cross-site document navigation.
            nav = await c.get("/", headers={"Host": "127.0.0.1:5050", "Sec-Fetch-Site": "cross-site",
                                            "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
            # A browser that reports the file:// origin as the opaque origin "null" is the same navigation.
            null_nav = await c.get("/", headers={"Host": "127.0.0.1:5050", "Origin": "null",
                                                 "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                                                 "Sec-Fetch-Dest": "document"})
            null_ws = await c.get("/ws", headers={"Host": "127.0.0.1:5050", "Origin": "null"})
            return (good.status, bad.status, usual.status, api.status, nav.status, null_nav.status, null_ws.status)

    assert asyncio.run(run()) == (200, 403, 403, 403, 200, 200, 403)


def test_live_server_csp_host_guard_and_identity(home):
    sock = occupy("127.0.0.1", server.DEFAULT_PORT)
    try:
        site = Running([])
        try:
            asyncio.run(_speak(site.args.port, home))
        finally:
            site.close()
    finally:
        sock.close()


async def _speak(port, home):
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.get(f"http://127.0.0.1:{port}/") as r:
            assert r.status == 200
            csp = r.headers["Content-Security-Policy"]
            assert f"connect-src 'self' ws://127.0.0.1:{port};" in csp
            assert "Input Overlay" in await r.text()
        async with s.get(f"http://127.0.0.1:{port}/", headers={"Host": f"127.0.0.1:{port}",
                                                               "Origin": f"http://127.0.0.1:{port}"}) as r:
            assert r.status == 200
        async with s.get(f"http://127.0.0.1:{port}/", headers={"Host": "127.0.0.1:1"}) as r:
            assert r.status == 403
        async with s.get(f"http://127.0.0.1:{port}/api/id", headers={"Sec-Fetch-Site": "cross-site"}) as r:
            assert r.status == 403
        async with s.get(f"http://127.0.0.1:{port}/api/id") as r:
            assert r.status == 200
            data = await r.json()
            assert data["app"] == server.APP_ID and data["port"] == port
            assert data["obsFile"] == server.obs_file_url()
            assert data["obsFile"].startswith("file:") and data["obsFile"].endswith("obs-overlay.html")
            text = (home / "obs-overlay.html").read_text(encoding="utf-8")
            assert data["token"] and data["token"] in text
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        async with s.get(f"http://127.0.0.1:{port}/?preset=Full", headers=nav) as r:
            assert r.status == 200
        async with s.ws_connect(f"http://127.0.0.1:{port}/ws") as ws:
            msg = await ws.receive()
            assert msg.type is WSMsgType.TEXT
        async with s.get(f"http://127.0.0.1:{port}/settings") as settings:
            page = await settings.text()
            assert settings.status == 200 and 'id="urlFile"' in page and "/api/id" in page


def test_tray_menu_names_the_port_and_copies_the_file():
    text = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "Running on port" in text
    assert "Copy OBS file path" in text
    assert "obs_file_url()" in text


_CHROME = "/opt/google/chrome/chrome"


@pytest.mark.skipif(not os.path.exists(_CHROME), reason="Chrome is not installed")
def test_chrome_file_navigation_loads_the_overlay_and_its_websocket(home, monkeypatch):
    """A real browser, loading the redirect file the way OBS would, must reach the overlay and open its WebSocket.

    Checked against Chrome: the document request carries the query string and no Origin header, with
    Sec-Fetch-Site: cross-site, Sec-Fetch-Mode: navigate, Sec-Fetch-Dest: document. The WebSocket that follows
    has Origin set to the http page, which is the same host the guard already requires.
    """
    seen = []
    opened = []
    original_guard = server.guard
    original_ws = server.ws_handler

    @web.middleware
    async def recording_guard(request, handler):
        seen.append((request.path, request.query_string, request.headers.get("Origin"),
                     request.headers.get("Sec-Fetch-Site"), request.headers.get("Sec-Fetch-Mode"),
                     request.headers.get("Sec-Fetch-Dest")))
        return await original_guard(request, handler)

    async def recording_ws(request):
        opened.append(request.headers.get("Origin"))
        return await original_ws(request)

    monkeypatch.setattr(server, "guard", recording_guard)
    monkeypatch.setattr(server, "ws_handler", recording_ws)
    site = Running([])
    try:
        file_url = server.obs_file_url() + "?preset=Full&theme=pixel"
        # dump-dom never returns while the overlay's WebSocket stays open, so launch Chrome and stop it
        # once the server has seen the file:// navigation and the socket that follows.
        proc = subprocess.Popen(
            [_CHROME, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
             f"--user-data-dir={home / 'chrome-profile'}", file_url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.time() + 15
            nav_ok = False
            while time.time() < deadline:
                nav_ok = any(path == "/" and "preset=Full" in query and "theme=pixel" in query
                             and origin is None and fetch_site == "cross-site" and mode == "navigate"
                             and dest == "document"
                             for path, query, origin, fetch_site, mode, dest in seen)
                if nav_ok and opened and opened[0] == f"http://127.0.0.1:{site.args.port}":
                    break
                time.sleep(0.05)
            assert nav_ok, seen
            assert opened and opened[0] == f"http://127.0.0.1:{site.args.port}", opened
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    finally:
        site.close()


# ---------------------------------------------------------------- the usual port is named in exactly one place
def test_the_default_port_is_not_hardcoded_anywhere_else():
    allowed = 0
    hits = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if path.name == "README.md" or path.suffix.lower() not in _SCAN_EXT:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if "8765" not in line:
                continue
            if path.name == "server.py" and line.strip() == "DEFAULT_PORT = 8765":
                allowed += 1
                continue
            hits.append(f"{path.relative_to(ROOT)}:{number}:{line.strip()}")
    assert allowed == 1
    assert hits == []
