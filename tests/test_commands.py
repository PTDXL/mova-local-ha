"""ENTITIES slices 3 and 4: vacuum commands, buttons, switch, selects and rate limits (§5, §7).

A fake robot runs the real guard on every call, so each test also proves the guard accepts the exact params.
"""
import asyncio
import json
import logging

import types

import pytest

from mova_local import commands
from mova_local.commands import Commands
from mova_local.guard import INTERNAL, Guard
from mova_local.store import Store


class FakeRobot:
    def __init__(self, tmp_path, values=None):
        self.guard = Guard(Store(tmp_path))
        self.cache = {k: (v, 0) for k, v in (values or {}).items()}
        self.calls, self.reads = [], []
        self.fresh = {}  # values the next read returns (and caches) instead of the cached ones

    async def call(self, method, params, timeout=8.0, origin=INTERNAL):
        assert origin == INTERNAL
        self.calls.append((method, self.guard.check(method, params, origin)))
        return {"code": 0}

    async def get_properties(self, pairs, timeout=8.0, origin=INTERNAL):
        self.reads.append(list(pairs))
        out = []
        for key in pairs:
            if key in self.fresh:
                self.cache[key] = (self.fresh[key], 0)
            out.append({"siid": key[0], "piid": key[1], "code": 0, "value": self.cache.get(key, (0,))[0]})
        return out


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(commands, "REFRESH_DELAY", 0.05)


def action(siid, aiid, value=None):
    return ("action", {"siid": siid, "aiid": aiid, "in": [] if value is None else [{"piid": 10, "value": value}]})


def prop(siid, piid, value):
    return ("set_properties", [{"siid": siid, "piid": piid, "value": value}])


async def settle(cmd, t=0.02):
    await asyncio.sleep(t)


def drive(tmp_path, values, body):
    async def go():
        robot = FakeRobot(tmp_path, values)
        cmd = Commands(robot)
        try:
            await body(robot, cmd)
        finally:
            await cmd.stop()
    run(go())


@pytest.mark.parametrize("word, values, call", [
    ("start", {}, action(2, 1)),
    ("start", {(4, 25): 4}, action(4, 4, "1,1")),  # washing paused: resume the wash
    ("pause", {}, action(2, 2)),
    ("pause", {(4, 25): 1}, action(4, 4, "1,0")),  # washing: pause the wash
    ("stop", {}, action(4, 2)),
    ("stop", {(4, 25): 2}, action(4, 4, "3,0")),  # drying, no task: stop drying
    ("stop", {(4, 25): 2, (4, 7): 1}, action(4, 2)),
    ("return_to_base", {}, action(3, 1)),
    ("locate", {}, action(7, 1)),
])
def test_vacuum_commands(tmp_path, word, values, call):
    async def body(robot, cmd):
        cmd.vacuum(word.encode())
        await settle(cmd)
        assert robot.calls == [call]
    drive(tmp_path, values, body)


def test_unknown_vacuum_word_and_fan_speed(tmp_path):
    async def body(robot, cmd):
        for word in (b"clean_spot", b"START", b"", b"\xff"):
            cmd.vacuum(word)
        cmd.fan_speed(b"max")
        await settle(cmd)
        assert robot.calls == []
        cmd.fan_speed(b"turbo")
        await settle(cmd)
        assert robot.calls == [prop(4, 4, 3)]
    drive(tmp_path, {}, body)


@pytest.mark.parametrize("suffix, values, call", [
    ("start_auto_empty", {(15, 3): 1}, action(15, 1)),
    ("self_clean", {(2, 2): 0, (4, 25): 0}, action(4, 4, "2,1")),
    ("self_clean", {(2, 2): 0, (4, 25): 1}, action(4, 4, "1,0")),
    ("self_clean", {(2, 2): 0, (4, 25): 4}, action(4, 4, "1,1")),
    ("manual_drying", {(3, 2): 1}, action(4, 4, "3,1")),
    ("manual_drying", {(4, 25): 2}, action(4, 4, "3,0")),
])
def test_buttons(tmp_path, suffix, values, call):
    async def body(robot, cmd):
        cmd.press(suffix)
        await settle(cmd)
        assert robot.calls == [call]
    drive(tmp_path, values, body)


@pytest.mark.parametrize("suffix, values", [
    ("start_auto_empty", {(15, 3): 0}), ("self_clean", {(2, 2): 3}), ("manual_drying", {(3, 2): 2})])
def test_unavailable_button_sends_nothing(tmp_path, suffix, values):
    async def body(robot, cmd):
        cmd.press(suffix)
        await settle(cmd, 0.1)
        assert robot.calls == [] and robot.reads == []
    drive(tmp_path, values, body)


def test_switch(tmp_path):
    async def body(robot, cmd):
        cmd.switch(b"off")
        await settle(cmd)
        cmd.switch(b"maybe")
        await asyncio.sleep(1.3)
        cmd.switch(b"on")
        await settle(cmd)
        assert robot.calls == [prop(4, 45, 0), prop(4, 45, 1)]
    drive(tmp_path, {}, body)


def test_refresh_after_a_command(tmp_path):
    async def body(robot, cmd):
        cmd.switch(b"on")
        cmd.vacuum(b"locate")
        await settle(cmd, 0.2)
        assert robot.reads == [[(2, 1), (3, 2), (4, 1), (4, 7), (4, 25), (4, 45)]]  # one read for both
    drive(tmp_path, {}, body)


# rate limits (§7.6)

def test_locate_flood_is_one_call_and_stop_still_goes_out(tmp_path):
    async def body(robot, cmd):
        for _ in range(15):
            cmd.vacuum(b"locate")
        cmd.vacuum(b"stop")
        for _ in range(15):
            cmd.vacuum(b"locate")
        await settle(cmd, 0.1)
        assert robot.calls == [action(7, 1), action(4, 2)]
    drive(tmp_path, {}, body)


def test_newer_value_replaces_a_waiting_one(tmp_path):
    async def body(robot, cmd):
        for word in (b"silent", b"strong", b"turbo"):
            cmd.fan_speed(word)
        await settle(cmd)
        assert robot.calls == [prop(4, 4, 0)]
        await asyncio.sleep(1.3)
        assert robot.calls == [prop(4, 4, 0), prop(4, 4, 3)]
    drive(tmp_path, {}, body)


def test_global_cap_spares_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "GLOBAL_MAX", 2)

    async def body(robot, cmd):
        cmd.vacuum(b"locate")
        cmd.vacuum(b"start")
        cmd.fan_speed(b"turbo")  # third in the window: refused
        cmd.switch(b"on")
        cmd.vacuum(b"stop")
        cmd.vacuum(b"pause")
        await settle(cmd, 0.1)
        assert robot.calls == [action(7, 1), action(2, 1), action(4, 2), action(2, 2)]
    drive(tmp_path, {}, body)


def test_robot_errors_are_logged_not_raised(tmp_path, caplog):
    async def body(robot, cmd):
        async def fail(*a, **kw):
            raise TimeoutError()
        robot.call = fail
        cmd.vacuum(b"stop")
        await settle(cmd)
        assert "TimeoutError" in caplog.text
    drive(tmp_path, {}, body)



# selects (§5.4)

SMART_OFF = '[{"k":"SmartHost","v":0},{"k":"CleanRoute","v":1}]'
PLAIN = {(4, 50): SMART_OFF, (4, 23): 0x030200, (4, 26): 0, (4, 7): 0, (28, 46): 0}  # sweeping and mopping; bytes 1 and 2 carry
# other settings; custom mode and task known (the gates fail closed)


@pytest.mark.parametrize("suffix, option, call", [
    ("cleangenius", "deep_cleaning", prop(4, 50, '{"k":"SmartHost","v":2}')),
    ("cleangenius", "off", prop(4, 50, '{"k":"SmartHost","v":0}')),
    ("cleaning_mode", "sweeping", prop(4, 23, 0x030202)),  # 0 and 2 swapped, bytes 1 and 2 kept
    ("cleaning_mode", "sweeping_and_mopping", prop(4, 23, 0x030200)),
    ("cleaning_mode", "mopping", prop(4, 23, 0x030201)),
    ("cleaning_mode", "mopping_after_sweeping", prop(4, 23, 0x030203)),
    ("suction_level", "turbo", prop(4, 4, 3)),
    ("mop_pad_humidity", "slightly_dry", prop(28, 1, 5)),
    ("mop_pad_humidity", "moist", prop(28, 1, 16)),
    ("mop_pad_humidity", "wet", prop(28, 1, 27)),
    ("cleaning_route", "quick", prop(4, 50, '{"k":"CleanRoute","v":4}')),
    ("cleaning_route", "standard", prop(4, 50, '{"k":"CleanRoute","v":1}')),
    ("mop_temperature", "warm", prop(28, 46, 1)),
])
def test_select_writes(tmp_path, suffix, option, call):
    async def body(robot, cmd):
        cmd.select(suffix, option.encode())
        await settle(cmd, 0.15)
        assert robot.calls == [call]
        assert robot.reads[0][-1] == (call[1][0]["siid"], call[1][0]["piid"])  # the written property is read back
    drive(tmp_path, PLAIN, body)


@pytest.mark.parametrize("model, option, call", [
    ("mova.vacuum.r2582a", "intensive", [prop(4, 50, '{"k":"CleanRoute","v":2}')]),
    ("mova.vacuum.r2582a", "deep", [prop(4, 50, '{"k":"CleanRoute","v":3}')]),
    ("dreame.vacuum.r2416", "deep", []),  # #29: four routes only where a user confirmed them
])
def test_four_routes_on_the_v50(tmp_path, model, option, call):
    async def body(robot, cmd):
        robot.cfg = types.SimpleNamespace(device_model=model)
        cmd.select("cleaning_route", option.encode())
        await settle(cmd, 0.15)
        assert robot.calls == call
    drive(tmp_path, PLAIN, body)


def test_cleaning_mode_keeps_the_other_bytes_from_the_newest_value(tmp_path):
    async def body(robot, cmd):
        robot.cache[(4, 23)] = (0x7F1E01, 0)
        cmd.select("cleaning_mode", b"sweeping")
        await settle(cmd)
        assert robot.calls == [prop(4, 23, 0x7F1E02)]
    drive(tmp_path, {(4, 50): SMART_OFF}, body)


@pytest.mark.parametrize("suffix, values, payload", [
    ("cleaning_mode", {(4, 50): SMART_OFF}, b"sweeping"),  # 4.23 unknown: refused
    ("suction_level", {**PLAIN, (4, 50): '[{"k":"SmartHost","v":1}]'}, b"turbo"),  # CleanGenius on
    ("mop_pad_humidity", {**PLAIN, (4, 7): 1}, b"wet"),  # task open
    ("suction_level", PLAIN, b"max"),  # not an option
    ("suction_level", PLAIN, b"\xff\xfe"),
    ("voice_pack", PLAIN, b"x"),  # not one of these selects
])
def test_select_refused(tmp_path, suffix, values, payload):
    async def body(robot, cmd):
        cmd.select(suffix, payload)
        await settle(cmd, 0.1)
        assert robot.calls == [] and robot.reads == []
    drive(tmp_path, values, body)


# send_command (§2.3): slice 5

MAP_REQUEST = action(6, 1)[0], {"siid": 6, "aiid": 1, "in": [
    {"piid": 2, "value": '{"req_type":1,"frame_type":"I","force_type":1}'}]}


def drive_rooms(tmp_path, values, body, rooms=frozenset({3, 5, 7})):
    async def go():
        robot = FakeRobot(tmp_path, values)
        cmd = Commands(robot, rooms=lambda: rooms)
        try:
            await body(robot, cmd)
        finally:
            await cmd.stop()
    run(go())


@pytest.mark.parametrize("payload", [b"request_map", b'{"command":"request_map"}'])
def test_request_map_both_forms(tmp_path, payload):
    async def body(robot, cmd):
        cmd.send_command(payload)
        cmd.send_command(payload)  # within 3 s: dropped
        await settle(cmd)
        assert robot.calls == [MAP_REQUEST]
    drive_rooms(tmp_path, {}, body)


def clean(*selects):
    return ("action", {"siid": 4, "aiid": 1, "in": [
        {"piid": 1, "value": 18}, {"piid": 10, "value": json.dumps({"selects": [list(s) for s in selects]},
                                                                  separators=(",", ":"))}]})


def test_clean_segment_two_rooms_repeats_two(tmp_path):
    async def body(robot, cmd):
        cmd.send_command(json.dumps({"command": "clean_segment", "segments": [3, 5], "repeats": 2}).encode())
        await settle(cmd)
        assert robot.calls == [clean([3, 2, 2, 3, 1], [5, 2, 2, 3, 1])]  # suction 4.4, water from 28.1 (wet = 3)
    drive_rooms(tmp_path, {(4, 4): 2, (28, 1): 27}, body)


def test_clean_segment_defaults_and_single_id(tmp_path):
    async def body(robot, cmd):
        cmd.send_command(b'{"command":"clean_segment","segments":7}')
        await settle(cmd)
        assert robot.calls == [clean([7, 1, 1, 2, 1])]
    drive_rooms(tmp_path, {}, body)


@pytest.mark.parametrize("params", [
    {"segments": [3, 99]},  # not a room of the map
    {"segments": list(range(1, 34))},  # 33 rooms
    {"segments": [3], "repeats": 0},
    {"segments": [3], "repeats": 4},
    {"segments": [True]},  # a boolean is not an id
    {"segments": True},
    {"segments": [3], "repeats": True},
    {"segments": [3], "extra": 1},
    {"segments": [3, 3]},  # not distinct
    {"segments": []},
    {"segments": "3"},
    {},
])
def test_clean_segment_refused(tmp_path, params):
    async def body(robot, cmd):
        cmd.send_command(json.dumps({"command": "clean_segment", **params}).encode())
        await settle(cmd, 0.1)
        assert robot.calls == []
    drive_rooms(tmp_path, {}, body, rooms=frozenset(range(1, 40)) - {99})


def test_clean_segment_without_a_map_is_refused(tmp_path):
    async def body(robot, cmd):
        cmd.send_command(b'{"command":"clean_segment","segments":[3]}')
        await settle(cmd)
        assert robot.calls == []
    drive_rooms(tmp_path, {}, body, rooms=None)


def test_clean_segment_one_per_five_seconds(tmp_path):
    async def body(robot, cmd):
        for _ in range(3):
            cmd.send_command(b'{"command":"clean_segment","segments":[3]}')
        await settle(cmd)
        assert len(robot.calls) == 1
    drive_rooms(tmp_path, {}, body)


SEGMENTS = {"8_3": 3, "8_5": 5, "8_7": 7}  # HA segment id -> room id of saved map 8


def drive_segments(tmp_path, values, body, segments=SEGMENTS):
    async def go():
        robot = FakeRobot(tmp_path, values)
        rooms = None if segments is None else frozenset(segments.values())
        cmd = Commands(robot, rooms=lambda: rooms, segments=lambda: segments)
        try:
            await body(robot, cmd)
        finally:
            await cmd.stop()
    run(go())


def test_clean_segments_rooms_in_the_given_order(tmp_path):
    async def body(robot, cmd):
        cmd.clean_segments(b'["8_7", "8_3"]')  # HA publishes json_dumps of the segment ids
        await settle(cmd)
        assert robot.calls == [clean([7, 1, 2, 3, 1], [3, 1, 2, 3, 1])]  # as clean_segment: repeats 1, 4.4, 28.1
    drive_segments(tmp_path, {(4, 4): 2, (28, 1): 27}, body)


def test_clean_segments_leaves_out_ids_not_on_the_current_map(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def body(robot, cmd):
        cmd.clean_segments(b'["9_3", "8_5", "8_99"]')  # another saved map, then a room the map no longer has
        await settle(cmd)
        assert robot.calls == [clean([5, 1, 1, 2, 1])]
    drive_segments(tmp_path, {}, body)
    assert "2 of 3 segments not on the current map" in caplog.text


@pytest.mark.parametrize("payload, segments", [
    (b'["9_3"]', SEGMENTS),  # none on the current map
    (b'[]', SEGMENTS),
    (b'["8_3", 3]', SEGMENTS),  # not all strings
    (b'["8_3", null]', SEGMENTS),
    (b'{"segments": ["8_3"]}', SEGMENTS),
    (b'{"8_3": "Kitchen"}', SEGMENTS),  # an object keyed by a known id is still not a list
    (b'"8_3"', SEGMENTS),
    (b'["8_3"', SEGMENTS),  # not JSON
    (b'\xff', SEGMENTS),
    (b'[' * 2000 + b']' * 2000, SEGMENTS),  # nested lists: not strings
    (json.dumps(["8_3"] + [f"9_{i}" for i in range(commands.PAYLOAD_MAX // 8)]).encode(), SEGMENTS),  # too long
    (b'["8_3", "8_3"]', SEGMENTS),  # not distinct: clean_segment refuses it
    (b'["8_3"]', None),  # no map yet
])
def test_clean_segments_refused(tmp_path, payload, segments):
    async def body(robot, cmd):
        cmd.clean_segments(payload)
        await settle(cmd, 0.1)
        assert robot.calls == []
    drive_segments(tmp_path, {}, body, segments)


def test_clean_segments_shares_the_clean_segment_limit(tmp_path):
    async def body(robot, cmd):
        cmd.send_command(b'{"command":"clean_segment","segments":[3]}')
        cmd.clean_segments(b'["8_5"]')
        await settle(cmd)
        assert robot.calls == [clean([3, 1, 1, 2, 1])]
    drive_segments(tmp_path, {}, body)


@pytest.mark.parametrize("payload", [
    b"remote_control_move_step", b'{"command":"x"}', b'{"command":"miIO.restore"}', b"vendor_lic", b"[1]",
    b'{"command":"request_map","x":1}', b'{"command":"clean_segment","command":"request_map"}', b"\xff",
    b'{"segments":[3]}', b"9" * 5000])
def test_unknown_or_malformed_commands_publish_nothing(tmp_path, payload):
    async def body(robot, cmd):
        cmd.send_command(payload)
        await settle(cmd)
        assert robot.calls == []
    drive_rooms(tmp_path, {}, body)


def step(velocity, rotation, audio, rnd):
    return prop(4, 15, f'{{"spdv":{velocity},"spdw":{rotation},"audio":"{audio}","random":{rnd}}}')


def test_remote_step_exact_string_and_audio_once(tmp_path, monkeypatch):
    rnd = iter(range(100, 200))
    monkeypatch.setattr(commands, "randrange", lambda n: next(rnd))
    monkeypatch.setattr(commands, "WATCHDOG", 5.0)

    async def body(robot, cmd):
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":-45,"velocity":200}')
        await asyncio.sleep(0.25)
        cmd.send_command(b'{"command":"remote_control_move_step","velocity":200,"rotation":0}')
        await settle(cmd)
        assert robot.calls == [step(200, -45, "true", 100), step(200, 0, "false", 101)]
    drive_rooms(tmp_path, {}, body)


@pytest.mark.parametrize("params", [{"rotation": 181, "velocity": 0}, {"rotation": 0, "velocity": -301},
                                    {"rotation": 0}, {"rotation": True, "velocity": 0},
                                    {"rotation": 0, "velocity": 0, "audio": "true"}, {"rotation": 1.5, "velocity": 0}])
def test_remote_step_bounds(tmp_path, params):
    async def body(robot, cmd):
        cmd.send_command(json.dumps({"command": "remote_control_move_step", **params}).encode())
        await settle(cmd)
        assert robot.calls == []
    drive_rooms(tmp_path, {}, body)


def test_remote_zero_step_never_dropped_and_drops_a_waiting_step(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "randrange", lambda n: 7)
    monkeypatch.setattr(commands, "WATCHDOG", 5.0)

    async def body(robot, cmd):
        for v in (100, 150, 200):  # within 200 ms: the first goes out, the newest one waits for its slot
            cmd.send_command(json.dumps({"command": "remote_control_move_step", "rotation": 0, "velocity": v}).encode())
        await settle(cmd)  # the first move is out (a 0/0 before any move went out is refused as a lone stop)
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":0}')  # at once
        await settle(cmd)
        assert robot.calls == [step(100, 0, "true", 7), step(0, 0, "false", 7)]
        await asyncio.sleep(0.4)
        assert robot.calls == [step(100, 0, "true", 7), step(0, 0, "false", 7)]  # the stop dropped the waiting step
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":300}')
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":250}')
        await asyncio.sleep(0.45)
        assert robot.calls[2:] == [step(300, 0, "false", 7), step(250, 0, "false", 7)]  # one per 200 ms, newest wins
    drive_rooms(tmp_path, {}, body)


def test_remote_watchdog_sends_one_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "randrange", lambda n: 7)
    monkeypatch.setattr(commands, "WATCHDOG", 0.6)

    async def body(robot, cmd):
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":200}')
        await asyncio.sleep(0.35)
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":200}')  # re-arms it
        await asyncio.sleep(0.35)  # past the first deadline, before the second
        assert [c[1][0]["value"] for c in robot.calls].count(step(0, 0, "false", 7)[1][0]["value"]) == 0
        await asyncio.sleep(0.6)
        assert robot.calls[-1] == step(0, 0, "false", 7)
        n = len(robot.calls)
        await asyncio.sleep(0.8)
        assert len(robot.calls) == n  # one stop only
    drive_rooms(tmp_path, {}, body)


def test_remote_watchdog_cancelled_by_a_zero_step(tmp_path, monkeypatch):
    monkeypatch.setattr(commands, "randrange", lambda n: 7)
    monkeypatch.setattr(commands, "WATCHDOG", 0.2)

    async def body(robot, cmd):
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":200}')
        await settle(cmd)
        cmd.send_command(b'{"command":"remote_control_move_step","rotation":0,"velocity":0}')
        await asyncio.sleep(0.4)
        assert robot.calls == [step(200, 0, "true", 7), step(0, 0, "false", 7)]
    drive_rooms(tmp_path, {}, body)
