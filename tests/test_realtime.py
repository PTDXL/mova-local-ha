"""Slice 13, add-on side: GET /api/live/rt.flv, viewer counting, keep-alive, monitor end (VIDEO §5.7, R8)."""
import asyncio
import contextlib
import json
import time

import pytest
from conftest import http_request
from test_camera import PIN, op, robot_side, until
from test_cloud_api import app_ctx, cfg, ctrl, reply, run

from mova_local import camera, httpd
from mova_local.__main__ import start

FLV = b"FLV\x01\x05" + b"\x00" * 4000


@contextlib.asynccontextmanager
async def fake_hub(status=200, pieces=50, first=None, hang=False, quiet=False, delay=0):
    """Stands in for the hub's /live.flv: streams pieces until the client goes, or answers status.
    first: the status of the first request only (then status). hang: never answer (a puller still waiting).
    quiet: after the pieces, send nothing more and do not end (the robot after a monitor end).
    delay: seconds before each answer (a pull the robot leaves unanswered)."""
    seen = {"requests": 0, "closed": 0}

    async def handle(req):
        seen["requests"] += 1
        await asyncio.sleep(delay)
        if hang:
            await asyncio.sleep(3600)
        if first is not None and seen["requests"] == 1:
            return first, {"error": "x"}, {}
        if status != 200:
            return status, {"error": "x"}, {}
        left = iter([FLV] + [b"\x09" * 1000] * pieces)

        async def read():
            await asyncio.sleep(0.01)
            piece = next(left, b"")
            if not piece and quiet:
                await asyncio.sleep(3600)
            return piece

        async def close():
            seen["closed"] += 1
        return 200, httpd.Stream(read, close), {"Content-Type": "video/x-flv"}
    server = await httpd.serve("127.0.0.1", 0, handle)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/live.flv", seen
    finally:
        await httpd.stop(server)


async def open_flv(app):
    port = app.web.sockets[0].getsockname()[1]
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(b"GET /api/live/rt.flv HTTP/1.1\r\nHost: addon\r\n\r\n")
    head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 5)
    return int(head.split(b" ")[1]), head.decode(), r, w


def monitors(seen):
    return [v for k, v in seen if k == (1, 1)]


def test_rt_flv_plays_then_monitor_end_on_leave(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "KEEPALIVE", 0.05)

    async def go():
        async with fake_hub(pieces=10000) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, head, r, w = await open_flv(app)
                assert status == 200 and "video/x-flv" in head and "Connection: close" in head
                data = b""
                while len(data) < len(FLV) + 5000:
                    data += await asyncio.wait_for(r.read(65536), 5)
                assert data.startswith(FLV)
                await until(lambda: sum(1 for k, _ in seen if k == (1, 6)) >= 2)  # keep-alive while viewing
                assert app.camera.viewers == 1
                w.close()  # the last viewer leaves
                await until(lambda: len(monitors(seen)) == 2)
                await until(lambda: hub["closed"] == 1)
                start_v, end_v = monitors(seen)
                session = start_v["session"]
                assert start_v["operation"] == "start" and end_v["operation"] == "end"
                for k in ("token", "channelId", "encryptionKey"):
                    assert start_v[k] and end_v[k] == start_v[k]  # non-empty, same extra fields on end
                assert end_v["session"] == session and len(session) == 32
                unlock = next(v for k, v in seen if k == (4, 1102))
                assert unlock["session"] == session
                kinds = [k for k, _ in seen]
                assert kinds.index((4, 1102)) < kinds.index((1, 1))  # PIN unlock before monitor start
                assert all(v == {"operType": "keep_alive", "session": session} for k, v in seen if k == (1, 6))
                n = len(seen)
                await asyncio.sleep(0.2)
                assert len(seen) == n and app.camera.viewers == 0  # keep-alive stopped with the last viewer
                bot.cancel()
    run(go())


def test_two_viewers_one_start_end_after_the_last(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url="http://127.0.0.1:9/live.flv") as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            cam = app.camera
            await cam.open_viewer()
            await cam.open_viewer()
            assert [v["operation"] for v in monitors(seen)] == ["start"] and cam.viewers == 2
            await cam.close_viewer()
            await asyncio.sleep(0.1)
            assert [v["operation"] for v in monitors(seen)] == ["start"]
            await cam.close_viewer()
            assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and cam.viewers == 0
            await cam.close_viewer()  # an extra close sends nothing
            await asyncio.sleep(0.1)
            assert len(monitors(seen)) == 2
            bot.cancel()
    run(go())


def test_failed_start_lets_the_next_viewer_start_again(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url="http://127.0.0.1:9/live.flv") as (app, c, _, _):
            cam = app.camera
            task = asyncio.create_task(cam.open_viewer())
            cmd = await ctrl(c)
            assert op(cmd)[0] == (4, 1102)
            await reply(c, cmd["id"], {"code": 2, "out": []})
            cmd = await ctrl(c)
            assert op(cmd)[1]["operation"] == "start"
            await reply(c, cmd["id"], {"code": -1, "out": [{"piid": 1, "value": "fail"}]})
            with pytest.raises(camera.ClipFailed):
                await task
            assert cam.viewers == 0 and cam._keep is None
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            await cam.open_viewer()  # positive control: the next viewer sends the start again
            assert [v["operation"] for v in monitors(seen)] == ["start"] and cam.viewers == 1
            await cam.close_viewer()
            bot.cancel()
    run(go())


def test_a_viewer_leaving_a_quiet_stream_ends_the_monitor_at_once(tls_files, tmp_path):
    """After a monitor end the robot sends nothing more. A viewer that leaves then is released at once, not when the
    hub read times out (RT_READ_TIMEOUT): until then the hub's puller holds the robot's one video connection."""
    async def go():
        async with fake_hub(pieces=0, quiet=True) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, _, r, w = await open_flv(app)
                assert status == 200 and await r.readexactly(len(FLV)) == FLV
                w.close()  # the viewer leaves while the hub sends nothing
                await until(lambda: len(monitors(seen)) == 2, timeout=3)
                assert app.camera.viewers == 0
                bot.cancel()
    run(go())


def test_a_viewer_leaving_during_the_start_stops_the_pulls(tls_files, tmp_path):
    """A client that gives up during the start (HA's 6 s warm-up call) must not keep the robot's video for the rest
    of the start: the voice was refused meanwhile ("real-time video is open")."""
    async def go():
        async with fake_hub(status=502, delay=0.2) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                port = app.web.sockets[0].getsockname()[1]
                r, w = await asyncio.open_connection("127.0.0.1", port)
                w.write(b"GET /api/live/rt.flv HTTP/1.1\r\nHost: addon\r\n\r\n")
                await w.drain()
                await until(lambda: hub["requests"] >= 2)
                w.close()  # the client gives up during the start
                await until(lambda: len(monitors(seen)) == 2, timeout=2)  # before: every pull, about 6 s
                assert app.camera.viewers == 0 and hub["requests"] <= 4
                bot.cancel()
    run(go())


def test_hub_error_gives_502_and_ends_the_monitor(tls_files, tmp_path):
    async def go():
        async with fake_hub(status=503) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, head, r, w = await open_flv(app)
                assert status == 502 and hub["requests"] == 1
                n = int(next(x.split(":")[1] for x in head.split("\r\n") if x.lower().startswith("content-length:")))
                assert b"has not registered" in await asyncio.wait_for(r.readexactly(n), 5)  # live 14/12
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_unreachable_hub_gives_502_and_ends_the_monitor(tls_files, tmp_path):
    async def go():
        async with fake_hub() as (url, _):
            pass  # the port is closed again
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            status, _, _, w = await open_flv(app)
            assert status == 502 and [v["operation"] for v in monitors(seen)] == ["start", "end"]
            w.close()
            bot.cancel()
    run(go())


@pytest.mark.parametrize("opts", [{"camera_pin": PIN}, {"rt_url": "http://127.0.0.1:9/live.flv"}])
def test_404_when_not_configured(tls_files, tmp_path, opts):
    async def go():
        async with app_ctx(tls_files, tmp_path, **opts) as (app, c, _, _):
            status, _, _, w = await open_flv(app)
            assert status == 404
            w.close()
            await c.nothing()
    run(go())


def test_offline_robot_502_and_no_viewer_left(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False, camera_pin=PIN,
                           rt_url="http://127.0.0.1:9/live.flv") as (app, _, _, _):
            status, _, _, w = await open_flv(app)
            assert status == 502 and app.camera.viewers == 0
            w.close()
    run(go())


def test_clips_and_real_time_exclude_each_other(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(camera, "CLIP_S", 30.0)

    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url="http://127.0.0.1:9/live.flv") as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            port = app.web.sockets[0].getsockname()[1]
            cam = app.camera
            await cam.open_viewer()
            status, _, _ = await http_request(port, "GET", "/api/live/index.m3u8", tls=False)
            assert status == 409 and not cam.running  # clips refused while real time is open
            await cam.close_viewer()
            cam.hit()
            cam.start()  # positive control: clips start once no viewer is left
            await until(lambda: any(v.get("operation") == "start" for k, v in seen if k == (1, 4)))
            status, _, _, w = await open_flv(app)
            assert status == 409 and cam.viewers == 0  # real time refused while clips run
            w.close()
            await cam.stop()
            bot.cancel()
            assert [v["operation"] for v in monitors(seen)] == ["start", "end"]  # only the first viewer's pair
    run(go())


def test_stop_ends_an_open_monitor(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url="http://127.0.0.1:9/live.flv") as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            await app.camera.open_viewer()
            await app.camera.stop()
            assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
            bot.cancel()
    run(go())


@pytest.mark.parametrize("url", ["https://hub.example.test/live.flv", "ftp://x/live.flv", "http:///live.flv",
                                 "http://u:p@hub.example.test/live.flv", "http://hub.example.test:99999/x",
                                 "hub.example.test:8080/live.flv"])
def test_bad_rt_url_stops_start(tls_files, tmp_path, url):
    with pytest.raises(ValueError):
        camera.check_rt_url(url)

    async def go():
        with pytest.raises(ValueError):
            await start(cfg(tls_files, rt_url=url), tmp_path, "127.0.0.1")
    run(go())
    camera.check_rt_url("http://hub.example.test:8080/live.flv")  # positive control
    camera.check_rt_url("")


def test_stream_close_runs_once_even_unread():
    closed = []

    async def go():
        async def close():
            closed.append(1)
        s = httpd.Stream(lambda: None, close)
        await s.aclose()
        await s.aclose()
    run(go())
    assert closed == [1]


@pytest.mark.parametrize("method", ["HEAD", "POST", "PUT"])
@pytest.mark.parametrize("name", ["rt.flv", "index.m3u8"])
def test_only_get_starts_the_camera(tls_files, tmp_path, method, name):
    async def go():
        async with fake_hub() as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                port = app.web.sockets[0].getsockname()[1]
                status, hdrs, _ = await http_request(port, method, f"/api/live/{name}", tls=False)
                assert status == 405 and hdrs["allow"] == "GET"
                await c.nothing()
                assert app.camera.viewers == 0 and not app.camera.running and hub["requests"] == 0
                if name == "rt.flv":  # positive control: GET does start it
                    seen = []
                    bot = asyncio.create_task(robot_side(app, c, seen))
                    status, _, _, w = await open_flv(app)
                    assert status == 200 and app.camera.viewers == 1
                    w.close()
                    await until(lambda: len(monitors(seen)) == 2)
                    bot.cancel()
    run(go())


def test_cancel_during_monitor_start_still_sends_monitor_end(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url="http://127.0.0.1:9/live.flv") as (app, c, _, _):
            cam = app.camera
            task = asyncio.create_task(cam.open_viewer())
            cmd = await ctrl(c)
            await reply(c, cmd["id"], {"code": 2, "out": []})  # PIN unlock
            cmd = await ctrl(c)
            assert op(cmd)[1]["operation"] == "start"  # never answered: the viewer request goes away meanwhile
            task.cancel()
            cmd = await ctrl(c)
            assert op(cmd)[1]["operation"] == "end"  # the robot may have started anyway (R8)
            await reply(c, cmd["id"], {"code": 0, "out": []})
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cam.viewers == 0 and cam._rt is None and cam._keep is None
    run(go())


def test_a_cold_start_502_is_retried_once_on_the_same_monitor(tls_files, tmp_path):
    """Live 06/12: the first pull after the robot sat idle often gets no video within the puller's 15 s; the next
    one, seconds later, streams. The hub answers 502 then; one retry keeps the monitor open."""
    async def go():
        async with fake_hub(first=502, pieces=100) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, _, r, w = await open_flv(app)
                assert status == 200 and hub["requests"] == 2
                assert [v["operation"] for v in monitors(seen)] == ["start"]  # one monitor for both pulls
                w.close()
                await until(lambda: len(monitors(seen)) == 2)  # the viewer left: monitor end
                bot.cancel()
    run(go())


def test_an_unreachable_video_service_is_retried_and_named(tls_files, tmp_path, monkeypatch):
    """Hub 504 (the robot's video service is reconnecting after its Wi-Fi did, live 13/12): retried like a 502, as
    the robot may report its new address meanwhile, then named in the answer instead of Do Not Disturb."""
    monkeypatch.setattr(camera, "RT_ATTEMPTS", 3)

    async def go():
        async with fake_hub(status=504) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, head, r, w = await open_flv(app)
                n = int(next(x.split(":")[1] for x in head.split("\r\n") if x.lower().startswith("content-length:")))
                body = await asyncio.wait_for(r.readexactly(n), 5)
                assert status == 502 and hub["requests"] == 3
                assert b"reconnecting" in body and b"Do Not Disturb" not in body
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_an_unreachable_video_service_is_named_at_real_timing(tls_files, tmp_path, monkeypatch):
    """At 1/10 of the real timing (15 s handshake before each 504, RT_TOTAL 27 s), the pull after the first 504
    runs out of time; the answer still names the cause (Fable review of 0.3.17)."""
    monkeypatch.setattr(camera, "RT_TOTAL", 2.7)
    monkeypatch.setattr(camera, "RT_LAST_READ", 0.2)
    monkeypatch.setattr(camera, "RT_READ_TIMEOUT", 2.0)

    async def go():
        async with fake_hub(status=504, delay=1.55) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, head, r, w = await open_flv(app)
                n = int(next(x.split(":")[1] for x in head.split("\r\n") if x.lower().startswith("content-length:")))
                body = await asyncio.wait_for(r.readexactly(n), 5)
                assert status == 502 and b"reconnecting" in body, body
                await until(lambda: len(monitors(seen)) == 2)
                assert app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_a_502_on_every_try_gives_502_and_ends_the_monitor(tls_files, tmp_path):
    async def go():
        async with fake_hub(status=502) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, _, _, w = await open_flv(app)
                assert status == 502 and hub["requests"] == camera.RT_ATTEMPTS
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_no_pull_after_rt_total_counting_the_dreame_wait_for_the_hub(tls_files, tmp_path, monkeypatch):
    """A Dreame robot's video SDK reaches the hub only after the monitor start (hub 503, retried every 2 s). That
    wait counts in RT_TOTAL: Home Assistant's 30 s run from the request, not from the first pull."""
    monkeypatch.setattr(camera, "RT_TOTAL", 1.0)

    async def go():
        async with fake_hub(first=503, status=502) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                app.camera.tx_channel = "PK/DN"
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                status, _, _, w = await open_flv(app)
                assert status == 502 and hub["requests"] == 2  # the 503, then one pull: 2 s gone already
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_the_last_pull_read_ends_with_rt_total(tls_files, tmp_path, monkeypatch):
    """The hub read of a pull counts in RT_TOTAL (review of #19): a pull the hub leaves unanswered ends the start at
    RT_TOTAL, not RT_READ_TIMEOUT (20 s) later, past Home Assistant's 30 s."""
    monkeypatch.setattr(camera, "RT_TOTAL", 1.0)
    monkeypatch.setattr(camera, "RT_LAST_READ", 0.3)

    async def go():
        async with fake_hub(hang=True) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                t0 = time.monotonic()
                status, _, _, w = await open_flv(app)  # open_flv gives up after 5 s
                assert status == 502 and time.monotonic() - t0 < 3
                await until(lambda: len(monitors(seen)) == 2)
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                w.close()
                bot.cancel()
    run(go())


def test_a_cancelled_pull_leaves_no_viewer_and_ends_the_monitor(tls_files, tmp_path):
    """Live 06/12: the setup check's 15 s timeout cancelled pull_frame while the hub's puller still waited (it gives
    up after ~60 s). The viewer was never released: the robot kept encoding and later checks were skipped."""
    async def go():
        async with fake_hub(hang=True) as (url, hub):
            async with app_ctx(tls_files, tmp_path, camera_pin=PIN, rt_url=url) as (app, c, _, _):
                seen = []
                bot = asyncio.create_task(robot_side(app, c, seen))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(app.camera.pull_frame(), 0.5)
                await until(lambda: len(monitors(seen)) == 2)
                assert [v["operation"] for v in monitors(seen)] == ["start", "end"] and app.camera.viewers == 0
                bot.cancel()
    run(go())
