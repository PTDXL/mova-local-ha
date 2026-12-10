"""LinkVisual monitor for an outside client (camera.LinkVisual, option camera_linkvisual): start, stop and state
routes around the camera's own viewer, through the real guard."""
import asyncio
import json
from types import SimpleNamespace

from mova_local import camera
from mova_local.guard import INTERNAL, Guard
from mova_local.store import Store

PIN = "1234"
IOT_ID = "AbCdEf0123456789_x"  # placeholder, not a real iotId


class Robot:
    """The guard (as robot.call), then the robot's answers to the camera actions."""

    def __init__(self, store, start_code=0):
        self.guard, self.sent, self.start_code = Guard(store), [], start_code

    async def call(self, method, params, timeout=None, origin=INTERNAL):
        safe = self.guard.check(method, params, origin)
        self.sent.append(safe)
        piid = safe["in"][0]["piid"]
        if (safe["aiid"], piid) == (4, 1102):
            return {"code": 0, "out": [{"piid": 1102, "value": json.dumps({"code": 2, "fail": 0})}]}
        if (safe["aiid"], piid) == (1, 1) and json.loads(safe["in"][0]["value"])["operation"] == "start":
            return {"code": self.start_code}
        return {"code": 0}


class Ctx:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def call(self, method, params, key=None, period=1.0):
        self.calls.append((method, params))
        return self.reply


def make(tmp_path, enabled=True, **kw):
    store = Store(tmp_path)
    robot = Robot(store, **kw)
    cam = camera.Camera(robot, store, PIN)
    return camera.LinkVisual(cam, enabled), robot, cam


def values(robot):
    return [(p["aiid"], p["in"][0]["piid"], json.loads(p["in"][0]["value"])) for p in robot.sent]


def route(lv, method, path):
    handler, peer = lv.routes[(method, path)]
    assert peer == "ha"
    return handler


def run(coro):
    return asyncio.run(coro)


def test_start_sends_the_linkvisual_monitor_start_and_stop_ends_it(tmp_path):
    lv, robot, cam = make(tmp_path)

    async def go():
        status, body, _ = await route(lv, "POST", "/api/linkvisual/start")(None, None, {"channelId": IOT_ID})
        assert status == 200 and body["ok"] and cam.viewers == 1
        if cam._keep is not None:
            cam._keep.cancel()  # no keep-alive in this test
        status2, body2, _ = await route(lv, "POST", "/api/linkvisual/stop")(None, None, {})
        return body["session"], status2, body2

    session, status2, body2 = run(go())
    assert status2 == 200 and body2 == {"ok": True, "open": False} and cam.viewers == 0 and lv.session is None
    sent = values(robot)
    assert [(a, p) for a, p, _ in sent] == [(4, 1102), (1, 1), (1, 1)]
    start, end = sent[1][2], sent[2][2]
    assert start == {"operType": "monitor", "operation": "start", "token": "alify", "area": "4",
                     "channelId": IOT_ID, "session": session}
    assert end["operation"] == "end" and end["token"] == "alify" and end["channelId"] == IOT_ID


def test_off_by_default_answers_404_and_sends_nothing(tmp_path):
    lv, robot, cam = make(tmp_path, enabled=False)
    for method, path, body in (("POST", "/api/linkvisual/start", {"channelId": IOT_ID}),
                               ("POST", "/api/linkvisual/stop", {}), ("GET", "/api/linkvisual/state", None)):
        status, _, _ = run(route(lv, method, path)(Ctx([]), None, body))
        assert status == 404
    assert robot.sent == [] and cam.viewers == 0


def test_start_refuses_a_bad_body(tmp_path):
    lv, robot, _ = make(tmp_path)
    for body in ({}, {"channelId": ""}, {"channelId": "a b"}, {"channelId": "x" * 65}, {"channelId": 5},
                 {"channelId": IOT_ID, "token": "x"}):
        status, _, _ = run(route(lv, "POST", "/api/linkvisual/start")(None, None, body))
        assert status == 400
    assert robot.sent == []


def test_a_refused_start_answers_502_and_leaves_no_viewer(tmp_path):
    lv, robot, cam = make(tmp_path, start_code=-1)
    status, body, _ = run(route(lv, "POST", "/api/linkvisual/start")(None, None, {"channelId": IOT_ID}))
    assert status == 502 and body["error"] == "camera start failed" and cam.viewers == 0 and lv.session is None


def test_a_second_start_while_open_answers_409(tmp_path):
    lv, robot, cam = make(tmp_path)

    async def go():
        start = route(lv, "POST", "/api/linkvisual/start")
        first = await start(None, None, {"channelId": IOT_ID})
        second = await start(None, None, {"channelId": IOT_ID})
        if cam._keep is not None:
            cam._keep.cancel()
        await route(lv, "POST", "/api/linkvisual/stop")(None, None, {})
        return first[0], second[0]

    assert run(go()) == (200, 409)


def test_another_viewer_keeps_the_start_out(tmp_path):
    lv, robot, cam = make(tmp_path)
    cam.viewers = 1  # e.g. a take photo holds the camera
    cam._rt = ("0" * 32, {})
    status, _, _ = run(route(lv, "POST", "/api/linkvisual/start")(None, None, {"channelId": IOT_ID}))
    assert status == 409 and robot.sent == []


def test_state_reads_10001_1(tmp_path):
    lv, _, _ = make(tmp_path)
    ctx = Ctx([{"siid": 10001, "piid": 1, "code": 0, "value": '{"status":0}'}])
    status, body, _ = run(route(lv, "GET", "/api/linkvisual/state")(ctx, SimpleNamespace(), None))
    assert status == 200 and body == {"ok": True, "open": False, "code": 0, "value": '{"status":0}'}
    assert ctx.calls == [("get_properties", [{"siid": 10001, "piid": 1}])]
