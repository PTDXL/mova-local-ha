"""Slice 12: near-live clips to HLS (VIDEO §4, RULES R2/R3/R8). Fake robot, fake ffmpeg."""
import asyncio
import hashlib
import json
import sys

import pytest
from conftest import http_request
from test_cloud_api import app_ctx, ctrl, reply, run

from mova_local import camera, guard

PIN = "PIN-PLACEHOLDER-2468"
# Code-built H.264: a P frame before the SPS (trimmed), then SPS, PPS, one IDR and 14 P frames = 15 frames = 1 s.
LEAD = b"\x00\x00\x01\x41lead"
CLIP = LEAD + b"\x00\x00\x00\x01\x67sps" + b"\x00\x00\x00\x01\x68pps" + b"\x00\x00\x01\x65idr" \
    + b"".join(b"\x00\x00\x01\x41p%d" % i for i in range(14))


def test_frames_and_trim():
    assert camera.trim(CLIP).startswith(camera.SPS)
    assert camera.frames(camera.trim(CLIP)) == 15
    assert camera.frames(CLIP) == 16  # the leading P frame counts until trimmed
    assert camera.trim(LEAD) == b"" and camera.frames(b"") == 0


@pytest.fixture
def fast(monkeypatch, tmp_path):
    """Short timings and a fake ffmpeg that copies its input and logs its arguments."""
    for name, value in (("CLIP_S", 0.02), ("GAP", 0.02), ("UPLOAD_DELAY", 0.0), ("POLL", 0.01),
                        ("FAIL_WAIT", 0.01), ("NO_PART", 0.3)):
        monkeypatch.setattr(camera, name, value)
    log = tmp_path / "ffmpeg-args.jsonl"
    fake = tmp_path / "fake-ffmpeg"
    fake.write_text(f"#!{sys.executable}\nimport json, shutil, sys\n"
                    f"open({str(log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
                    "a = sys.argv\nshutil.copyfile(a[a.index('-i') + 1], a[-1])\n")
    fake.chmod(0o755)
    monkeypatch.setattr(camera, "FFMPEG", str(fake))
    return log


async def put(app, obj, data):
    port = app.uploads.sockets[0].getsockname()[1]
    status, _, _ = await http_request(port, "PUT", f"/upload/camera/{obj}?Expires=1", data, tls=False)
    assert status == 200


async def web(app, target, method="GET"):
    port = app.web.sockets[0].getsockname()[1]
    return await http_request(port, method, target, tls=False)


def op(cmd):
    """(aiid, piid, decoded value) of a siid 10001 action, or the 4/6 marker."""
    p = cmd["params"]
    if (p.get("siid"), p.get("aiid")) == (4, 6):
        return "upload", json.loads(p["in"][0]["value"])
    assert p["siid"] == camera.SIID
    return (p["aiid"], p["in"][0]["piid"]), json.loads(p["in"][0]["value"])


async def robot_side(app, c, seen, upload_code=0, clip=CLIP, on_upload=None):
    """Answer every command like the robot: unlock code 2, others 0; a 4/6 is followed by the PUT."""
    while True:
        cmd = await ctrl(c, timeout=30)
        kind, value = op(cmd)
        seen.append((kind, value))
        if kind == (4, 1102):
            await reply(c, cmd["id"], {"code": 2, "out": []})
        elif kind == "upload":
            await reply(c, cmd["id"], {"code": upload_code, "out": []})
            if on_upload is not None:
                on_upload(sum(1 for k, _ in seen if k == "upload"))
            if upload_code == 0 and clip is not None:
                await put(app, value["object"], clip)
        else:
            await reply(c, cmd["id"], {"code": 0, "out": []})


async def until(cond, timeout=5.0):
    async def wait():
        while not cond():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


def aireport(seen):
    return [(v["operation"], v["filename"]) for k, v in seen if k == (1, 4)]


def test_five_clips_five_segments_and_stop_ends_with_interupt(tls_files, tmp_path, fast, monkeypatch):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            seen = []

            def fifth(n):  # from the 6th clip on, a clip stays open until stop (no race with the poll below)
                if n == 5:
                    monkeypatch.setattr(camera, "CLIP_S", 30.0)
            bot = asyncio.create_task(robot_side(app, c, seen, on_upload=fifth))
            status, hdrs, body = await web(app, "/api/live/index.m3u8")  # waits for the first segment
            assert status == 200 and hdrs["content-type"] == "application/vnd.apple.mpegurl"
            assert b"#EXT-X-MEDIA-SEQUENCE:0" in body and b"s0.ts" in body
            await until(lambda: app.camera._seq >= 5)
            assert len(app.camera.segments) == 5  # acceptance: 5 clips -> 5 segments
            status, _, body = await web(app, "/api/live/index.m3u8")
            text = body.decode()
            assert status == 200 and text.count("#EXTINF:1.000,") == 5 and "#EXT-X-TARGETDURATION:2" in text
            assert [ln for ln in text.splitlines() if ln.endswith(".ts")] == [f"s{i}.ts" for i in range(5)]
            status, hdrs, data = await web(app, "/api/live/s0.ts")
            assert (status, hdrs["content-type"]) == (200, "video/mp2t") and data == camera.trim(CLIP)

            await until(lambda: len(aireport(seen)) == 11)  # the 6th clip's start
            assert aireport(seen)[-1][0] == "start"
            open_name = aireport(seen)[-1][1]
            await app.camera.stop()
            await until(lambda: aireport(seen)[-1][0] == "interupt")
            bot.cancel()
            ops = aireport(seen)
            assert ops[-1] == ("interupt", open_name)  # acceptance: stop leaves the last command interupt
            assert all(o in ("start", "interupt") for o, _ in ops) and "stop" not in {o for o, _ in ops}

            # every clip: unlock, start, interupt, one 4/6 of its own fresh path; names never reused
            names = [n for o, n in ops if o == "start"]
            assert len(set(names)) == len(names) == 6 and names == sorted(names)
            uploads = [v for k, v in seen if k == "upload"]
            assert uploads == [{"name": f"/data/log/ai_record/{n}.h264", "object": f"live_{n}.h264", "pwd": ""}
                               for n in names[:5]]
            ledger = (tmp_path / "ai_image_requests.txt").read_text().splitlines()
            assert ledger == [u["name"] for u in uploads]
            unlocks = [v for k, v in seen if k == (4, 1102)]
            assert unlocks[0] == {"oldcode": hashlib.sha256(PIN.encode()).hexdigest(), "lazymode": 0,
                                  "session": unlocks[0]["session"]}
            assert len(unlocks) == 7  # loop start + one per clip
            assert {v["session"] for k, v in seen if k != "upload"} == {unlocks[0]["session"]}
            assert len(unlocks[0]["session"]) == 32
            assert not list((tmp_path / "uploads/camera").iterdir())  # uploaded clips deleted
    run(go())
    offsets = [a[a.index("-output_ts_offset") + 1] for a in map(json.loads, fast.read_text().splitlines())]
    assert offsets == ["0.000", "1.000", "2.000", "3.000", "4.000"]  # segments join up
    args = json.loads(fast.read_text().splitlines()[0])
    assert args[args.index("-f") + 1] == "h264" and args[args.index("-r") + 1] == "15"
    assert args[args.index("-c:v") + 1] == "copy" and args[-3:-1] == ["-f", "mpegts"]


def test_window_keeps_six_segments(tls_files, tmp_path, fast):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            app.camera.hit()
            app.camera.start()
            await until(lambda: app.camera._seq >= 8)
            await app.camera.stop()
            bot.cancel()
            seqs = [s for s, _ in app.camera.segments]
            assert seqs == list(range(app.camera._seq - 6, app.camera._seq))
            assert sorted(p.name for p in (tmp_path / "live").iterdir()) == sorted(f"s{s}.ts" for s in seqs)
            assert f"#EXT-X-MEDIA-SEQUENCE:{seqs[0]}" in app.camera.playlist()
    run(go())


def test_no_pin_404_and_nothing_sent(tls_files, tmp_path, fast):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, _, _):
            status, _, _ = await web(app, "/api/live/index.m3u8")
            assert status == 404 and not app.camera.running
            await c.nothing()
    run(go())


def test_failed_upload_is_not_retried_and_the_loop_goes_on(tls_files, tmp_path, fast):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen, upload_code=-2))
            app.camera.hit()
            app.camera.start()
            await until(lambda: len([k for k, _ in seen if k == "upload"]) >= 3)
            await app.camera.stop()
            bot.cancel()
            names = [v["name"] for k, v in seen if k == "upload"]
            assert len(set(names)) == len(names)  # R3: a failed path is never asked again
            assert "-2" in app.camera.status()["error"] and app.camera.segments == []
            assert aireport(seen)[-1][0] == "interupt"
    run(go())


@pytest.mark.parametrize("clip", [None, LEAD])  # no upload at all; an upload without an SPS (zero frames)
def test_bad_clip_fails_and_upload_is_deleted(tls_files, tmp_path, fast, clip):
    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen, clip=clip))
            app.camera.hit()
            app.camera.start()
            await until(lambda: app.camera.error is not None)
            await app.camera.stop()
            bot.cancel()
            assert app.camera.segments == []
            assert ("no upload started" if clip is None else "no frames") in app.camera.error
            assert not (tmp_path / "uploads/camera").exists() or not list((tmp_path / "uploads/camera").iterdir())
    run(go())


def test_idle_loop_stops_with_the_robot_not_recording(tls_files, tmp_path, fast, monkeypatch):
    monkeypatch.setattr(camera, "IDLE_STOP", 0.2)

    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            seen = []
            bot = asyncio.create_task(robot_side(app, c, seen))
            app.camera.hit()
            app.camera.start()
            await until(lambda: not app.camera.running)
            bot.cancel()
            assert app.camera._open is None and aireport(seen)[-1][0] == "interupt"
    run(go())


def test_offline_robot_fails_the_loop_at_once(tls_files, tmp_path, fast):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False, camera_pin=PIN) as (app, _, _, _):
            status, _, body = await web(app, "/api/live/index.m3u8")
            assert status == 503 and not app.camera.running
            assert "not connected" in app.camera.error and json.loads(body)["error"] == app.camera.error
    run(go())


def test_clip_uploads_pass_the_guard_as_internal(tls_files, tmp_path, fast, monkeypatch):
    origins = []
    real = guard.Guard.check

    def spy(self, method, params, origin):
        origins.append((method, params.get("siid") if isinstance(params, dict) else None, origin))
        return real(self, method, params, origin)
    monkeypatch.setattr(guard.Guard, "check", spy)

    async def go():
        async with app_ctx(tls_files, tmp_path, camera_pin=PIN) as (app, c, _, _):
            bot = asyncio.create_task(robot_side(app, c, []))
            app.camera.hit()
            app.camera.start()
            await until(lambda: app.camera._seq >= 1)
            await app.camera.stop()
            bot.cancel()
            assert ("action", 4, "internal") in origins and all(o == "internal" for *_, o in origins)
    run(go())


@pytest.mark.parametrize("target, status", [
    ("/api/live/status", 200),
    ("/api/hassio_ingress/tok/api/live/status", 200),
    ("/api/live/s0.ts", 404),
    ("/api/live/s01.ts", 404),
    ("/api/live/s-1.ts", 404),
    ("/api/live/../state", 404),
    ("/api/live/other", 404),
])
def test_live_routes(tls_files, tmp_path, target, status):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False, camera_pin=PIN) as (app, _, _, _):
            code, _, body = await web(app, target)
            assert code == status
            if status == 200:
                assert json.loads(body) == {"running": False, "segments": 0, "seq": 0, "error": None}
            assert (await web(app, "/api/live/status", "POST"))[0] == 405
    run(go())


def test_clip_names_never_repeat_within_one_millisecond(tmp_path):
    from mova_local.store import Store
    cam = camera.Camera(None, Store(tmp_path), PIN, wall=lambda: 1700000000.0)
    assert [cam._name() for _ in range(3)] == ["lv1700000000000", "lv1700000000001", "lv1700000000002"]


# failure backoff and monitor start timeout (fake robot, no broker)


class FakeRobot:
    """robot.call stand-in: answer(key, value) gives each reply, key = (siid, aiid, piid)."""

    def __init__(self, answer):
        self.answer, self.ops = answer, []
        self.guard = type("G", (), {"issue": staticmethod(lambda path: None)})

    async def call(self, method, params, timeout=None):
        key = (params["siid"], params["aiid"], params["in"][0]["piid"])
        value = json.loads(params["in"][0]["value"])
        self.ops.append((key, value))
        return await self.answer(key, value)

    def count(self, op):
        return sum(1 for k, v in self.ops if k == (camera.SIID, 1, 4) and v["operation"] == op)


def fake_camera(tmp_path, answer, rt_url=""):
    from mova_local.store import Store
    robot = FakeRobot(answer)
    return robot, camera.Camera(robot, Store(tmp_path), PIN, rt_url)


async def bot_answer(key, value, start=0, interupt=0, upload=-2):
    if key == (camera.SIID, 4, 1102):
        return {"code": 2}
    if key == (4, 6, 10):
        return {"code": upload}
    code = {"start": start, "interupt": interupt}[value["operation"]]
    if isinstance(code, BaseException):
        raise code
    return {"code": code}


def test_three_failed_clips_in_a_row_stop_the_loop_until_the_next_request(tmp_path, fast):
    async def go():
        robot, cam = fake_camera(tmp_path, lambda k, v: bot_answer(k, v, start=-2))  # e.g. a wrong PIN
        cam.hit()
        cam.start()
        await until(lambda: not cam.running)
        assert robot.count("start") == 3 and "3 clips failed in a row" in cam.error
        cam.start()  # a fresh request after the loop ended tries again
        await until(lambda: not cam.running)
        assert robot.count("start") == 6
    run(go())


def test_old_segments_are_never_served_once_clips_fail(tmp_path, fast, monkeypatch):
    script = iter([True] + [False] * 6)  # one good clip, then the robot stops recording (issue #14: after a reboot)

    async def clip(self, session, name):
        if not next(script):
            raise camera.ClipFailed("upload request answered code -2")
        await self._segment(name, b"\x00" * 64, 10.0)

    async def go():
        robot, cam = fake_camera(tmp_path, bot_answer)
        monkeypatch.setattr(camera.Camera, "_clip", clip)
        monkeypatch.setattr(camera, "FIRST_SEGMENT_WAIT", 3.0)
        cam.hit()
        cam.start()
        await until(lambda: cam.segments)
        await until(lambda: not cam.running)
        assert cam.segments == [] and not list(cam.live.glob("s*.ts"))
        assert (await cam.handle("GET", "s0.ts"))[0] == 404
        status, body, _ = await cam.handle("GET", "index.m3u8")  # a new loop starts and fails too
        assert status == 503 and "in a row" in body["error"]
    run(go())


def test_a_good_clip_resets_the_failure_count(tmp_path, fast, monkeypatch):
    script = iter([False, False, True, False, False, True, False, False, False, True])
    calls = []

    async def clip(self, session, name):
        calls.append(name)
        if not next(script):
            raise camera.ClipFailed("scripted")

    async def go():
        robot, cam = fake_camera(tmp_path, bot_answer)
        monkeypatch.setattr(camera.Camera, "_clip", clip)
        cam.hit()
        cam.start()
        await until(lambda: not cam.running)
        assert len(calls) == 9  # stops at the third failure in a row, not the third in total
    run(go())


def test_no_new_clip_while_the_last_one_is_still_open(tmp_path, fast):
    async def go():
        robot, cam = fake_camera(tmp_path, lambda k, v: bot_answer(k, v, interupt=TimeoutError()))
        cam.hit()
        cam.start()
        await until(lambda: not cam.running)
        assert robot.count("start") == 1 and robot.count("interupt") >= 3
        assert "interupt failed twice" in cam.error and cam._open is not None
    run(go())


def test_a_clip_closed_on_the_retry_lets_the_loop_go_on(tmp_path, fast):
    fails = iter([TimeoutError(), TimeoutError()])  # in the clip and in the failure path; the retry works

    def answer(k, v):
        return bot_answer(k, v, interupt=next(fails, 0) if v.get("operation") == "interupt" else 0)

    async def go():
        robot, cam = fake_camera(tmp_path, answer)
        cam.hit()
        cam.start()
        await until(lambda: robot.count("start") >= 2)
        await cam.stop()
        assert robot.count("interupt") >= 3 and next(fails, None) is None and cam._open is None
    run(go())


def test_monitor_start_timeout_still_sends_end(tmp_path):
    async def answer(key, value, start):
        if key == (camera.SIID, 4, 1102):
            return {"code": 2}
        if value["operation"] == "start" and isinstance(start, BaseException):
            raise start
        return {"code": start if value["operation"] == "start" else 0}

    def monitor(robot):
        return [v for k, v in robot.ops if k == (camera.SIID, 1, 1)]

    async def go():
        robot, cam = fake_camera(tmp_path, lambda k, v: answer(k, v, TimeoutError()), "http://192.0.2.1/live.flv")
        with pytest.raises(TimeoutError):
            await cam.open_viewer()
        start, end = monitor(robot)  # the robot may have started: end it (R8)
        assert (start["operation"], end["operation"]) == ("start", "end")
        assert {k: end[k] for k in start if k != "operation"} == {k: start[k] for k in start if k != "operation"}
        assert cam.viewers == 0 and cam._rt is None and cam._keep is None

        robot, cam = fake_camera(tmp_path, lambda k, v: answer(k, v, -1), "http://192.0.2.1/live.flv")
        with pytest.raises(camera.ClipFailed):  # refused: nothing started, nothing to end
            await cam.open_viewer()
        assert [v["operation"] for v in monitor(robot)] == ["start"] and cam.viewers == 0 and cam._rt is None
    run(go())


# ---- PLAN3 B1: the 1102 reply's {code, fail} and the PIN latch ----------------------------------------------------

class StubRobot:
    """Answers each 10001 action from a list of replies (the last one repeats); records what was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    async def call(self, method, params, timeout=None):
        self.sent.append(params)
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


def verify_reply(code, fail=0):
    return {"code": 0, "out": [{"piid": 1102, "value": json.dumps({"code": code, "fail": fail})}]}


def stub_camera(tmp_path, *answers, pin=PIN):
    from mova_local.store import Store
    return camera.Camera(StubRobot(*answers), Store(tmp_path), pin)


def verifies(cam):
    return [p for p in cam.robot.sent if p["aiid"] == 4]


@pytest.mark.parametrize("answer", [verify_reply(2), {"code": 2, "out": []}, {"code": 0}, {"code": 0, "out": [5]},
                                    {"code": 0, "out": [{"piid": 1102, "value": "odd"}]}, verify_reply(7)])
def test_unlock_ok_or_unknown_shape_keeps_going(tmp_path, answer):
    cam = stub_camera(tmp_path, answer)
    for _ in range(3):
        run(cam.unlock("s"))
    assert len(verifies(cam)) == 3 and cam.pin_state is None
    assert not (tmp_path / camera.PIN_LATCH).exists()


def test_unlock_returns_the_parsed_code(tmp_path):
    assert run(stub_camera(tmp_path, verify_reply(2)).unlock("s")) == 2
    assert run(stub_camera(tmp_path / "u", {"code": 0}).unlock("s")) is None


@pytest.mark.parametrize("code, fail", [(1, 2), (3, 5)])
def test_wrong_or_locked_pin_latches_and_stops_verifies(tmp_path, code, fail):
    cam = stub_camera(tmp_path, verify_reply(code, fail), verify_reply(2))
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    assert cam.pin_state == {"code": code, "fail": fail}
    for _ in range(3):
        with pytest.raises(camera.ClipFailed):  # PinLocked is a ClipFailed: every camera path already handles it
            run(cam.unlock("s"))
    assert len(verifies(cam)) == 1  # no try burned after the first wrong answer
    raw = (tmp_path / camera.PIN_LATCH).read_text()
    assert PIN not in raw and hashlib.sha256(PIN.encode()).hexdigest() not in raw  # never the PIN or its wire hash
    # the latch outlives a restart
    again = camera.Camera(StubRobot(verify_reply(2)), cam.store, PIN)
    with pytest.raises(camera.PinLocked):
        run(again.unlock("s"))
    assert again.robot.sent == []


def test_latch_cleared_by_hand(tmp_path):
    cam = stub_camera(tmp_path, verify_reply(1, 1), verify_reply(2))
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    cam.clear_pin_latch()
    assert cam.pin_state is None
    assert run(cam.unlock("s")) == 2 and len(verifies(cam)) == 2


@pytest.mark.parametrize("code, fail", [(3, 5), (1, 4)])
def test_hard_latch_outlives_a_pin_change(tmp_path, code, fail):
    """S0 audit: code 3, or one try left: a changed PIN does not drop the latch; only the operator's clear does."""
    cam = stub_camera(tmp_path, verify_reply(code, fail), verify_reply(2))
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    cam.pin = "PIN-PLACEHOLDER-1357"
    assert cam.pin_state == {"code": code, "fail": fail}
    again = camera.Camera(cam.robot, cam.store, "PIN-PLACEHOLDER-1357")  # a restart with another PIN
    with pytest.raises(camera.PinLocked):
        run(again.unlock("s"))
    assert len(verifies(cam)) == 1
    again.reset_pin_latch()
    assert run(again.unlock("s")) == 2


def test_latch_cleared_when_the_pin_changes(tmp_path):
    cam = stub_camera(tmp_path, verify_reply(1, 1), verify_reply(2))
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    cam.pin = "PIN-PLACEHOLDER-1357"
    assert cam.pin_state is None
    assert run(cam.unlock("s")) == 2
    assert not (tmp_path / camera.PIN_LATCH).exists()
    assert verifies(cam)[-1]["in"][0]["value"] == json.dumps(
        {"oldcode": hashlib.sha256(b"PIN-PLACEHOLDER-1357").hexdigest(), "lazymode": 0, "session": "s"},
        separators=(",", ":"))


def test_latched_viewer_open_is_refused_without_a_verify(tmp_path):
    cam = stub_camera(tmp_path, verify_reply(1, 4))
    with pytest.raises(camera.PinLocked):
        run(cam.open_viewer())
    assert cam.viewers == 0 and len(cam.robot.sent) == 1  # the verify only: no monitor start
    with pytest.raises(camera.PinLocked):
        run(cam.open_viewer())
    assert len(cam.robot.sent) == 1


def test_latched_clip_loop_stops_without_a_verify(tmp_path):
    cam = stub_camera(tmp_path, verify_reply(1, 4))
    cam.hit()
    run(cam._loop())  # the first verify answers wrong: the loop ends, nothing recorded
    run(cam._loop())
    assert [p["aiid"] for p in cam.robot.sent] == [4] and "wrong" in cam.error


def test_unknown_reply_shape_logged_without_values(tmp_path, caplog):
    caplog.set_level("INFO", logger="mova_local.camera")
    echo = {"oldcode": hashlib.sha256(PIN.encode()).hexdigest(), "session": "s"}
    run(stub_camera(tmp_path, {"code": 0, "out": [{"piid": 1102, "value": json.dumps(echo)}]}).unlock("s"))
    (line,) = [m for m in caplog.messages if "reply shape" in m]
    assert "1102" in line and "oldcode" in line and echo["oldcode"] not in line


def test_latch_holds_in_memory_when_the_file_cannot_be_written(tmp_path, monkeypatch):
    cam = stub_camera(tmp_path, verify_reply(1, 1))

    def broken(*a):
        raise OSError("disk full")
    monkeypatch.setattr(cam.store, "write_atomic", broken)
    for _ in range(2):
        with pytest.raises(camera.PinLocked):
            run(cam.unlock("s"))
    assert len(verifies(cam)) == 1 and cam.pin_state == {"code": 1, "fail": 1}
