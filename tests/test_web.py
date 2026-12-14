import asyncio
import dataclasses
import json

import pytest
from conftest import DID, Client

from mova_local import httpd, web
from mova_local.__main__ import start, stop
from mova_local.config import Config


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def state():
    return {"online": False}


@pytest.mark.parametrize("method, target, status", [
    ("GET", "/api/state", 200),
    ("GET", "/api/state?x=1", 200),
    ("GET", "/api/hassio_ingress/abc123/api/state", 200),
    ("POST", "/api/state", 405),
    ("PUT", "/api/hassio_ingress/abc123/api/state", 405),
    ("GET", "/api/command", 404),
    ("GET", "/api/hassio_ingress/abc123", 404),
    ("GET", "/api/statex", 404),
])
def test_route(method, target, status):
    code, body, headers = web.route(method, target, state)
    assert code == status
    assert (body == {"online": False}) is (status == 200)
    assert (headers.get("Allow") == "GET") is (status == 405)


async def http(port, request):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(request)
    data = await r.read()
    w.close()
    head, _, body = data.partition(b"\r\n\r\n")
    return head.split(b"\r\n")[0], body


def test_server_answers_and_rejects_garbage():
    async def go():
        server = await web.serve("127.0.0.1", 0, lambda: {"online": True})
        port = server.sockets[0].getsockname()[1]
        try:
            line, body = await http(port, b"GET /api/state HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            assert line == b"HTTP/1.1 200 OK" and json.loads(body) == {"online": True}
            line, _ = await http(port, b"\xff\xff\r\n\r\n")
            assert line == b"HTTP/1.1 400 Bad Request"
            line, _ = await http(port, b"GET /" + b"a" * 20000 + b" HTTP/1.1\r\n\r\n")
            assert line == b"HTTP/1.1 400 Bad Request"
        finally:
            await httpd.stop(server)
    run(go())


def _cfg(tls_files, tmp_path):
    return Config(advertise_host="192.0.2.10", tls_cert_file=tls_files[0], tls_key_file=tls_files[1],
                  broker_port=0, web_port=0, api_port=0)


def test_start_needs_the_tls_files(tls_files, tmp_path):
    cfg = dataclasses.replace(_cfg(tls_files, tmp_path), tls_cert_file=str(tmp_path / "none.pem"))
    with pytest.raises(OSError):
        run(start(cfg, tmp_path, "127.0.0.1"))


def test_start_wires_broker_robot_and_state(tls_files, tmp_path):
    async def go():
        app = await start(_cfg(tls_files, tmp_path), tmp_path, "127.0.0.1")
        try:
            port = app.broker._server.sockets[0].getsockname()[1]
            client = await Client.open(port, f"device_{DID}")
            assert client.connack.return_code == 0
            assert (tmp_path / "device_id").read_text() == DID  # learned and persisted (R7)
            line, body = await http(app.web.sockets[0].getsockname()[1],
                                    b"GET /api/state HTTP/1.1\r\nConnection: close\r\n\r\n")
            assert json.loads(body)["online"] is True
        finally:
            await stop(app)
    run(go())


# PHASE2 C3 / §E S0: default-deny peer filter with the classes ingress, ha, robot

from conftest import http_request  # noqa: E402

from mova_local.broker import RobotOffline  # noqa: E402
from mova_local.commands import RateLimited  # noqa: E402
from mova_local.guard import Denied  # noqa: E402


@pytest.mark.parametrize("peer, classes", [
    ("127.0.0.1", {"ha"}), ("::1", {"ha"}), ("::ffff:127.0.0.1", {"ha"}),  # loopback: never ingress
    ("172.30.32.1", {"ha"}), ("172.30.32.2", {"ha", "ingress"}), ("::ffff:172.30.32.2", {"ha", "ingress"}),
    ("192.0.2.7", {"robot"}), ("::ffff:192.0.2.7", {"robot"}),
    ("192.0.2.8", set()), ("172.30.32.3", set()), ("172.30.33.1", set()), (None, set()), ("", set()),
])
def test_peer_classes(peer, classes):
    got = {c for c in ("ingress", "ha", "robot") if web.peer_allowed(peer, c, "192.0.2.7")}
    assert got == classes
    assert not web.peer_allowed(peer, "admin", "192.0.2.7")


def test_robot_class_is_nobody_without_device_ip():
    assert not any(web.peer_allowed(p, "robot", "") for p in ("192.0.2.7", "127.0.0.1", "", None))


def test_ingress_peer_is_one_named_constant():
    assert web.INGRESS_PEERS == {"172.30.32.2"}
    assert not web.INGRESS_PEERS & {"127.0.0.1", "::1"}
    assert web.EXTRAS_PEERS == {"127.0.0.1", "::1", "172.30.32.1", "172.30.32.2"}


class Ctx:
    def __init__(self, *providers):
        self.providers = providers


class Routes:
    def __init__(self, routes):
        self.routes = routes


async def echo(ctx, req, body):
    return 200, {"body": body, "query": req.query}, {}


def _raiser(exc):
    async def handler(ctx, req, body):
        raise exc
    return handler


ROUTES = Routes({
    ("GET", "/api/p/echo"): (echo, "ha"),
    ("POST", "/api/p/echo"): (echo, "ha"),
    ("POST", "/api/p/danger"): (echo, "ingress"),
    ("GET", "/api/p/robot"): (echo, "robot"),
    ("GET", "/api/p/denied"): (_raiser(Denied("R13", "x")), "ha"),
    ("GET", "/api/p/limited"): (_raiser(RateLimited("x")), "ha"),
    ("GET", "/api/p/offline"): (_raiser(RobotOffline("x")), "ha"),
    ("GET", "/api/p/html"): (lambda ctx, req, body: _html(), "ha"),
})


async def _html():
    return 200, "<p>x</p>", {"Content-Type": "text/html; charset=utf-8"}


async def _served(routes=ROUTES, device_ip=""):
    return await web.serve("127.0.0.1", 0, state, ctx=Ctx(routes), device_ip=device_ip)


async def call(server, method, path, body=b"", headers=None):
    port = server.sockets[0].getsockname()[1]
    status, hdrs, data = await http_request(port, method, path, body, headers, tls=False)
    return status, hdrs, data


JSON = {"Content-Type": "application/json"}


def test_provider_routes_dispatch():
    async def go():
        server = await _served()
        try:
            status, _, data = await call(server, "GET", "/api/p/echo?x=1")
            assert status == 200 and json.loads(data) == {"body": None, "query": "x=1"}
            status, _, data = await call(server, "POST", "/api/hassio_ingress/tok/api/p/echo", b'{"a":1}', JSON)
            assert status == 200 and json.loads(data)["body"] == {"a": 1}
            assert (await call(server, "POST", "/api/p/echo", b'{"a":1}'))[0] == 415
            assert (await call(server, "POST", "/api/p/echo", b'{"a":1}', {"Content-Type": "text/plain"}))[0] == 415
            assert (await call(server, "POST", "/api/p/echo", b"[1]", JSON))[0] == 400
            assert (await call(server, "POST", "/api/p/echo", b"nope", JSON))[0] == 400
            assert (await call(server, "PUT", "/api/p/echo", b"{}", JSON))[0] == 405
            assert (await call(server, "GET", "/api/p/echo/x"))[0] == 404  # exact paths only
            assert (await call(server, "GET", "/api/p/denied"))[0] == 403
            assert (await call(server, "GET", "/api/p/limited"))[0] == 429
            assert (await call(server, "GET", "/api/p/offline"))[0] == 503
            status, hdrs, data = await call(server, "GET", "/api/p/html")
            assert status == 200 and hdrs["content-type"].startswith("text/html") and data == b"<p>x</p>"
        finally:
            await httpd.stop(server)
    run(go())


def test_loopback_is_not_ingress():
    async def go():
        server = await _served()
        try:
            status, _, data = await call(server, "POST", "/api/p/danger", b"{}", JSON)
            assert status == 403 and "ingress" in json.loads(data)["error"]
            assert (await call(server, "GET", "/api/p/robot"))[0] == 403  # no device_ip: nobody
        finally:
            await httpd.stop(server)
    run(go())


def test_ingress_proxy_address_gets_through(monkeypatch):
    monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})  # the test client stands in for the proxy

    async def go():
        server = await _served()
        try:
            status, _, data = await call(server, "POST", "/api/p/danger", b'{"a":2}', JSON)
            assert status == 200 and json.loads(data)["body"] == {"a": 2}
        finally:
            await httpd.stop(server)
    run(go())


def test_robot_route_only_for_device_ip():
    async def go():
        server = await _served(device_ip="127.0.0.1")
        try:
            assert (await call(server, "GET", "/api/p/robot"))[0] == 200
        finally:
            await httpd.stop(server)
    run(go())


def test_lan_peer_is_denied_everything(monkeypatch):
    """A LAN host on the host network: every path, known or not, answers 403 before any handler runs."""
    monkeypatch.setattr(web, "EXTRAS_PEERS", set())
    monkeypatch.setattr(web, "INGRESS_PEERS", set())
    ran = []

    async def handler(ctx, req, body):
        ran.append(1)
        return 200, {}, {}

    async def go():
        server = await web.serve("127.0.0.1", 0, state, command=lambda *a: ran.append(a),
                                 ctx=Ctx(Routes({("GET", "/api/p/x"): (handler, "ha")})))
        try:
            for method, path in (("GET", "/api/state"), ("GET", "/api/p/x"), ("POST", "/api/command"),
                                 ("GET", "/api/live/x"), ("POST", "/api/extras/x"), ("POST", "/api/say"),
                                 ("POST", "/api/talk"), ("POST", "/api/listen"),
                                 ("GET", "/debug/mapprobe"), ("GET", "/nothing")):
                assert (await call(server, method, path, b"{}", JSON))[0] == 403, path
            assert ran == []
        finally:
            await httpd.stop(server)
    run(go())


@pytest.mark.parametrize("routes", [
    {("GET", "/api/state"): (echo, "ha")}, {("POST", "/api/command"): (echo, "ingress")},
    {("GET", "/api/live/x"): (echo, "ha")}, {("POST", "/api/extras/x"): (echo, "ha")},
    {("POST", "/api/say"): (echo, "ha")}, {("POST", "/api/assistant"): (echo, "ha")},
    {("POST", "/api/talk"): (echo, "ha")}, {("POST", "/api/listen"): (echo, "ha")},
    {("GET", "/debug/mapprobe"): (echo, "ha")}, {("GET", "/api/hassio_ingress/x"): (echo, "ha")},
    {("GET", "/api/p/x"): (echo, "admin")}, {("DELETE", "/api/p/x"): (echo, "ha")},
    {("GET", "api/p/x"): (echo, "ha")}, {("GET", "/api/p/x?y=1"): (echo, "ha")},
])
def test_bad_provider_routes_refused_at_start(routes):
    with pytest.raises(ValueError):
        run(_served(Routes(routes)))


def test_two_providers_on_one_route_refused():
    async def go():
        with pytest.raises(ValueError):
            await web.serve("127.0.0.1", 0, state, ctx=Ctx(Routes({("GET", "/api/p/x"): (echo, "ha")}),
                                                            Routes({("GET", "/api/p/x"): (echo, "ingress")})))
    run(go())


@pytest.mark.parametrize("peer, status", [("172.30.32.1", 403), ("192.0.2.8", 403), ("127.0.0.1", 404),
                                          ("172.30.32.2", 404)])
def test_mapprobe_keeps_its_peers(tmp_path, peer, status):
    """/debug/mapprobe stays as in 0.1.9: loopback and the ingress proxy, not HA core (404 = allowed, no map yet)."""
    req = SimpleNamespace(method="GET", peer=peer)
    assert run(web.run_mapprobe(req, lambda: tmp_path / "none"))[0] == status


from types import SimpleNamespace  # noqa: E402


# --- a live stream ends when its client leaves, even while the source sends nothing; other streams do not ---
async def _serve_stream(handler):
    server = await httpd.serve("127.0.0.1", 0, handler)
    return server, server.sockets[0].getsockname()[1]


def test_quiet_live_stream_closes_when_the_client_leaves():
    async def main():
        closed = asyncio.Event()

        async def read():
            await asyncio.sleep(3600)  # a source that went quiet (live video after "monitor end")
            return b""

        async def close():
            closed.set()

        async def handler(req):
            return 200, httpd.Stream(read, close, b"first", live=True), {"Content-Type": "video/x-flv"}

        server, port = await _serve_stream(handler)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET /live.flv HTTP/1.1\r\nHost: x\r\n\r\n")
            await w.drain()
            await r.readuntil(b"first")
            w.close()
            await asyncio.wait_for(closed.wait(), 2)  # before: only at the source's own timeout
        finally:
            await httpd.stop(server)
    run(main())


@pytest.mark.parametrize("live", [True, False])
def test_stream_still_delivers_every_piece_to_a_client_that_stays(live):
    async def main():
        pieces = [b"b", b"c", b""]

        async def read():
            await asyncio.sleep(0.01)
            return pieces.pop(0)

        async def close():
            pass

        async def handler(req):
            return 200, httpd.Stream(read, close, b"a", live=live), {"Content-Type": "video/x-flv"}

        server, port = await _serve_stream(handler)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET /live.flv HTTP/1.1\r\nHost: x\r\n\r\n")
            await w.drain()
            data = await r.read()
            assert data.endswith(b"\r\n\r\nabc")
            w.close()
        finally:
            await httpd.stop(server)
    run(main())


def test_a_download_still_reaches_a_client_that_half_closes():
    """A download (the robot fetching a voice pack or a map from uploads.py) is not live: a client that shuts its
    write side after the GET still gets the whole body."""
    async def main():
        body = bytes(range(256)) * 64
        pieces = [body[i:i + 1000] for i in range(0, len(body), 1000)] + [b""]

        async def read():
            await asyncio.sleep(0.01)
            return pieces.pop(0)

        async def close():
            pass

        async def handler(req):
            return 200, httpd.Stream(read, close), {"Content-Type": "application/octet-stream"}

        server, port = await _serve_stream(handler)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET /file HTTP/1.1\r\nHost: x\r\n\r\n")
            await w.drain()
            w.write_eof()
            data = await asyncio.wait_for(r.read(), 5)
            assert data.split(b"\r\n\r\n", 1)[1] == body
            w.close()
        finally:
            await httpd.stop(server)
    run(main())


# --- a handler whose answer takes long can see its client leave (Request.gone) ---
def test_a_slow_answer_sees_its_client_leave():
    async def main():
        saw = asyncio.Event()

        async def handler(req):
            await asyncio.wait_for(req.gone(), 5)  # a long start (live video) that its client gives up
            saw.set()
            return 502, {"error": "client gone"}, {}

        server, port = await _serve_stream(handler)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET /api/live/rt.flv HTTP/1.1\r\nHost: x\r\n\r\n")
            await w.drain()
            await asyncio.sleep(0.1)
            w.close()
            await asyncio.wait_for(saw.wait(), 2)
        finally:
            await httpd.stop(server)
    run(main())


def test_watching_the_client_leaves_the_next_request_intact():
    """The watch is dropped once the answer is sent: it must not eat the start of the next request."""
    async def main():
        seen = []

        async def handler(req):
            req.gone()
            seen.append(req.path)
            return 200, {"n": len(seen)}, {}

        server, port = await _serve_stream(handler)
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            for path in (b"/a", b"/b"):
                w.write(b"GET " + path + b" HTTP/1.1\r\nHost: x\r\n\r\n")
                await w.drain()
                head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 2)
                n = int(head.split(b"Content-Length: ")[1].split(b"\r\n")[0])
                await r.readexactly(n)
            assert seen == ["/a", "/b"]
            w.close()
        finally:
            await httpd.stop(server)
    run(main())

