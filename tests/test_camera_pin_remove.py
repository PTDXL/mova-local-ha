"""Camera PIN removal and first set (option camera_pin_remove): the state read (10001/4 piid 1100), the removal
(1102 then 1103), the button-reset switch (1104), the first set (1101 without oldcode), the marker in setup.json
that stops every PIN verify, and the setup routes.

The robot below sits behind the real guard (INTERNAL origin), so R17 (exact bodies, a ticket of the right kind over
exactly these params) is part of every test. Its replies follow the vendor app's code; no robot has answered these
calls yet. Fixtures are built by code; the PINs are placeholders.
"""
import asyncio
import json

import pytest
from test_camera_pin import INGRESS, NEW, OLD, h, hit
from test_cloud_api import run

from mova_local import camera, onboard, say, web
from mova_local.broker import RobotOffline
from mova_local.config import Config
from mova_local.guard import INTERNAL, Denied, Guard
from mova_local.robot import RobotError
from mova_local.store import Store

NO_PIN = "camera_no_pin"
NAMES = {h(OLD): "old", h(NEW): "new"}
ON = Config(camera_pin_remove=True)


class Bot:
    """A robot with a PIN (pin) or without one (pin None).
    1100 answers out[0].value 0 (no PIN), 3 (locked) or 1 (a PIN is set), with FEATURE when feature is given.
    1102 answers {code, fail} as test_camera_pin's robot; without a PIN it answers wrong (no test may get there).
    1103 removes the PIN and answers "ok". 1104 answers code 0. 1101 {newcode} sets the PIN (value 1) when none is
    set and, with press=True, only once `pressed` is true; else value 0.
    lose: {piid: "before" (times out, nothing applied) | "after" (applied, then times out) | an exception raised
    before anything is applied}. odd: {piid: the reply returned instead, after the robot applied the call}.
    down: every call raises RobotOffline."""

    def __init__(self, store, pin, feature=None, lose=None, odd=None, press=False):
        self.store, self.guard, self.pin, self.feature = store, Guard(store), pin, feature
        self.lose, self.odd, self.press, self.pressed = lose or {}, odd or {}, press, False
        self.fail, self.sent, self.armed, self.down, self.cache, self.at_send = 0, [], None, False, {}, {}

    async def call(self, method, params, timeout=None):
        out = self.guard.check(method, params, INTERNAL)
        if self.down:
            raise RobotOffline()
        self.sent.append(out)
        piid, body = out["in"][0]["piid"], json.loads(out["in"][0]["value"])
        self.at_send[piid] = (setup_json(self.store), timeout)
        how = self.lose.get(piid)
        if how == "before":
            raise TimeoutError
        if isinstance(how, Exception):
            raise how
        reply = getattr(self, f"_{piid}")(body)
        if how == "after":
            raise TimeoutError
        return self.odd.get(piid, reply)

    def _1100(self, body):
        item = {"piid": 1100, "value": 0 if not self.pin else 3 if self.fail >= 5 else 1}
        if self.feature is not None:
            item["FEATURE"] = self.feature
        return {"code": 0, "out": [item]}

    def _1102(self, body):
        if self.pin and self.fail < 5 and body["oldcode"] == h(self.pin):
            code = 2
        else:
            self.fail += 1
            code = 3 if self.fail >= 5 else 1
        return {"code": 0, "out": [{"piid": 1102, "value": json.dumps({"code": code, "fail": self.fail})}]}

    def _1103(self, body):
        self.pin, self.fail = None, 0
        return {"code": 0, "out": [{"piid": 1103, "value": "ok"}]}

    def _1104(self, body):
        self.armed = body["value"]
        return {"code": 0, "out": []}

    def _1101(self, body):
        if "oldcode" in body:  # a PIN change (test_camera_pin covers it)
            ok = bool(self.pin) and body["oldcode"] == h(self.pin)
        else:
            ok = not self.pin and (self.pressed or not self.press)
        if not ok:
            return {"code": 0, "out": [{"piid": 1101, "value": 0}]}
        self.pin = {h(OLD): OLD, h(NEW): NEW}[body["newcode"]]
        return {"code": 0, "out": [{"piid": 1101, "value": 1}]}

    def ops(self):
        """(piid, PIN name or None) per call, never a hash."""
        out = []
        for p in self.sent:
            body = json.loads(p["in"][0]["value"])
            out.append((p["in"][0]["piid"], NAMES.get(body.get("oldcode") or body.get("newcode"))))
        return out

    def piids(self):
        return [p["in"][0]["piid"] for p in self.sent]

    def body(self, i):
        return json.loads(self.sent[i]["in"][0]["value"])


def setup_json(store):
    return json.loads((store.root / "setup.json").read_bytes())


def cam_with(tmp_path, robot_pin=OLD, pin=OLD, setup=None, rt_url="", **kw):
    """A camera running with `pin`, setup.json holding it (or `setup`), and a robot whose PIN is robot_pin."""
    store = Store(tmp_path)
    store.write_atomic("setup.json", json.dumps(setup if setup is not None else {"camera_pin": pin}).encode())
    bot = Bot(store, robot_pin, **kw)
    return bot, camera.Camera(bot, store, pin, rt_url)


def no_pin_cam(tmp_path, **kw):
    """After a removal: the robot has no PIN and setup.json says so."""
    return cam_with(tmp_path, robot_pin=None, pin="", setup={NO_PIN: "yes"}, **kw)


def reply(value, **item):
    return {"code": 0, "out": [{"piid": 0, "value": value, **item}]}


# ---- the state read (1100) ------------------------------------------------------------------------------------

def test_read_sends_one_1100_with_a_session_and_changes_nothing(tmp_path):
    bot, cam = cam_with(tmp_path)
    assert run(cam.read_access()) == ("set", None, None)
    assert bot.piids() == [1100] and set(bot.body(0)) == {"session"} and len(bot.body(0)["session"]) == 32
    assert setup_json(cam.store) == {"camera_pin": OLD} and cam.pin == OLD and cam.no_pin is None


@pytest.mark.parametrize("value, word", [(0, "no_pin"), (1, "set"), (2, "remembered"), (3, "locked"), (7, "set")])
def test_read_maps_the_value_to_a_word(tmp_path, value, word):
    bot, cam = cam_with(tmp_path, odd={1100: reply(value)})
    assert run(cam.read_access())[0] == word


@pytest.mark.parametrize("feature, word", [(None, None), (1, "dock"), ("1", "dock"), (0, "buttons"), (2, "buttons")])
def test_read_maps_the_feature(tmp_path, feature, word):
    bot, cam = cam_with(tmp_path, feature=feature)
    assert run(cam.read_access())[1] == word


ODD_STATE = [reply(False), reply(True), reply("0"), reply(None), reply(0.0), reply(-1), reply([0]), reply({"code": 0}),
             {"code": 0}, {"code": 0, "out": []}, {"code": 0, "out": [0]}, {"code": 0, "out": {"value": 0}},
             {"code": 1, "out": [{"value": 0}]}, {"out": [{"value": 0}]}, {"code": "0", "out": [{"value": 0}]},
             {"code": False, "out": [{"value": 0}]}, None, [], "ok", 0]


@pytest.mark.parametrize("answer", ODD_STATE)
@pytest.mark.parametrize("marker", [None, "pending", "yes"])
def test_read_with_an_unknown_reply_changes_nothing(tmp_path, answer, marker):
    before = {"camera_pin": OLD, **({NO_PIN: marker} if marker else {})}
    bot, cam = cam_with(tmp_path, setup=before, odd={1100: answer})
    assert run(cam.read_access()) == (None, None, None)
    assert setup_json(cam.store) == before and cam.pin == OLD and cam.no_pin == marker


@pytest.mark.parametrize("marker, robot_pin, settled, after, pin", [
    ("pending", None, "removed", {NO_PIN: "yes"}, ""),  # the removal took: the stored PIN goes
    ("pending", OLD, "not_removed", {"camera_pin": OLD}, OLD),  # it did not: back to normal
    (None, None, None, {"camera_pin": OLD}, OLD),  # nothing was removed here: an answer alone records nothing
    ("yes", OLD, "pin_set", {"camera_pin": OLD}, OLD),  # a PIN is back: the marker goes, nothing is stored
    ("yes", None, None, {"camera_pin": OLD, NO_PIN: "yes"}, OLD),
    (None, OLD, None, {"camera_pin": OLD}, OLD),
])
def test_read_settles_the_recorded_state(tmp_path, marker, robot_pin, settled, after, pin):
    bot, cam = cam_with(tmp_path, robot_pin=robot_pin, setup={"camera_pin": OLD, **({NO_PIN: marker} if marker else {})})
    state, _, got = run(cam.read_access())
    assert got == settled and state == ("set" if robot_pin else "no_pin")
    assert setup_json(cam.store) == after and cam.pin == pin and bot.piids() == [1100]


def test_read_records_no_pin_on_a_never_activated_camera(tmp_path):
    bot, cam = cam_with(tmp_path, robot_pin=None, pin="", setup={}, feature=1)
    assert run(cam.read_access()) == ("no_pin", "dock", "no_pin")
    assert setup_json(cam.store) == {NO_PIN: "yes"} and cam.no_pin == "yes" and bot.piids() == [1100]
    assert run(cam.read_access())[2] is None  # recorded once


def test_read_records_nothing_while_the_option_holds_a_pin(tmp_path):
    bot, cam = cam_with(tmp_path, robot_pin=None, pin=OLD, setup={})
    assert run(cam.read_access()) == ("no_pin", None, None)
    assert setup_json(cam.store) == {} and cam.no_pin is None


def test_read_never_stores_a_pin(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    bot.pin = NEW  # a first set whose reply was lost, or a PIN set in the vendor app
    assert run(cam.read_access()) == ("set", None, "pin_set")
    assert setup_json(cam.store) == {} and cam.pin == ""  # the owner saves it in step 2


def test_a_junk_marker_reads_as_unknown(tmp_path):
    bot, cam = cam_with(tmp_path, setup={"camera_pin": OLD, NO_PIN: True})
    assert cam.no_pin == "pending"
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    assert bot.sent == []


def test_read_holds_the_camera_until_the_robot_answered(tmp_path):
    bot, cam = cam_with(tmp_path)
    seen, real = [], bot._1100

    def answer(body):
        seen.append(cam._changing)
        with pytest.raises(camera.Busy):  # a removal cannot start under a state answer that is on its way
            run_now(cam.remove_pin())
        return real(body)

    def run_now(coro):
        try:
            coro.send(None)
        finally:
            coro.close()
    bot._1100 = answer
    run(cam.read_access())
    assert seen == [True] and cam._changing is False and bot.piids() == [1100]


def test_read_refused_while_the_camera_is_in_use(tmp_path):
    bot, cam = cam_with(tmp_path)
    for attr, value in (("viewers", 1), ("_changing", True)):
        setattr(cam, attr, value)
        with pytest.raises(camera.Busy):
            run(cam.read_access())
        setattr(cam, attr, type(value)(0))
    assert bot.sent == []


# ---- the removal (1102, then 1103) ----------------------------------------------------------------------------

def test_remove_verifies_writes_the_marker_then_sends_1103_with_a_ticket(tmp_path):
    bot, cam = cam_with(tmp_path)
    assert run(cam.remove_pin()) == "removed"
    assert bot.ops() == [(1102, "old"), (1103, None)]
    assert set(bot.body(0)) == {"oldcode", "session"} and bot.body(1) == {"session": bot.body(0)["session"]}
    assert bot.at_send[1102][0] == {"camera_pin": OLD}  # the verify comes before the marker
    assert bot.at_send[1103] == ({"camera_pin": OLD, NO_PIN: "pending"}, camera.REMOVE_TIMEOUT)  # marker first
    assert setup_json(cam.store) == {NO_PIN: "yes"} and cam.pin == "" and cam.no_pin == "yes"
    assert bot.pin is None and bot.guard._tickets == {}  # consumed by the 1103


def test_1103_without_a_ticket_is_denied_by_the_guard(tmp_path):
    bot, cam = cam_with(tmp_path)
    with pytest.raises(Denied):
        run(bot.call("action", {"siid": 10001, "aiid": 4, "in": [{"piid": 1103, "value": '{"session":"s"}'}]}))
    assert bot.sent == []


@pytest.mark.parametrize("robot_pin, fail, state", [(NEW, 0, {"code": 1, "fail": 1}), (OLD, 5, {"code": 3, "fail": 6})])
def test_remove_with_a_wrong_or_locked_pin_latches_and_sends_no_1103(tmp_path, robot_pin, fail, state):
    bot, cam = cam_with(tmp_path, robot_pin=robot_pin)
    bot.fail = fail
    with pytest.raises(camera.PinLocked):
        run(cam.remove_pin())
    assert bot.piids() == [1102] and cam.pin_state == state
    assert setup_json(cam.store) == {"camera_pin": OLD} and cam.no_pin is None and bot.pin == robot_pin


@pytest.mark.parametrize("answer", [{"code": 0}, reply(json.dumps({"code": 4})), reply("2"), None])
def test_remove_aborts_on_an_unknown_verify_reply(tmp_path, answer):
    bot, cam = cam_with(tmp_path, odd={1102: answer})
    with pytest.raises(camera.ClipFailed):
        run(cam.remove_pin())
    assert bot.piids() == [1102] and setup_json(cam.store) == {"camera_pin": OLD} and bot.guard._tickets == {}


def test_remove_with_the_robot_gone_before_the_verify_changes_nothing(tmp_path):
    bot, cam = cam_with(tmp_path)
    bot.down = True
    with pytest.raises(RobotOffline):
        run(cam.remove_pin())
    assert setup_json(cam.store) == {"camera_pin": OLD} and cam.no_pin is None


UNKNOWN = [({"lose": {1103: "before"}}, OLD), ({"lose": {1103: "after"}}, None),
           ({"lose": {1103: RobotOffline()}}, OLD), ({"lose": {1103: RobotError(f"bad params {h(OLD)}")}}, OLD)] + \
          [({"odd": {1103: answer}}, None) for answer in (
              reply("OK"), reply("ok "), reply(True), reply(1), reply(0), reply(None), reply(["ok"]), {"code": 0},
              {"code": 0, "out": []}, {"code": 1, "out": [{"value": "ok"}]}, {"out": [{"value": "ok"}]},
              {"code": True, "out": [{"value": "ok"}]}, None, "ok")]


@pytest.mark.parametrize("kw, robot_pin", UNKNOWN)
def test_remove_without_a_clean_ok_is_unknown_and_stops_every_verify(tmp_path, kw, robot_pin):
    bot, cam = cam_with(tmp_path, **kw)
    assert run(cam.remove_pin()) == "unknown"
    assert bot.piids() == [1102, 1103] and bot.pin == robot_pin
    assert setup_json(cam.store) == {"camera_pin": OLD, NO_PIN: "pending"}  # the marker stays, the PIN stays stored
    assert cam.pin == OLD and cam.no_pin == "pending" and bot.guard._tickets == {}
    for c in (cam, camera.Camera(bot, cam.store, OLD)):  # now, and after a restart
        with pytest.raises(camera.PinLocked):
            run(c.unlock("s"))
        c.reset_pin_latch()  # the setup page's "clear the stop" does not lift it
        with pytest.raises(camera.PinLocked):
            run(c.unlock("s"))
    assert bot.piids() == [1102, 1103]


@pytest.mark.parametrize("applied", [True, False])
def test_the_state_read_settles_an_unknown_removal(tmp_path, applied):
    bot, cam = cam_with(tmp_path, lose={1103: "after" if applied else "before"})
    assert run(cam.remove_pin()) == "unknown"
    assert run(cam.read_access())[2] == ("removed" if applied else "not_removed")
    if applied:
        assert setup_json(cam.store) == {NO_PIN: "yes"} and cam.pin == ""
    else:
        assert setup_json(cam.store) == {"camera_pin": OLD} and run(cam.unlock("s")) == 2  # video works again


def test_remove_denied_by_the_guard_drops_the_marker(tmp_path, monkeypatch):
    bot, cam = cam_with(tmp_path)
    monkeypatch.setattr(bot.guard, "issue_edit", lambda kind, digest, name=None: None)  # no ticket issued
    with pytest.raises(Denied):
        run(cam.remove_pin())
    assert bot.piids() == [1102] and setup_json(cam.store) == {"camera_pin": OLD} and cam.pin == OLD
    assert run(cam.unlock("s")) == 2


def test_remove_sends_nothing_when_the_marker_cannot_be_written(tmp_path, monkeypatch):
    bot, cam = cam_with(tmp_path)
    real = cam.store.write_atomic

    def write(name, data):
        if NO_PIN.encode() in data:
            raise OSError("disk full")
        return real(name, data)
    monkeypatch.setattr(cam.store, "write_atomic", write)
    with pytest.raises(camera.ClipFailed):
        run(cam.remove_pin())
    assert bot.piids() == [1102] and bot.pin == OLD and setup_json(cam.store) == {"camera_pin": OLD}
    assert cam._changing is False


def test_remove_whose_last_write_fails_stays_unknown(tmp_path, monkeypatch):
    bot, cam = cam_with(tmp_path)
    real = cam.store.write_atomic

    def write(name, data):
        if b'"yes"' in data:
            raise OSError("disk full")
        return real(name, data)
    monkeypatch.setattr(cam.store, "write_atomic", write)
    assert run(cam.remove_pin()) == "unknown"
    assert setup_json(cam.store) == {"camera_pin": OLD, NO_PIN: "pending"} and cam.no_pin == "pending"


def test_remove_refusals_send_nothing(tmp_path):
    bot, cam = cam_with(tmp_path)
    cam.viewers = 1
    with pytest.raises(camera.Busy):
        run(cam.remove_pin())
    cam.viewers, cam._changing = 0, True
    with pytest.raises(camera.Busy):
        run(cam.remove_pin())
    cam._changing = False
    cam._set_latch(1, 1)
    with pytest.raises(camera.PinLocked):
        run(cam.remove_pin())
    cam.clear_pin_latch()
    cam.store.write_atomic("setup.json", json.dumps({"camera_pin": OLD, "camera_pin_pending": NEW}).encode())
    with pytest.raises(camera.Busy):  # an unsettled PIN change
        run(cam.remove_pin())
    for marker in ("pending", "yes"):
        cam.store.write_atomic("setup.json", json.dumps({"camera_pin": OLD, NO_PIN: marker}).encode())
        with pytest.raises(camera.PinLocked):
            run(cam.remove_pin())
    cam.store.write_atomic("setup.json", b"{}")
    cam.pin = ""
    with pytest.raises(ValueError):
        run(cam.remove_pin())
    assert bot.sent == [] and cam._last_change is None


def test_remove_refused_while_clips_run(tmp_path):
    async def go():
        bot, cam = cam_with(tmp_path)
        cam._task = asyncio.get_running_loop().create_task(asyncio.sleep(5))
        try:
            with pytest.raises(camera.Busy):
                await cam.remove_pin()
        finally:
            cam._task.cancel()
        assert bot.sent == []
    run(go())


def test_one_change_or_removal_per_ten_minutes(tmp_path):
    bot, cam = cam_with(tmp_path)
    assert run(cam.change_pin(NEW)) == "changed"
    with pytest.raises(camera.Busy):
        run(cam.remove_pin())
    assert len(bot.sent) == 3
    cam._last_change -= camera.PIN_CHANGE_PERIOD
    assert run(cam.remove_pin()) == "removed"


def test_a_failed_removal_counts_for_the_rate_limit(tmp_path):
    bot, cam = cam_with(tmp_path, odd={1102: {"code": 0}})
    with pytest.raises(camera.ClipFailed):
        run(cam.remove_pin())
    with pytest.raises(camera.Busy):
        run(cam.remove_pin())
    assert bot.piids() == [1102]


# ---- requirement 4: no 1102 while the robot has no PIN or its state is unknown --------------------------------

RT = "http://127.0.0.1:9/live.flv"  # never reached: the camera stops before the hub


@pytest.fixture(params=["pending", "yes"])
def stopped(request, tmp_path):
    """A camera that still runs with a PIN (the worst case: an option PIN, or an unknown removal) and a marker."""
    return cam_with(tmp_path, setup={"camera_pin": OLD, NO_PIN: request.param}, rt_url=RT)


def test_no_verify_from_a_viewer_or_the_setup_page_video_check(stopped):
    bot, cam = stopped
    for exclusive in (False, True):  # a viewer; say and the assistant open an exclusive one
        with pytest.raises(camera.PinLocked):
            run(cam.open_viewer(exclusive))
    assert run(cam.pull_frame()) == b""  # the setup page's video check
    assert run(cam.handle("GET", "rt.flv"))[0] == 502
    assert bot.sent == [] and cam.viewers == 0 and cam._rt is None


def test_no_verify_from_the_clip_loop(stopped):
    bot, cam = stopped
    cam.hit()
    run(cam._loop())
    assert bot.sent == [] and "PIN checks are stopped" in cam.error

    async def index():
        status, _, _ = await cam.handle("GET", "index.m3u8")
        await cam.stop()
        return status
    assert run(index()) == 503 and bot.sent == []


def test_no_verify_from_say_or_the_assistant(stopped, monkeypatch):
    bot, cam = stopped
    monkeypatch.setenv("SUPERVISOR_TOKEN", "supervisor-token-placeholder-5f3a91")

    async def tts(self, token, engine, message, language, options=None):
        return b"audio", b"flv"
    monkeypatch.setattr(say.Say, "_tts", tts)
    talker = say.Say(cam)
    status, body, _ = run(talker.handle({"message": "hello"}))
    assert (status, body["error"]) == (502, "camera start failed")
    status, body, _ = run(talker.assistant({"stt": "stt.x", "agent": "conversation.x", "tts": "tts.x"}))
    assert (status, body["error"]) == (502, "camera start failed")
    assert bot.sent == [] and cam.viewers == 0


def test_no_verify_from_a_pin_change_or_a_direct_verify(stopped):
    bot, cam = stopped
    with pytest.raises(camera.PinLocked):
        run(cam.change_pin(NEW))
    with pytest.raises(camera.PinLocked):
        run(cam._verify(OLD, "s"))
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    assert bot.sent == []


def test_no_fill_light_command_without_a_viewer(stopped):
    bot, cam = stopped
    light = camera.FillLight(cam)

    async def call(*a, **kw):
        raise AssertionError("nothing may be sent")
    run(light._send(type("Ctx", (), {"call": staticmethod(call)})(), "50"))
    assert bot.sent == []


@pytest.mark.parametrize("marker", ["pending", "yes"])
def test_no_settle_at_start_while_the_marker_exists(tmp_path, marker):
    bot, cam = cam_with(tmp_path, setup={"camera_pin": OLD, "camera_pin_pending": NEW, NO_PIN: marker})
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    with pytest.raises(camera.PinLocked):
        run(cam.open_viewer())
    assert bot.sent == [] and setup_json(cam.store)["camera_pin_pending"] == NEW  # the pending change is untouched


def test_after_a_removal_the_camera_paths_answer_not_configured(tmp_path):
    bot, cam = cam_with(tmp_path, rt_url=RT)
    assert run(cam.remove_pin()) == "removed"
    sent = len(bot.sent)
    assert run(cam.handle("GET", "rt.flv"))[0] == 404 and run(cam.handle("GET", "index.m3u8"))[0] == 404
    assert run(say.Say(cam).handle({"message": "hello"}))[0] == 404
    assert run(cam.pull_frame()) == b"" and len(bot.sent) == sent


def test_restart_after_a_removal_with_a_stale_option_pin_sends_no_verify(tmp_path):
    bot, cam = cam_with(tmp_path)
    assert run(cam.remove_pin()) == "removed"
    again = camera.Camera(bot, cam.store, OLD, RT)  # the option camera_pin was set again and wins at restart
    with pytest.raises(camera.PinLocked):
        run(again.open_viewer())
    assert bot.piids() == [1102, 1103]


# ---- the button reset (1104) ----------------------------------------------------------------------------------

@pytest.mark.parametrize("marker", ["pending", "yes"])
def test_arm_and_disarm_send_1104_with_a_ticket(tmp_path, marker):
    bot, cam = cam_with(tmp_path, setup={"camera_pin": OLD, NO_PIN: marker})
    assert cam.armed is None
    assert run(cam.arm_reset(True)) is True and bot.armed == 1 and cam.armed is True
    assert run(cam.arm_reset(False)) is True and bot.armed == 0 and cam.armed is False
    assert bot.piids() == [1104, 1104] and [set(bot.body(i)) for i in (0, 1)] == [{"value", "session"}] * 2
    assert bot.guard._tickets == {}


def test_arm_refused_while_the_robot_has_a_pin_but_disarm_is_not(tmp_path):
    bot, cam = cam_with(tmp_path)
    with pytest.raises(camera.Busy):
        run(cam.arm_reset(True))
    assert bot.sent == [] and cam.armed is None
    assert run(cam.arm_reset(False)) is True and bot.body(0)["value"] == 0  # e.g. after a first set
    cam.viewers = 1
    with pytest.raises(camera.Busy):  # never while the camera is in use
        run(cam.arm_reset(False))
    assert bot.piids() == [1104]


def test_disarm_after_a_first_set(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    assert run(cam.arm_reset(True)) is True and run(cam.set_first_pin(NEW)) == "set"
    assert run(cam.arm_reset(False)) is True and bot.armed == 0 and cam.armed is False


@pytest.mark.parametrize("answer", [{"code": 1}, {"out": []}, None, {"code": True}])
def test_arm_reply_that_is_not_code_0_is_not_recorded(tmp_path, answer):
    bot, cam = no_pin_cam(tmp_path, odd={1104: answer})
    assert run(cam.arm_reset(True)) is False and cam.armed is None


def test_reset_mode_shows_what_the_robot_pushed(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    assert cam.reset_mode is None
    cam._wall = lambda: 1000.0
    bot.cache[(10001, 1103)] = (1, 990_000)  # robot.cache: (value, time in ms)
    assert cam.reset_mode == {"value": 1, "age_s": 10}
    bot.cache[(10001, 1103)] = ("2", 990_000)  # the app compares loosely
    assert cam.reset_mode == {"value": 2, "age_s": 10}
    for odd in (True, None, "x", 1.5, [1]):
        bot.cache[(10001, 1103)] = (odd, 990_000)
        assert cam.reset_mode is None


# ---- the first set (1101 without oldcode) ---------------------------------------------------------------------

def test_first_set_sends_1101_with_a_ticket_stores_the_pin_and_verifies_once(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    assert run(cam.set_first_pin(NEW)) == "set"
    assert bot.ops() == [(1101, "new"), (1102, "new")]
    assert bot.body(0) == {"newcode": h(NEW), "session": bot.body(1)["session"]}
    assert bot.at_send[1101][0] == {NO_PIN: "yes"}  # nothing stored before the robot answered
    assert bot.at_send[1102][0] == {"camera_pin": NEW}  # stored, marker gone, then the one verify
    assert setup_json(cam.store) == {"camera_pin": NEW} and cam.pin == NEW and cam.no_pin is None
    assert cam.pin_state is None and bot.guard._tickets == {}
    assert run(cam.unlock("s")) == 2  # video works again


def test_first_set_1101_without_a_ticket_is_denied_by_the_guard(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    value = json.dumps({"newcode": h(NEW), "session": "s"}, separators=(",", ":"))
    with pytest.raises(Denied):
        run(bot.call("action", {"siid": 10001, "aiid": 4, "in": [{"piid": 1101, "value": value}]}))
    assert bot.sent == []


def test_remove_then_first_set_end_to_end(tmp_path):
    bot, cam = cam_with(tmp_path)
    assert run(cam.remove_pin()) == "removed" and run(cam.set_first_pin(NEW)) == "set"  # no 10 min wait in between
    assert bot.ops() == [(1102, "old"), (1103, None), (1101, "new"), (1102, "new")] and bot.pin == NEW


@pytest.mark.parametrize("marker", [None, "pending"])
def test_first_set_only_while_no_pin_is_recorded(tmp_path, marker):
    bot, cam = cam_with(tmp_path, setup={"camera_pin": OLD, **({NO_PIN: marker} if marker else {})})
    with pytest.raises(camera.Busy):
        run(cam.set_first_pin(NEW))
    assert bot.sent == []


@pytest.mark.parametrize("new", ["12345", "123", "12a4", "", None, 1357])
def test_first_set_refuses_a_bad_pin(tmp_path, new):
    bot, cam = no_pin_cam(tmp_path)
    with pytest.raises(ValueError):
        run(cam.set_first_pin(new))
    assert bot.sent == []


def test_first_set_refused_while_in_use_or_latched(tmp_path):
    bot, cam = no_pin_cam(tmp_path)
    cam._changing = True
    with pytest.raises(camera.Busy):
        run(cam.set_first_pin(NEW))
    cam._changing = False
    cam._set_latch(3, 5)
    with pytest.raises(camera.PinLocked):
        run(cam.set_first_pin(NEW))
    assert bot.sent == []


def test_first_set_refused_by_the_robot_stores_nothing_and_may_be_retried(tmp_path):
    bot, cam = no_pin_cam(tmp_path, press=True)  # this robot wants its buttons pressed first
    assert run(cam.set_first_pin(NEW)) == "refused"
    assert bot.piids() == [1101] and setup_json(cam.store) == {NO_PIN: "yes"} and cam.pin == ""
    assert run(cam.arm_reset(True)) is True
    bot.pressed = True
    assert run(cam.set_first_pin(NEW)) == "set" and bot.pin == NEW


FIRST_UNKNOWN = [{"lose": {1101: "before"}}, {"lose": {1101: "after"}}, {"lose": {1101: RobotOffline()}},
                 {"lose": {1101: RobotError(f"bad newcode {h(NEW)}")}}] + \
                [{"odd": {1101: answer}} for answer in (
                    {"code": 0}, {"code": 0, "out": []}, {"code": 1, "out": [{"value": 1}]}, {"out": [{"value": 1}]},
                    None, 1)]


@pytest.mark.parametrize("kw", FIRST_UNKNOWN)
def test_first_set_without_a_clear_answer_is_unknown_and_stores_nothing(tmp_path, kw):
    bot, cam = no_pin_cam(tmp_path, **kw)
    assert run(cam.set_first_pin(NEW)) == "unknown"
    assert bot.piids() == [1101] and setup_json(cam.store) == {NO_PIN: "yes"} and cam.pin == ""
    assert cam.no_pin == "yes" and bot.guard._tickets == {}
    with pytest.raises(camera.PinLocked):
        run(cam.unlock("s"))
    assert bot.piids() == [1101]


@pytest.mark.parametrize("answer", [reply(True), reply(0), reply(2), reply("ok"), reply(None), reply(1.0)])
def test_first_set_counts_only_value_1_as_set(tmp_path, answer):
    bot, cam = no_pin_cam(tmp_path, odd={1101: answer})
    assert run(cam.set_first_pin(NEW)) == "refused"
    assert bot.piids() == [1101] and setup_json(cam.store) == {NO_PIN: "yes"} and cam.pin == ""


def test_a_lost_first_set_is_found_by_the_state_read_and_not_stored(tmp_path):
    bot, cam = no_pin_cam(tmp_path, lose={1101: "after"})
    assert run(cam.set_first_pin(NEW)) == "unknown" and bot.pin == NEW
    assert run(cam.read_access()) == ("set", None, "pin_set")
    assert setup_json(cam.store) == {} and cam.pin == "" and bot.piids() == [1101, 1100]  # no verify, no stored PIN


@pytest.mark.parametrize("kw, state", [
    ({"odd": {1102: reply(json.dumps({"code": 1, "fail": 1}))}}, {"code": 1, "fail": 1}),
    ({"odd": {1102: reply(json.dumps({"code": 3, "fail": 5}))}}, {"code": 3, "fail": 5}),
    ({"odd": {1102: {"code": 0}}}, {"code": None, "fail": None}),
    ({"odd": {1102: reply(json.dumps({"code": 4}))}}, {"code": 4, "fail": None}),
    ({"lose": {1102: "before"}}, {"code": None, "fail": None}),
    ({"lose": {1102: RobotOffline()}}, {"code": None, "fail": None}),
    ({"lose": {1102: RobotError(f"bad {h(NEW)}")}}, {"code": None, "fail": None}),
])
def test_first_set_not_confirmed_spends_one_verify_and_no_more(tmp_path, kw, state):
    bot, cam = no_pin_cam(tmp_path, rt_url=RT, **kw)
    assert run(cam.set_first_pin(NEW)) == "unconfirmed"
    assert bot.ops() == [(1101, "new"), (1102, "new")]
    assert setup_json(cam.store) == {"camera_pin": NEW} and cam.pin == NEW and cam.pin_state == state
    with pytest.raises(camera.PinLocked):  # latched: the next viewer does not spend a second try
        run(cam.open_viewer())
    again = camera.Camera(bot, cam.store, NEW)  # nor does a restart
    with pytest.raises(camera.PinLocked):
        run(again.unlock("s"))
    assert bot.piids() == [1101, 1102]


def test_first_set_whose_write_fails_is_unknown(tmp_path, monkeypatch):
    bot, cam = no_pin_cam(tmp_path)

    def write(name, data):
        raise OSError("disk full")
    monkeypatch.setattr(cam.store, "write_atomic", write)
    assert run(cam.set_first_pin(NEW)) == "unknown"
    assert bot.piids() == [1101] and cam.pin == "" and cam.no_pin == "yes"  # no verify with an unsaved PIN


# ---- nothing secret in logs, errors or files ------------------------------------------------------------------

def test_no_pin_hash_or_params_in_logs_or_errors(tmp_path, caplog):
    caplog.set_level("DEBUG")
    texts = []
    for i, kw in enumerate(UNKNOWN[:6]):
        bot, cam = cam_with(tmp_path / f"r{i}", **kw[0])
        run(cam.remove_pin())
        with pytest.raises(camera.PinLocked) as e:
            run(cam.unlock("s"))
        texts.append(str(e.value))
    for i, kw in enumerate(FIRST_UNKNOWN[:5] + [{"odd": {1102: {"code": 0}}}, {"lose": {1102: RobotError(h(NEW))}}, {}]):
        bot, cam = no_pin_cam(tmp_path / f"s{i}", **kw)
        run(cam.set_first_pin(NEW))
        run(cam.arm_reset(True)) if cam.no_pin else None
        texts.append((cam.store.root / camera.PIN_LATCH).read_text() if cam.pin_state else "")
    bot, cam = no_pin_cam(tmp_path / "e", lose={1100: RobotError(h(OLD)), 1104: RobotError(h(OLD))})
    for call in (cam.read_access(), cam.arm_reset(True)):
        with pytest.raises(RobotError) as e:
            run(call)
        texts.append(str(e.value))
        assert web.robot_error(e.value)[1]["error"] == "robot error: the robot answered an error"
    text = "\n".join(caplog.messages + texts)
    assert "PIN removal" in text and "first PIN" in text  # positive control: the capture sees these flows
    for secret in (OLD, NEW, h(OLD), h(NEW)):
        assert secret not in text
    for session in [p["in"][0]["value"] for p in bot.sent]:
        assert json.loads(session)["session"] not in text


# ---- setup routes (onboard) -----------------------------------------------------------------------------------

STATE, REMOVE, ARM, SET = (f"/api/setup/camera/pin_{name}" for name in ("state", "remove", "arm", "set"))
REMOVE_BODY = {"confirm": "REMOVE", "video_off_and_pictures_deleted": True}
SET_BODY = {"new_pin": NEW, "new_pin_again": NEW, "stored_in_password_manager": True}
BODIES = {STATE: {}, REMOVE: REMOVE_BODY, ARM: {"armed": True}, SET: SET_BODY}


def routes(tmp_path, options=ON, maker=cam_with, **kw):
    bot, cam = maker(tmp_path, **kw)
    return bot, cam, onboard.Onboard(cam.store, options, camera=cam)


async def status_of(ob):
    return (await hit(ob, "GET", "/api/setup/status"))[1]["camera"]


def test_routes_are_ingress_and_do_not_clash(tmp_path):
    bot, cam, ob = routes(tmp_path)
    assert {("POST", p) for p in BODIES} <= set(ob.routes)
    assert all(ob.routes[("POST", p)][1] == "ingress" for p in BODIES)
    web._provider_routes(type("Ctx", (), {"providers": [ob]})())
    assert web.peer_allowed(INGRESS, "ingress") and not web.peer_allowed("192.0.2.7", "ingress")


@pytest.mark.parametrize("options", [Config(), Config(camera_pin_change=True)])
@pytest.mark.parametrize("path", list(BODIES))
def test_every_route_answers_403_with_the_option_off(tmp_path, options, path):
    async def go():
        for maker in (cam_with, no_pin_cam):
            bot, cam, ob = routes(tmp_path / maker.__name__, options, maker)
            status, body, _ = await hit(ob, "POST", path, dict(BODIES[path]))
            assert status == 403 and "camera_pin_remove" in body["error"] and bot.sent == []
            st = await status_of(ob)
            assert st["pin_remove"] is False and st["pin_remove_blocked"] and st["pin_set_blocked"]
    run(go())


def test_routes_without_a_camera(tmp_path):
    async def go():
        ob = onboard.Onboard(Store(tmp_path), ON)
        for path, body in BODIES.items():
            assert (await hit(ob, "POST", path, dict(body)))[0] == 404
        assert (await hit(ob, "GET", "/api/setup/status"))[1]["camera"] == {"wired": False}
        off = onboard.Onboard(Store(tmp_path), Config())
        assert (await hit(off, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 403  # the option comes first
    run(go())


def test_state_route_answers_words_and_settles(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path, feature=1)
        status, body, _ = await hit(ob, "POST", STATE, {})
        assert status == 200 and body == {"ok": True, "value": "set", "feature": "dock", "settled": None,
                                          "no_pin": None}
        assert (await hit(ob, "POST", STATE, {"x": 1}))[0] == 400
        bot.pin, bot.feature = None, None
        status, body, _ = await hit(ob, "POST", STATE, {})
        assert body == {"ok": True, "value": "no_pin", "feature": "none", "settled": None, "no_pin": None}
        assert setup_json(cam.store) == {"camera_pin": OLD}  # nothing was removed here: nothing recorded
        cam.viewers = 1
        assert (await hit(ob, "POST", STATE, {}))[0] == 409
        cam.viewers = 0
        bot.lose[1100] = "before"
        with pytest.raises(TimeoutError):  # web answers 504 "no reply from the robot", not a setup.json error
            await hit(ob, "POST", STATE, {})
        assert bot.piids() == [1100, 1100, 1100]
    run(go())


@pytest.mark.parametrize("answer", ODD_STATE[:6])
def test_state_route_with_an_unknown_reply_answers_502_and_no_value(tmp_path, answer):
    async def go():
        bot, cam, ob = routes(tmp_path, odd={1100: answer})
        status, body, _ = await hit(ob, "POST", STATE, {})
        assert status == 502 and body == {"ok": False, "error": "the robot's answer was not understood; "
                                                                 "nothing changed"}
    run(go())


def test_remove_route_removes_and_the_status_follows(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path, Config(camera_pin_remove=True, camera_pin_change=True))
        st = await status_of(ob)
        assert st["pin_remove"] is True and st["pin_remove_blocked"] is None and st["no_pin"] is None
        assert "no PIN" in st["pin_set_blocked"]
        status, body, _ = await hit(ob, "POST", REMOVE, dict(REMOVE_BODY))
        assert status == 200 and body == {"ok": True, "outcome": "removed"}
        full = (await hit(ob, "GET", "/api/setup/status"))[1]
        st = full["camera"]
        assert st["no_pin"] == "yes" and st["pin_set_blocked"] is None and st["pin_state"] is None
        assert st["pin_remove_blocked"] == st["pin_change_blocked"] == "the robot has no PIN"
        assert full["settings"]["camera_pin_set"] is False
        assert all(s not in json.dumps(full) for s in (OLD, h(OLD)))
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 409  # nothing left to remove
        change = {"new_pin": NEW, "new_pin_again": NEW, "stored_in_password_manager": True}
        assert (await hit(ob, "POST", "/api/setup/camera/pin", change))[0] == 409  # nor to change
        assert bot.piids() == [1102, 1103]
    run(go())


@pytest.mark.parametrize("body", [
    {}, {"confirm": "REMOVE"}, {"video_off_and_pictures_deleted": True},
    {**REMOVE_BODY, "confirm": "remove"}, {**REMOVE_BODY, "confirm": "REMOVE "}, {**REMOVE_BODY, "confirm": True},
    {**REMOVE_BODY, "video_off_and_pictures_deleted": False}, {**REMOVE_BODY, "video_off_and_pictures_deleted": 1},
    {**REMOVE_BODY, "video_off_and_pictures_deleted": "true"}, {**REMOVE_BODY, "pin": OLD},
])
def test_remove_route_refuses_bad_bodies(tmp_path, body):
    async def go():
        bot, cam, ob = routes(tmp_path)
        status, out, _ = await hit(ob, "POST", REMOVE, body)
        assert status == 400 and out["ok"] is False and bot.sent == [] and OLD not in json.dumps(out)
    run(go())


@pytest.mark.parametrize("options, setup, word", [
    (Config(camera_pin_remove=True, camera_pin=OLD), None, "options"),  # the PIN must not live in the option
    (ON, {}, "setup.json"), (ON, {"camera_pin": "8642"}, "setup.json"),  # nor differ from the running one
    (ON, {"camera_pin": OLD, NO_PIN: "pending"}, "unknown"), (ON, {"camera_pin": OLD, NO_PIN: "yes"}, "no PIN"),
])
def test_remove_route_refusals_from_options_and_setup_json(tmp_path, options, setup, word):
    async def go():
        bot, cam, ob = routes(tmp_path, options, setup=setup)
        status, out, _ = await hit(ob, "POST", REMOVE, dict(REMOVE_BODY))
        assert status == 409 and word in out["error"] and bot.sent == []
        assert (await status_of(ob))["pin_remove_blocked"] == out["error"]
    run(go())


def test_remove_route_refusals_from_the_camera(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path)
        cam.viewers = 1
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 409
        cam.viewers = 0
        cam._set_latch(1, 2)
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 409
        cam.clear_pin_latch()
        cam.store.write_atomic("setup.json", json.dumps({"camera_pin": OLD, "camera_pin_pending": NEW}).encode())
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 409
        cam.store.write_atomic("setup.json", b"not json")
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 409
        assert bot.sent == []
    run(go())


def test_remove_route_reports_a_wrong_pin_and_an_unknown_outcome(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path / "wrong", robot_pin=NEW)
        status, out, _ = await hit(ob, "POST", REMOVE, dict(REMOVE_BODY))
        assert status == 409 and (await status_of(ob))["pin_state"] == {"code": 1, "fail": 1}
        bot, cam, ob = routes(tmp_path / "odd", odd={1102: {"code": 0}})
        assert (await hit(ob, "POST", REMOVE, dict(REMOVE_BODY)))[0] == 502 and bot.piids() == [1102]
        bot, cam, ob = routes(tmp_path / "lost", lose={1103: "after"})
        status, out, _ = await hit(ob, "POST", REMOVE, dict(REMOVE_BODY))
        assert status == 502 and out["outcome"] == "unknown" and "unknown" in out["error"]
        st = await status_of(ob)
        assert st["no_pin"] == "pending" and "unknown" in st["pin_remove_blocked"] and st["pin_set_blocked"]
        assert (await hit(ob, "POST", SET, dict(SET_BODY)))[0] == 409  # no first set while unknown
        assert (await hit(ob, "POST", "/api/setup/camera/pin_latch/clear", {}))[0] == 200  # does not lift it
        assert (await status_of(ob))["no_pin"] == "pending"
        status, out, _ = await hit(ob, "POST", STATE, {})
        assert out["settled"] == "removed" and out["no_pin"] == "yes"
        assert (await hit(ob, "POST", SET, dict(SET_BODY)))[0] == 200 and bot.pin == NEW
    run(go())


def test_arm_route(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path)
        assert (await hit(ob, "POST", ARM, {"armed": True}))[0] == 409 and bot.sent == []  # the robot has a PIN
        assert (await hit(ob, "POST", ARM, {"armed": False}))[0] == 200 and bot.armed == 0  # disarm in any state
        bot, cam, ob = routes(tmp_path / "none", maker=no_pin_cam)
        for body in ({}, {"armed": 1}, {"armed": "true"}, {"armed": None}, {"armed": True, "x": 1}, {"value": 1}):
            assert (await hit(ob, "POST", ARM, body))[0] == 400
        assert bot.sent == []
        bot.cache[(10001, 1103)] = (1, 0)
        assert (await hit(ob, "POST", ARM, {"armed": True}))[1] == {"ok": True, "armed": True}
        st = await status_of(ob)
        assert st["armed"] is True and st["reset_mode"]["value"] == 1 and bot.armed == 1
        assert (await hit(ob, "POST", ARM, {"armed": False}))[1] == {"ok": True, "armed": False}
        assert (await status_of(ob))["armed"] is False and bot.armed == 0
        bot.odd[1104] = {"code": 5}
        status, out, _ = await hit(ob, "POST", ARM, {"armed": True})
        assert status == 502 and out["ok"] is False and (await status_of(ob))["armed"] is False
    run(go())


def test_set_route_stores_the_pin_and_shows_no_secret(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path, maker=no_pin_cam)
        status, body, _ = await hit(ob, "POST", SET, dict(SET_BODY))
        assert status == 200 and body == {"ok": True, "outcome": "set", "armed": False}  # armed unknown: disarmed
        full = (await hit(ob, "GET", "/api/setup/status"))[1]
        assert full["camera"]["no_pin"] is None and full["settings"]["camera_pin_set"] is True
        assert all(s not in json.dumps(full) for s in (NEW, h(NEW)))
        assert (await hit(ob, "POST", SET, dict(SET_BODY)))[0] == 409  # the robot has a PIN now
        assert bot.piids() == [1101, 1102, 1104] and bot.armed == 0
    run(go())


def test_first_pin_on_a_never_activated_camera_end_to_end(tmp_path):
    """#2 (r9419h) and #15 (r9540a), live 11/12: read, refused before the button step, armed, Dock x3, set."""
    async def go():
        bot, cam, ob = routes(tmp_path, robot_pin=None, pin="", setup={}, feature=1, press=True)
        assert (await hit(ob, "POST", SET, dict(SET_BODY)))[0] == 409  # nothing recorded yet
        status, body, _ = await hit(ob, "POST", STATE, {})
        assert status == 200 and body["settled"] == "no_pin" and body["no_pin"] == "yes"
        assert (await hit(ob, "POST", SET, dict(SET_BODY)))[1]["outcome"] == "refused"  # no button step yet
        assert (await hit(ob, "POST", ARM, {"armed": True}))[0] == 200 and bot.armed == 1
        bot.pressed = True
        status, body, _ = await hit(ob, "POST", SET, dict(SET_BODY))
        assert status == 200 and body == {"ok": True, "outcome": "set", "armed": False} and bot.armed == 0
        assert setup_json(cam.store) == {"camera_pin": NEW} and bot.pin == NEW
        assert bot.piids() == [1100, 1101, 1104, 1101, 1102, 1104]
    run(go())


def test_set_route_reports_a_disarm_that_failed(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path, maker=no_pin_cam)
        assert (await hit(ob, "POST", ARM, {"armed": True}))[0] == 200
        bot.lose[1104] = "before"
        status, body, _ = await hit(ob, "POST", SET, dict(SET_BODY))
        assert status == 200 and body == {"ok": True, "outcome": "set", "armed": True}  # the page says: switch it off
    run(go())


@pytest.mark.parametrize("body", [
    {**SET_BODY, "new_pin_again": "1358"}, {**SET_BODY, "new_pin": "13579", "new_pin_again": "13579"},
    {**SET_BODY, "stored_in_password_manager": False}, {**SET_BODY, "stored_in_password_manager": 1},
    {"new_pin": NEW, "new_pin_again": NEW}, {**SET_BODY, "old_pin": OLD}, {**SET_BODY, "new_pin": 1357}, {},
])
def test_set_route_refuses_bad_bodies_without_echo(tmp_path, body):
    async def go():
        bot, cam, ob = routes(tmp_path, maker=no_pin_cam)
        status, out, _ = await hit(ob, "POST", SET, body)
        assert status == 400 and out["ok"] is False and bot.sent == []
        assert all(s not in json.dumps(out) for s in (NEW, "1358", "13579"))
    run(go())


def test_set_route_refused_while_the_option_holds_a_pin(tmp_path):
    async def go():
        bot, cam, ob = routes(tmp_path, Config(camera_pin_remove=True, camera_pin=OLD), no_pin_cam)
        status, out, _ = await hit(ob, "POST", SET, dict(SET_BODY))
        assert status == 409 and "options" in out["error"] and bot.sent == []
    run(go())


@pytest.mark.parametrize("kw, outcome, stored", [
    ({"press": True}, "refused", False), ({"lose": {1101: "after"}}, "unknown", False),
    ({"odd": {1102: {"code": 0}}}, "unconfirmed", True),
])
def test_set_route_reports_what_did_not_work(tmp_path, kw, outcome, stored):
    async def go():
        bot, cam, ob = routes(tmp_path, maker=no_pin_cam, **kw)
        status, out, _ = await hit(ob, "POST", SET, dict(SET_BODY))
        assert status == 502 and out["ok"] is False and out["outcome"] == outcome
        assert all(s not in json.dumps(out) for s in (NEW, h(NEW)))
        assert ("camera_pin" in setup_json(cam.store)) is stored
    run(go())


# ---- through the web listener: peers, the option, and the error text as it is answered ------------------------

def test_routes_through_the_web_listener(tmp_path, monkeypatch):
    from conftest import http_request

    from mova_local import httpd

    async def post(port, path, body):
        status, _, data = await http_request(port, "POST", path, json.dumps(body).encode(),
                                             {"Content-Type": "application/json"}, tls=False)
        return status, json.loads(data), data.decode()

    async def go():
        out = {}
        for name, options in (("off", Config()), ("on", ON)):
            bot, cam, ob = routes(tmp_path / name, options, lose={1101: RobotError(h(NEW))})
            server = await web.serve("127.0.0.1", 0, lambda: {}, ctx=type("Ctx", (), {"providers": [ob]})())
            port = server.sockets[0].getsockname()[1]
            try:
                if name == "off":
                    out["lan"] = [await post(port, p, b) for p, b in BODIES.items()]  # not the ingress proxy
                monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})  # the test client stands in for it
                out[name] = [await post(port, p, b) for p, b in BODIES.items()]
                if name == "on":
                    bot.lose[1100] = RobotError(f"bad params {h(OLD)}")
                    out["error"] = await post(port, STATE, {})
                    bot.lose[1100] = "before"
                    monkeypatch.setattr(camera, "CALL_TIMEOUT", 0.05)
                    out["timeout"] = await post(port, STATE, {})
                    out["sent"] = bot.piids()
            finally:
                monkeypatch.setattr(web, "INGRESS_PEERS", {INGRESS})
                await httpd.stop(server)
        return out
    out = run(go())
    assert [s for s, _, _ in out["lan"]] == [403] * 4 and all("ingress" in b["error"] for _, b, _ in out["lan"])
    assert [s for s, _, _ in out["off"]] == [403] * 4 and all("camera_pin_remove" in b["error"] for _, b, _ in out["off"])
    state, remove, arm, first = out["on"]
    assert state[0] == 200 and state[1]["value"] == "set" and remove[:2] == (200, {"ok": True, "outcome": "removed"})
    assert arm[:2] == (200, {"ok": True, "armed": True}) and first[0] == 502 and first[1]["outcome"] == "unknown"
    assert out["error"][:2] == (502, {"ok": False, "error": "robot error: the robot answered an error"})
    assert out["timeout"][:2] == (504, {"ok": False, "error": "no reply from the robot"})
    assert out["sent"] == [1100, 1102, 1103, 1104, 1101, 1100, 1100]
    text = "".join(raw for key in ("lan", "off", "on") for _, _, raw in out[key]) + out["error"][2] + out["timeout"][2]
    assert all(s not in text for s in (OLD, NEW, h(OLD), h(NEW)))
