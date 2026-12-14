"""ENTITIES slice 1: name tables, derived predicates (§4.2), sensors (§5.2) and the problem sensor (§5.3).

Pure functions of a property cache: every fixture is built here by code (RULES §5).
"""
import enum
import json
import time
from datetime import datetime, timezone

import pytest

from mova_local import entities as e
from mova_local.tables import ErrorCode, State


def cache(values):
    """{(siid, piid): value} -> robot.cache shape; enum members become the plain ints the robot sends."""
    return {k: (int(v) if isinstance(v, enum.IntEnum) else v, 0) for k, v in values.items()}


DOCKED = {(2, 1): State.CHARGING_COMPLETED, (2, 2): 0, (3, 1): 100, (3, 2): 3, (4, 1): 6, (4, 7): 0, (4, 25): 0}


def sensor(values, suffix, **kw):
    return e.sensors(cache(values), **kw)[suffix]


# value -> key tables (§5.2)

@pytest.mark.parametrize("suffix, key, table", [
    ("task_status", (4, 7), {0: "completed", 1: "cleaning", 2: "zone_cleaning", 3: "room_cleaning", 4: "spot_cleaning",
                             5: "fast_mapping", 6: "cleaning_paused", 8: "room_cleaning_paused", 11: "docking_paused"}),
    ("charging_status", (3, 2), {2: "not_charging", 3: "charging_completed", 5: "return_to_charge"}),
    ("clean_water_tank_status", (27, 1), {0: "installed", 1: "not_installed", 2: "low_water", 3: "installed"}),
    ("dirty_water_tank_status", (27, 2), {0: "installed", 1: "not_installed_or_full"}),
    ("dust_bag_status", (27, 3), {0: "installed", 1: "not_installed", 2: "check"}),
    ("detergent_status", (27, 4), {0: "installed", 1: "disabled", 2: "low_detergent"}),
    ("station_drainage_status", (27, 5), {0: "idle", 1: "draining"}),
    ("hot_water_status", (27, 15), {0: "disabled", 1: "enabled"}),
    ("self_wash_base_status", (4, 25), {0: "idle", 1: "washing", 2: "drying", 3: "returning", 4: "paused",
                                        5: "clean_add_water", 6: "returning_to_drain", 7: "returning_for_dry_mop"}),
    ("auto_empty_status", (15, 5), {0: "idle", 1: "active", 2: "not_performed", 3: "returning"}),
    ("low_water_warning", (4, 41), {0: "no_warning", 1: "no_warning", 2: "no_water_left", 3: "no_water_left_after_clean",
                                    4: "no_water_for_clean", 5: "low_water", 6: "tank_not_installed"}),
])
def test_enum_tables(suffix, key, table):
    for raw, name in table.items():
        state, attrs, available = sensor({key: raw}, suffix)
        assert (state, attrs, available) == (name, {"value": raw}, True), (suffix, raw)
    assert sensor({key: 9999}, suffix)[0] == "unknown"  # a table miss on a known int (E7)


def test_charging_status_at_full_battery():
    assert sensor({(3, 2): 1, (3, 1): 99}, "charging_status")[0] == "charging"
    assert sensor({(3, 2): 1, (3, 1): 100}, "charging_status")[:2] == ("charging_completed", {"value": 1})
    assert sensor({(3, 2): 1, (3, 1): 90, (28, 47): 90}, "charging_status")[0] == "charging_completed"


@pytest.mark.parametrize("raw, name", [(1, "installed"), (3, "installed"), (2, "mop_installed"), (10, "mop_installed"),
                                       (0, "not_installed"), (7, "unknown")])
def test_mop_pad(raw, name):
    assert sensor({(4, 6): raw, (4, 52): 0}, "mop_pad")[:2] == (name, None)


def test_mop_pad_in_station():
    assert sensor({(4, 6): 0, (4, 52): 1}, "mop_pad")[0] == "in_station"
    assert sensor({(4, 6): 0, (4, 52): 4}, "mop_pad")[0] == "in_station"


@pytest.mark.parametrize("suffix, key", [
    ("battery_level", (3, 1)), ("cleaning_time", (4, 2)), ("cleaned_area", (4, 3)), ("main_brush_left", (9, 2)),
    ("main_brush_time_left", (9, 1)), ("side_brush_left", (10, 2)), ("side_brush_time_left", (10, 1)),
    ("filter_left", (11, 1)), ("filter_time_left", (11, 2)), ("sensor_dirty_left", (16, 1)),
    ("sensor_dirty_time_left", (16, 2)), ("wheel_dirty_left", (30, 2)), ("wheel_dirty_time_left", (30, 1)),
    ("cleaning_count", (12, 3)), ("total_cleaned_area", (12, 4)), ("total_cleaning_time", (12, 2)),
])
def test_int_sensors(suffix, key):
    assert sensor({key: 42}, suffix)[0] == "42"
    assert sensor({key: "42"}, suffix)[0] is None  # not an int: no state (E7)
    assert sensor({key: True}, suffix)[0] is None  # a bool is not an int
    assert sensor({}, suffix)[0] is None


def test_battery_carries_value():
    assert sensor({(3, 1): 80}, "battery_level")[:2] == ("80", {"value": 80})


def test_first_cleaning_date():
    assert sensor({(12, 1): 1700000000}, "first_cleaning_date")[:2] == ("2023-11-14T22:13:20+00:00", {"value": 1700000000})


def test_progress_and_drying_availability():
    running = {(4, 7): 1, (4, 63): 40}
    assert sensor(running, "cleaning_progress") == ("40", None, True)
    assert sensor({(4, 7): 0, (4, 63): 40}, "cleaning_progress")[2] is False
    assert sensor({(4, 25): 0, (4, 64): 10}, "drying_progress")[2] is False
    assert sensor({(4, 25): 2, (4, 64): 10}, "drying_progress") == ("10", None, True)


@pytest.mark.parametrize("progress, left", [(0, 180), (50, 90), (100, 0)])
def test_drying_left(progress, left):
    assert sensor({(4, 25): 2, (4, 64): progress, (4, 40): 3}, "drying_left") == (str(left), None, True)


def test_drying_left_unavailable_when_not_drying():
    assert sensor({(4, 25): 0, (4, 64): 0, (4, 40): 3}, "drying_left")[2] is False


# derived state (§5.2, four rules)

def test_state_rule_1_error():
    assert sensor({**DOCKED, (2, 2): ErrorCode.BUMPER}, "state")[:2] == ("error", {"value": State.CHARGING_COMPLETED})


def test_state_rule_2_zero_is_charging_completed():
    assert sensor({**DOCKED, (2, 1): 0}, "state")[:2] == ("charging_completed", {"value": 0})


@pytest.mark.parametrize("extra, name", [
    ({(4, 7): 1}, "paused"),  # a task is open
    ({(4, 17): 1}, "paused"),
    ({(4, 25): 1}, "washing"),
    ({(4, 25): 4}, "washing_paused"),
    ({(4, 25): 2}, "drying"),
    ({(3, 2): 1, (3, 1): 50}, "charging"),
    ({(3, 2): 1, (3, 1): 100}, "charging_completed"),
    ({(3, 2): 3}, "charging_completed"),
    ({(3, 2): 2}, "idle"),  # off the dock
])
def test_state_rule_3_idle(extra, name):
    assert sensor({**DOCKED, (2, 1): State.IDLE, **extra}, "state")[0] == name


def test_state_rule_4_enum_name():
    assert sensor({**DOCKED, (2, 1): State.SWEEPING}, "state")[0] == "sweeping"
    assert sensor({**DOCKED, (2, 1): State.WAITING_FOR_TASK}, "state")[0] == "waiting_for_task"
    assert sensor({**DOCKED, (2, 1): 777}, "state")[:2] == ("unknown", {"value": 777})
    assert sensor({**DOCKED, (2, 1): "x"}, "state")[0] is None


# error (§5.2) and predicates (§4.2)

@pytest.mark.parametrize("raw, name, code", [
    (0, "no_error", 0),
    (ErrorCode.BUMPER, "bumper", ErrorCode.BUMPER),
    (ErrorCode.UNKNOWN_ERROR, "no_error", 0),
    (ErrorCode.UNKNOWN_WARNING, "no_error", 0),
    (ErrorCode.REMOVE_MOP, "no_error", 0),
    (4242, "no_error", 0),  # not in the table
])
def test_error(raw, name, code):
    state, attrs, _ = sensor({(2, 2): raw, (3, 2): 2}, "error")
    assert state == name
    assert attrs == {"value": code, "faults": [], "description": name.replace("_", " ").capitalize()}


def test_battery_low_while_charging_is_no_error():
    assert sensor({(2, 2): ErrorCode.BATTERY_LOW, (3, 2): 1}, "error")[0] == "no_error"
    assert sensor({(2, 2): ErrorCode.BATTERY_LOW, (3, 2): 2}, "error")[0] == "battery_low"


def test_faults_are_parsed_defensively():
    assert sensor({(2, 2): 0, (4, 18): "1,2"}, "error")[1]["faults"] == [1, 2]
    for odd in ("", "0", 0, 1796000000, "x,1", None, [1]):
        assert sensor({(2, 2): 0, (4, 18): odd}, "error")[1]["faults"] == []


def test_missing_error_publishes_nothing():
    assert sensor({}, "error")[0] is None


def test_predicates():
    c = cache({(3, 2): 1})
    assert e.on_dock(c) and not e.task_open(c)
    assert not e.on_dock(cache({(3, 2): 1, (4, 1): 3}))  # back home
    assert e.on_dock(cache({(4, 25): 2}))
    assert e.task_open(cache({(4, 1): 18})) and not e.task_open(cache({(4, 1): 6}))
    assert not e.task_open(cache({(4, 7): 11}))
    assert not e.task_open(cache({}))  # unknown inputs: false
    assert e.warning(cache({(2, 2): ErrorCode.DUST_BAG_FULL}))
    assert not e.has_error(cache({(2, 2): ErrorCode.DUST_BAG_FULL}))
    assert e.has_error(cache({(2, 2): ErrorCode.BUMPER}))
    on = json.dumps([{"k": "SmartHost", "v": 2}, {"k": "CleanRoute", "v": 4}])
    assert e.genius(cache({(4, 50): on}))
    assert not e.genius(cache({(4, 50): "not json"})) and not e.genius(cache({(4, 50): '[{"k":"SmartHost","v":0}]'}))
    assert e.custom(cache({(4, 26): 1})) and not e.custom(cache({(4, 26): 1, (4, 50): on}))
    assert [e.mode(cache({(4, 23): v | 0x10200})) for v in range(4)] == \
        ["sweeping_and_mopping", "mopping", "sweeping", "mopping_after_sweeping"]
    assert e.mode(cache({})) is None


# problem (§5.3)

@pytest.mark.parametrize("values, state, attrs", [
    ({(2, 2): 0}, "off", {"type": None, "code": None}),
    ({(2, 2): ErrorCode.BUMPER}, "on", {"type": "error", "code": "bumper"}),
    ({(2, 2): ErrorCode.DUST_BAG_FULL}, "on", {"type": "warning", "code": "dust_bag_full"}),
    ({(2, 2): 0, (4, 41): 1}, "off", {"type": None, "code": None}),
    ({(2, 2): 0, (4, 41): 2}, "on", {"type": "low_water", "code": "no_water_left"}),
    ({(2, 2): 0, (27, 1): 2}, "on", {"type": "dock", "code": "clean_water_tank_low_water"}),
    ({(2, 2): 0, (27, 1): 1}, "on", {"type": "dock", "code": "clean_water_tank_not_installed"}),
    ({(2, 2): 0, (27, 2): 1}, "on", {"type": "dock", "code": "dirty_water_tank_not_installed_or_full"}),
    ({(2, 2): 0, (27, 4): 2}, "on", {"type": "dock", "code": "detergent_low_detergent"}),
    ({(2, 2): 0, (27, 3): 2}, "on", {"type": "dock", "code": "dust_bag_check"}),
    ({(2, 2): ErrorCode.BUMPER, (27, 3): 2}, "on", {"type": "error", "code": "bumper"}),  # first match wins
])
def test_problem(values, state, attrs):
    assert e.problem(cache(values)) == (state, attrs)


def test_problem_unknown_error_publishes_nothing():
    assert e.problem(cache({}))[0] is None


# cleaning history (§5.2)

def event(start, status=2, minutes=30, area=20, completed=1, detail=None, **props):
    props = {"cmc": 2, "multime": 1, "pet": 0, **props}
    if detail is not None:
        props["area_clean_detail"] = json.dumps(detail)
    args = [{"piid": 1, "value": status}, {"piid": 2, "value": minutes}, {"piid": 3, "value": area},
            {"piid": 8, "value": start}, {"piid": 13, "value": completed}, {"piid": 10, "value": json.dumps(props)}]
    return {"t": start + 60, "siid": 4, "eiid": 1, "arguments": args}


def key(ts):
    fmt = "%m-%d %H:%M" if time.localtime(ts).tm_year == time.localtime().tm_year else "%Y-%m-%d %H:%M"
    return time.strftime(fmt, time.localtime(ts))


def test_cleaning_history_from_three_events():
    now = int(time.time())
    starts = [now - 3 * 86400, now - 2 * 86400, now - 86400]
    events = [event(starts[2], completed=0, detail=[[3, 5], [4, 3, 1, 2], [9, 999]], cmc=1),
              event(starts[1]), event(starts[0], area=11)]  # newest first, as store.read_events returns them
    state, attrs, available = sensor({}, "cleaning_history", history=events)
    assert available and state == datetime.fromtimestamp(starts[2], timezone.utc).isoformat()
    assert list(attrs) == [key(s) for s in reversed(starts)]
    newest = attrs[key(starts[2])]
    assert newest == {"timestamp": float(starts[2]), "cleaning_time": "30 min", "cleaned_area": "20 m²",
                      "status": "Cleaning", "completed": False, "cleanup_method": "Customized cleaning",
                      "blocked_rooms": {"3": "Blocked by obstacle", "4": "Blocked by door"},
                      "multiple_cleaning_time": 1, "pet": False}
    assert attrs[key(starts[0])]["cleaned_area"] == "11 m²" and attrs[key(starts[0])]["completed"] is True


def test_cleaning_history_caps_and_skips_bad_records():
    now = int(time.time())
    events = [event(now - i * 3600) for i in range(25)] + [{"siid": 4, "eiid": 1, "arguments": "junk"}]
    assert len(sensor({}, "cleaning_history", history=events)[1]) == 20
    assert sensor({}, "cleaning_history", history=[{"siid": 4, "eiid": 1, "arguments": "junk"}])[2] is False
    assert sensor({}, "cleaning_history")[2] is False


def test_nothing_raises_on_odd_values():
    odd = [None, "x", 1.5, True, [], {}, -1, 10 ** 12]
    keys = [(2, 1), (2, 2), (3, 1), (3, 2), (4, 1), (4, 6), (4, 7), (4, 17), (4, 18), (4, 23), (4, 25), (4, 26), (4, 40),
            (4, 41), (4, 50), (4, 52), (4, 63), (4, 64), (12, 1), (15, 5), (27, 1), (28, 1), (28, 47)]
    for v in odd:
        c = {k: v for k in keys}
        e.sensors(cache(c), history=[{"arguments": v}, event(1, detail=v)])
        e.problem(cache(c))


# vacuum (§5.1), buttons (§5.5), switch (§5.6): slice 3

SPEC_VACUUM = {
    "cleaning": "sweeping mopping sweeping_and_mopping washing clean_summon clean_add_water remote_control second_cleaning "
                "human_following spot_cleaning shortcut station_cleaning draining auto_water_draining monitoring "
                "heading_to_extra_cleaning extra_cleaning finding_pet initial_deep_cleaning",
    "docked": "charging charging_completed drying building water_check auto_emptying smart_charging emptying "
              "dust_bag_drying sanitizing sanitizing_with_dry",
    "returning": "returning returning_to_wash returning_install_mop returning_remove_mop returning_auto_empty "
                 "returning_to_drain",
    "paused": "paused washing_paused monitoring_paused dust_bag_drying_paused finding_pet_paused "
              "initial_deep_cleaning_paused",
    "error": "error",
}


def test_vacuum_state_for_every_state_member():
    expected = {name: ha for ha, names in SPEC_VACUUM.items() for name in names.split()}
    for member in State:
        if member.value < 0:
            continue
        values = {(2, 1): int(member), (2, 2): 0, (3, 2): 2, (4, 7): 0}  # off the dock, no task
        if member == State.IDLE:
            continue  # rule 3 rewrites idle; checked below
        got = e.vacuum(cache(values))[0]["state"]
        assert got == expected.get(member.name.lower(), "idle"), member


def test_vacuum_state_follows_the_derived_state():
    assert e.vacuum(cache({**DOCKED, (2, 1): State.IDLE}))[0]["state"] == "docked"  # idle on the dock: charged
    assert e.vacuum(cache({(2, 1): State.IDLE, (3, 2): 2}))[0]["state"] == "idle"
    assert e.vacuum(cache({(2, 1): State.WAITING_FOR_TASK, (3, 2): 1}))[0]["state"] == "docked"
    assert e.vacuum(cache({(2, 1): State.WAITING_FOR_TASK, (3, 2): 2}))[0]["state"] == "idle"
    assert e.vacuum(cache({(2, 1): State.SWEEPING, (2, 2): ErrorCode.BUMPER}))[0]["state"] == "error"
    assert e.vacuum(cache({(2, 1): 777}))[0]["state"] == "idle"
    assert e.vacuum(cache({}))[0] is None


def test_fan_speed():
    assert [e.vacuum(cache({(2, 1): 2, (4, 4): v}))[0].get("fan_speed") for v in (0, 1, 2, 3, 4)] == \
        ["silent", "standard", "strong", "turbo", None]


def test_vacuum_attributes_slice_3():
    attrs = e.vacuum(cache({(2, 1): State.SWEEPING, (4, 7): 1}))[1]
    assert attrs["vacuum_state"] == "sweeping" and attrs["skip_area_available"] is True
    assert attrs["completed_segments"] is None and attrs["current_segment"] is None  # map: slice 7
    assert e.vacuum(cache({(2, 1): State.SWEEPING, (4, 7): 1, (4, 25): 1}))[1]["skip_area_available"] is False
    assert e.vacuum(cache({(2, 1): State.PAUSED, (4, 7): 1}))[1]["skip_area_available"] is False


@pytest.mark.parametrize("values, available", [
    ({(15, 3): 1}, {"start_auto_empty": True, "self_clean": True, "manual_drying": False}),
    ({(15, 3): 1, (4, 25): 1}, {"start_auto_empty": False, "self_clean": True, "manual_drying": False}),
    ({(15, 3): 0, (2, 2): ErrorCode.BUMPER}, {"start_auto_empty": False, "self_clean": False, "manual_drying": False}),
    ({(3, 2): 1}, {"start_auto_empty": False, "self_clean": True, "manual_drying": True}),
    ({(3, 2): 1, (4, 7): 1}, {"start_auto_empty": False, "self_clean": True, "manual_drying": False}),
    ({(4, 25): 2}, {"start_auto_empty": False, "self_clean": True, "manual_drying": True}),
])
def test_button_availability(values, available):
    known = {(2, 2): 0, (4, 25): 0, **values}  # self_clean needs both known (fails closed otherwise)
    assert {s: e.button_available(cache(known), s) for s in e.BUTTONS} == available


def test_switch():
    assert e.switch(cache({(4, 45): 1})) == ("on", {"value": 1})
    assert e.switch(cache({(4, 45): 0})) == ("off", {"value": 0})
    assert e.switch(cache({(4, 45): "1"}))[0] is None


# selects (§5.4): slice 4

def smart(**kv):
    return json.dumps([{"k": k, "v": v} for k, v in kv.items()])


@pytest.mark.parametrize("suffix, values, key, raw", [
    ("cleangenius", {(4, 50): smart(SmartHost=0)}, "off", 0),
    ("cleangenius", {(4, 50): smart(SmartHost=1)}, "routine_cleaning", 1),
    ("cleangenius", {(4, 50): smart(SmartHost=2, CleanRoute=1)}, "deep_cleaning", 2),
    ("cleaning_mode", {(4, 23): 0x020100}, "sweeping_and_mopping", 0x020100),
    ("cleaning_mode", {(4, 23): 0x020102}, "sweeping", 0x020102),
    ("cleaning_mode", {(4, 23): 1}, "mopping", 1),
    ("cleaning_mode", {(4, 23): 3}, "mopping_after_sweeping", 3),
    ("suction_level", {(4, 4): 0}, "quiet", 0),
    ("suction_level", {(4, 4): 3}, "turbo", 3),
    ("mop_pad_humidity", {(28, 1): 5}, "slightly_dry", 5),
    ("mop_pad_humidity", {(28, 1): 6}, "moist", 6),
    ("mop_pad_humidity", {(28, 1): 16}, "moist", 16),
    ("mop_pad_humidity", {(28, 1): 26}, "moist", 26),
    ("mop_pad_humidity", {(28, 1): 27}, "wet", 27),
    ("cleaning_route", {(4, 50): smart(CleanRoute=4)}, "quick", 4),
    ("cleaning_route", {(4, 50): smart(CleanRoute=1)}, "standard", 1),
    ("cleaning_route", {(4, 50): smart(CleanRoute=3), (4, 23): 2}, "standard", 3),  # the mode vacuums
    ("cleaning_route", {(4, 50): smart(CleanRoute=2), (4, 23): 1}, None, 2),  # mopping: not an option
    ("mop_temperature", {(28, 46): 0}, "normal", 0),
    ("mop_temperature", {(28, 46): 1}, "warm", 1),
    ("mop_temperature", {(28, 46): 7}, None, 7),
    ("suction_level", {}, None, None),
])
def test_select_read(suffix, values, key, raw):
    assert e.select(cache(values), suffix) == (key, raw)


V50 = "mova.vacuum.r2582a"


@pytest.mark.parametrize("values, key", [
    ({(4, 50): smart(CleanRoute=2), (4, 23): 2}, "intensive"),  # #29: read back as itself, also while sweeping
    ({(4, 50): smart(CleanRoute=3), (4, 23): 0}, "deep"),
    ({(4, 50): smart(CleanRoute=4)}, "quick"),
    ({(4, 50): smart(CleanRoute=1)}, "standard"),
    ({(4, 50): smart(CleanRoute=9)}, None),
])
def test_four_routes_on_the_v50(values, key):
    assert e.select(cache(values), "cleaning_route", V50)[0] == key
    assert list(e.select_options("cleaning_route", V50)) == ["quick", "standard", "intensive", "deep"]
    assert list(e.select_options("cleaning_route", "dreame.vacuum.r2416")) == ["quick", "standard"]
    assert list(e.select_options("cleaning_route")) == ["quick", "standard"]
    assert e.select_write(cache(values), "cleaning_route", "deep", V50) == ((4, 50), '{"k":"CleanRoute","v":3}')
    assert e.select_write(cache(values), "cleaning_route", "deep") is None


GENIUS = {(4, 50): smart(SmartHost=1, CleanRoute=1)}
PLAIN = {(4, 50): smart(SmartHost=0, CleanRoute=1), (4, 23): 0, (4, 26): 0, (4, 7): 0, (28, 46): 0}  # sweeping and mopping, no task


@pytest.mark.parametrize("values, available", [
    (PLAIN, {"cleangenius", "cleaning_mode", "suction_level", "mop_pad_humidity", "cleaning_route", "mop_temperature"}),
    ({**GENIUS, (4, 23): 0, (4, 26): 0, (4, 7): 0}, {"cleangenius"}),  # CleanGenius on: five unavailable (the dump)
    ({**PLAIN, (4, 26): 1}, {"cleangenius"}),  # custom
    ({**PLAIN, (4, 7): 1}, {"cleaning_mode", "suction_level", "mop_temperature"}),  # task open
    ({**PLAIN, (4, 7): 1, (4, 23): 3}, {"suction_level", "mop_temperature"}),  # task open, mop after sweep
    ({**PLAIN, (4, 23): 1}, {"cleangenius", "cleaning_mode", "mop_pad_humidity", "cleaning_route", "mop_temperature"}),
    ({**PLAIN, (4, 23): 2}, {"cleangenius", "cleaning_mode", "suction_level", "cleaning_route"}),  # sweeping
    ({(4, 50): smart(SmartHost=0, CleanRoute=0), (4, 23): 0, (4, 26): 0, (4, 7): 0, (28, 46): 0},
     {"cleangenius", "cleaning_mode", "suction_level", "mop_pad_humidity", "mop_temperature"}),  # route 0
])
def test_select_availability(values, available):
    assert {s for s in e.SELECTS if e.select_available(cache(values), s)} == available


def test_vacuum_select_attributes_even_when_unavailable():
    values = {**GENIUS, (2, 1): 13, (4, 23): 0, (4, 4): 1, (28, 1): 16, (28, 46): 0}
    attrs = e.vacuum(cache(values))[1]
    assert {k: attrs[k] for k in e.SELECTS} == {
        "cleangenius": "Routine cleaning", "cleaning_mode": "Sweeping and mopping", "suction_level": "Standard",
        "mop_pad_humidity": "Moist", "cleaning_route": "Standard", "mop_temperature": "Normal"}
    assert e.vacuum(cache({(2, 1): 13}))[1]["cleangenius"] is None


def test_sensor_metadata_as_the_spec_lists_it():
    """§5.2 transcribed by hand (E3, E6): a changed unit or state class would break long-term statistics."""
    spec = {
        "battery_level": ("Battery Level", "%", "battery", "measurement"),
        "cleaning_time": ("Cleaning Time", "min", "duration", None),
        "cleaned_area": ("Cleaned Area", "m²", "area", None),
        "cleaning_progress": ("Cleaning Progress", "%", None, None),
        "drying_progress": ("Drying Progress", "%", None, None),
        "drying_left": ("Drying Left", "min", "duration", None),
        "main_brush_left": ("Main Brush", "%", None, None),
        "side_brush_left": ("Side Brush", "%", None, None),
        "filter_left": ("Filter", "%", None, None),
        "sensor_dirty_left": ("Sensor Cleaning", "%", None, None),
        "wheel_dirty_left": ("Wheel Cleaning", "%", None, None),
        "main_brush_time_left": ("Main Brush Time Left", "h", "duration", None),
        "side_brush_time_left": ("Side Brush Time Left", "h", "duration", None),
        "filter_time_left": ("Filter Time Left", "h", "duration", None),
        "sensor_dirty_time_left": ("Sensor Dirty Time Left", "h", "duration", None),
        "wheel_dirty_time_left": ("Wheel Dirty Time Left", "h", "duration", None),
        "cleaning_count": ("Cleaning Count", "x", None, "total_increasing"),
        "total_cleaned_area": ("Total Cleaned Area", "m²", "area", "total_increasing"),
        "total_cleaning_time": ("Total Cleaning Time", "min", "duration", "total_increasing"),
        "first_cleaning_date": ("First Cleaning Date", None, "timestamp", None),
        "cleaning_history": ("Cleaning History", None, "timestamp", None),
        "self_wash_base_status": ("Self-Wash Base Status", None, None, None),
    }
    for suffix, row in spec.items():
        assert e.SENSORS[suffix][:4] == row, suffix
    assert len(e.SENSORS) == 36


def test_select_options_as_the_spec_lists_them():
    assert {s: list(o) for s, (_, o) in e.SELECTS.items()} == {
        "cleangenius": ["off", "routine_cleaning", "deep_cleaning"],
        "cleaning_mode": ["sweeping", "mopping", "sweeping_and_mopping", "mopping_after_sweeping"],
        "suction_level": ["quiet", "standard", "strong", "turbo"],
        "mop_pad_humidity": ["slightly_dry", "moist", "wet"],
        "cleaning_route": ["quick", "standard"],
        "mop_temperature": ["normal", "warm"]}
    assert {s: n for s, (n, _) in e.SELECTS.items()} == {
        "cleangenius": "CleanGenius", "cleaning_mode": "Cleaning Mode", "suction_level": "Suction Level",
        "mop_pad_humidity": "Mop Pad Humidity", "cleaning_route": "Route", "mop_temperature": "Mop Temperature"}
