"""ENTITIES slice 2: the `all` discovery set in shadow mode (E12), stale configs (E11), the id interlock (E13)."""
import asyncio
import json

import pytest
from conftest import DID
from test_cloud_api import ROBOT_STATUS, dumps, run
from test_discovery import BASE, config_topics, ha_ctx

from mova_local import discovery, entities

P = "mova_v50"
PREFIX = "homeassistant"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(discovery, "TICK", 0.05)


def cfgs(ha):
    return {t: json.loads(v) for t, v in ha.retained.items() if t.endswith("/config")}


def by_entity(ha):
    return {v["default_entity_id"]: v for v in cfgs(ha).values() if "default_entity_id" in v}


async def push(c, *items):
    await c.publish(ROBOT_STATUS, dumps({"id": 1, "data": {"method": "properties_changed", "params": [
        {"did": DID, "siid": s, "piid": p, "value": v} for (s, p), v in items]}}))


SHADOW = dict(device_name="MOVA V50", discovery_set="all", discovery_shadow=True)


def test_shadow_sensor_configs(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: f"sensor.{P}_shadow_state" in by_entity(ha))
            ids = by_entity(ha)
            for suffix, (name, unit, dclass, sclass, attrs) in entities.SENSORS.items():
                v = ids[f"sensor.{P}_shadow_{suffix}"]
                assert v["unique_id"] == f"mova_local_{DID}_shadow_{suffix}"
                assert v["name"] == name and v["state_topic"] == f"{BASE}/sensor/{suffix}/state"
                assert (v.get("unit_of_measurement"), v.get("device_class"), v.get("state_class")) == (unit, dclass, sclass)
                assert ("json_attributes_topic" in v) == attrs
                topic = f"{PREFIX}/sensor/mova_local_{DID}_shadow_{suffix}/config"
                assert json.loads(ha.retained[topic]) == v
            assert ids[f"sensor.{P}_shadow_battery_level"]["unit_of_measurement"] == "%"
            assert ids[f"sensor.{P}_shadow_total_cleaned_area"]["state_class"] == "total_increasing"
            problem = ids[f"binary_sensor.{P}_shadow_problem"]
            assert (problem["name"], problem["device_class"], problem["payload_on"], problem["payload_off"]) == \
                ("Problem", "problem", "on", "off")
            # the extras keep their own ids, unshadowed
            assert f"sensor.{P}_schedules" in ids and f"button.{P}_find_pet" in ids
            assert not any(k.startswith(f"sensor.{P}_shadow_schedules") for k in ids)
            assert f"{PREFIX}/sensor/mova_local_{DID}_antiscalant/config" in ha.retained
            # 36 sensors and the problem sensor of slice 1
            assert sum(k.startswith(f"sensor.{P}_shadow_") for k in ids) == 36
    run(go())


def test_real_ids_after_the_interlock(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "interlock", lambda *a: _answer(True))

    async def go():
        async with ha_ctx(tls_files, tmp_path, device_name="MOVA V50", discovery_set="all") as (ha, (app, c, a, b)):
            await ha.until(lambda: f"sensor.{P}_state" in by_entity(ha))
            v = by_entity(ha)[f"sensor.{P}_state"]
            assert v["unique_id"] == f"mova_local_{DID}_state" and v["name"] == "State"
            assert f"binary_sensor.{P}_problem" in by_entity(ha)
            assert not any("_shadow" in k for k in by_entity(ha))
    run(go())


async def _answer(value):
    return value


def test_states_and_extra_availability(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/cleaning_progress") == b"offline")
            v = by_entity(ha)[f"sensor.{P}_shadow_cleaning_progress"]
            assert v["availability"] == [{"topic": f"{BASE}/availability"}, {"topic": f"{BASE}/avail/cleaning_progress"}]
            assert v["availability_mode"] == "all" and "availability_topic" not in v
            assert "availability" not in by_entity(ha)[f"sensor.{P}_shadow_battery_level"]
            await push(c, ((3, 1), 77), ((4, 7), 3), ((4, 63), 40), ((2, 1), 1), ((2, 2), 0), ((27, 3), 2))
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/cleaning_progress") == b"online")
            assert ha.retained[f"{BASE}/sensor/battery_level/state"] == b"77"
            assert json.loads(ha.retained[f"{BASE}/sensor/battery_level/attributes"]) == {"value": 77}
            assert ha.retained[f"{BASE}/sensor/task_status/state"] == b"room_cleaning"
            assert ha.retained[f"{BASE}/sensor/cleaning_progress/state"] == b"40"
            assert ha.retained[f"{BASE}/sensor/state/state"] == b"sweeping"
            assert ha.retained[f"{BASE}/binary_sensor/problem/state"] == b"on"
            assert json.loads(ha.retained[f"{BASE}/binary_sensor/problem/attributes"]) == \
                {"type": "dock", "code": "dust_bag_check"}
            await push(c, ((4, 7), 0))
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/cleaning_progress") == b"offline")
            assert all(p.retain for p in ha.pubs)
    run(go())


def test_history_sensor_from_stored_events(tls_files, tmp_path):
    (tmp_path / "events.jsonl").write_text(json.dumps({"t": 1, "siid": 4, "eiid": 1, "arguments": [
        {"piid": 8, "value": 1700000000}, {"piid": 2, "value": 12}, {"piid": 3, "value": 9}]}) + "\n")

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/cleaning_history") == b"online")
            assert ha.retained[f"{BASE}/sensor/cleaning_history/state"] == b"2023-11-14T22:13:20+00:00"
            # a new 4.1 event from the robot refreshes it
            args = [{"piid": 8, "value": 1700100000}, {"piid": 2, "value": 5}, {"piid": 3, "value": 1}]
            await c.publish(ROBOT_STATUS, dumps({"id": 7, "data": {"method": "event_occured",
                                                                   "params": {"siid": 4, "eiid": 1, "arguments": args}}}))
            await ha.until(lambda: ha.retained.get(f"{BASE}/sensor/cleaning_history/state")
                           == b"2023-11-16T02:00:00+00:00")
    run(go())


# E11: stale configs

def test_shadow_off_clears_exactly_the_dropped_configs(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: f"sensor.{P}_shadow_state" in by_entity(ha))
            await asyncio.sleep(0.2)
            shadow_all = {t for t in config_topics(ha) if "_shadow_" in t}
            extras = config_topics(ha) - shadow_all
        assert json.loads((tmp_path / "discovery_topics.json").read_text()) == sorted(config_topics(ha))
        async with ha_ctx(tls_files, tmp_path, device_name="MOVA V50") as (ha2, ctx):
            await ha2.until(lambda: extras <= set(ha2.retained))
            emptied = {p.topic for p in ha2.pubs if p.payload == b""}
            assert emptied == shadow_all
            topics = [p.topic for p in ha2.pubs]
            assert max(topics.index(t) for t in shadow_all) < min(topics.index(t) for t in extras)  # cleared first
        assert json.loads((tmp_path / "discovery_topics.json").read_text()) == sorted(extras)
    run(go())


def test_no_stored_list_clears_nothing(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, ctx):
            await ha.until(lambda: f"sensor.{P}_shadow_state" in by_entity(ha))
            assert not any(p.payload == b"" for p in ha.pubs)
    run(go())


# E13: interlock

# the registry-based check itself: test_audit_discovery.py

REAL = dict(device_name="MOVA V50", discovery_set="all")


def test_interlock_fails_closed_without_a_token(tls_files, tmp_path, monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **REAL) as (ha, ctx):
            await ha.until(lambda: f"sensor.{P}_schedules" in by_entity(ha))
            await asyncio.sleep(0.3)
            assert not any(f"mova_local_{DID}_state" in p.topic for p in ha.pubs)
    run(go())


def test_interlock_skipped_when_the_real_set_was_ours(tls_files, tmp_path, monkeypatch):
    real = sorted(f"{PREFIX}/sensor/mova_local_{DID}_{s}/config" for s in entities.SENSORS)
    (tmp_path / "discovery_topics.json").write_text(json.dumps(real))
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)  # would fail closed if it asked

    async def go():
        async with ha_ctx(tls_files, tmp_path, **REAL) as (ha, ctx):
            await ha.until(lambda: f"sensor.{P}_state" in by_entity(ha))
            assert not any(p.payload == b"" for p in ha.pubs)
    run(go())


# slice 3: vacuum, buttons, switch through the real broker, robot and guard

def test_vacuum_button_switch_configs(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: f"vacuum.{P}_shadow" in by_entity(ha))
            ids = by_entity(ha)
            v = ids[f"vacuum.{P}_shadow"]
            assert v["name"] is None and v["unique_id"] == f"mova_local_{DID}_shadow_vacuum"
            assert (v["state_topic"], v["command_topic"], v["set_fan_speed_topic"], v["send_command_topic"]) == (
                f"{BASE}/vacuum/state", f"{BASE}/vacuum/command", f"{BASE}/vacuum/set_fan_speed",
                f"{BASE}/vacuum/send_command")
            assert v["clean_segments_command_topic"] == f"{BASE}/vacuum/clean_segments"  # §2.3 vacuum.clean_area
            assert v["fan_speed_list"] == ["silent", "standard", "strong", "turbo"]
            assert set(v["supported_features"]) == {"start", "pause", "stop", "return_home", "locate", "status",
                                                    "fan_speed", "send_command"}
            for suffix, name in (("start_auto_empty", "Start Auto Empty"), ("self_clean", "Self Clean"),
                                 ("manual_drying", "Manual Drying")):
                b = ids[f"button.{P}_shadow_{suffix}"]
                assert (b["name"], b["command_topic"], b["payload_press"]) == \
                    (name, f"{BASE}/button/{suffix}/press", "press")
                assert b["availability"][1] == {"topic": f"{BASE}/avail/{suffix}"}
            s = ids[f"switch.{P}_shadow_auto_mount_mop"]
            assert (s["name"], s["command_topic"], s["state_topic"], s["payload_on"], s["payload_off"]) == (
                "Auto Mop Mounting", f"{BASE}/switch/auto_mount_mop/set", f"{BASE}/switch/auto_mount_mop/state",
                "on", "off")
            await push(c, ((2, 1), 13), ((2, 2), 0), ((3, 2), 3), ((4, 4), 2), ((4, 45), 1), ((15, 3), 1), ((4, 25), 0))
            await ha.until(lambda: ha.retained.get(f"{BASE}/switch/auto_mount_mop/state") == b"on")
            assert json.loads(ha.retained[f"{BASE}/vacuum/state"]) == {"state": "docked", "fan_speed": "strong"}
            assert json.loads(ha.retained[f"{BASE}/vacuum/attributes"])["vacuum_state"] == "charging_completed"
            assert ha.retained[f"{BASE}/avail/start_auto_empty"] == b"online"
            assert ha.retained[f"{BASE}/avail/self_clean"] == b"online"
    run(go())


def test_vacuum_command_reaches_the_robot_and_retained_ones_do_not(tls_files, tmp_path):
    from test_cloud_api import ctrl

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: any(f"{BASE}/vacuum/command" in [t for t, _ in s.topics] for s in ha.subs))
            ha.send(f"{BASE}/vacuum/command", b"stop", retain=True)  # replayed by the broker: never a command
            ha.send(f"{BASE}/switch/auto_mount_mop/set", b"off", retain=True)
            ha.send(f"{BASE}/button/self_clean/press", b"press", retain=True)
            await c.nothing(0.3)
            ha.send(f"{BASE}/button/start_auto_empty/press", b"press")  # 15.3 unknown: unavailable
            await c.nothing(0.3)
            ha.send(f"{BASE}/vacuum/command", b"locate")
            cmd = await ctrl(c)
            assert cmd["method"] == "action" and cmd["params"] == {"did": DID, "siid": 7, "aiid": 1, "in": []}
            subs = [t for s in ha.subs for t, q in s.topics]
            assert all(q == 0 for s in ha.subs for _, q in s.topics)
            assert {f"{BASE}/vacuum/command", f"{BASE}/vacuum/set_fan_speed", f"{BASE}/switch/auto_mount_mop/set",
                    f"{BASE}/button/self_clean/press"} <= set(subs)
    run(go())


def test_extras_mode_subscribes_as_before(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path) as (ha, ctx):
            await ha.until(lambda: ha.subs)
            await asyncio.sleep(0.2)
            assert len(ha.subs) == 1 and not any("vacuum" in t for s in ha.subs for t, _ in s.topics)
    run(go())


# slice 4: selects

def test_select_config_state_and_write(tls_files, tmp_path):
    from test_cloud_api import ctrl, reply

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: f"select.{P}_shadow_cleaning_mode" in by_entity(ha))
            ids = by_entity(ha)
            names = {"cleangenius": "CleanGenius", "cleaning_mode": "Cleaning Mode", "suction_level": "Suction Level",
                     "mop_pad_humidity": "Mop Pad Humidity", "cleaning_route": "Route",
                     "mop_temperature": "Mop Temperature"}
            for suffix, name in names.items():
                v = ids[f"select.{P}_shadow_{suffix}"]
                assert v["name"] == name and v["command_topic"] == f"{BASE}/select/{suffix}/set"
                assert v["availability"][1] == {"topic": f"{BASE}/avail/{suffix}"}
            assert ids[f"select.{P}_shadow_suction_level"]["options"] == ["quiet", "standard", "strong", "turbo"]
            await push(c, ((4, 50), '[{"k":"SmartHost","v":1},{"k":"CleanRoute","v":1}]'), ((4, 23), 0x020100),
                       ((4, 4), 1), ((4, 7), 0), ((2, 1), 13))
            await ha.until(lambda: ha.retained.get(f"{BASE}/select/cleangenius/state") == b"routine_cleaning")
            assert ha.retained[f"{BASE}/avail/suction_level"] == b"offline"  # CleanGenius on
            attrs = json.loads(ha.retained[f"{BASE}/vacuum/attributes"])
            assert attrs["cleangenius"] == "Routine cleaning" and attrs["suction_level"] == "Standard"
            ha.send(f"{BASE}/select/suction_level/set", b"turbo")  # unavailable: refused
            await c.nothing(0.3)
            await push(c, ((4, 50), '[{"k":"SmartHost","v":0},{"k":"CleanRoute","v":1}]'))
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/cleaning_mode") == b"online")
            ha.send(f"{BASE}/select/cleaning_mode/set", b"sweeping", retain=True)  # stale: ignored
            await c.nothing(0.3)
            ha.send(f"{BASE}/select/cleaning_mode/set", b"sweeping")
            cmd = await ctrl(c)  # audit 5: 4.23 is read right before the write
            assert cmd["method"] == "get_properties" and [(p["siid"], p["piid"]) for p in cmd["params"]] == [(4, 23)]
            await reply(c, cmd["id"], [{"did": DID, "siid": 4, "piid": 23, "code": 0, "value": 0x020100}])
            cmd = await ctrl(c)
            assert cmd["method"] == "set_properties"
            assert cmd["params"] == [{"did": DID, "siid": 4, "piid": 23, "value": 0x020102}]
    run(go())


# slice 5: send_command through the broker

def test_send_command_through_the_broker(tls_files, tmp_path):
    from test_cloud_api import ctrl

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            topic = f"{BASE}/vacuum/send_command"
            await ha.until(lambda: any(topic in [t for t, _ in s.topics] for s in ha.subs))
            ha.send(topic, b"request_map", retain=True)  # stale: ignored
            ha.send(topic, b'{"command":"clean_segment","segments":[1]}')  # no map yet: refused
            ha.send(topic, b'{"command":"set_properties","siid":99}')  # not in the table
            await c.nothing(0.3)
            ha.send(topic, b'{"command":"request_map"}')
            cmd = await ctrl(c)
            assert cmd["params"] == {"did": DID, "siid": 6, "aiid": 1, "in": [
                {"piid": 2, "value": '{"req_type":1,"frame_type":"I","force_type":1}'}]}
    run(go())


def test_stored_topics_keep_a_negative_did(tmp_path):
    # issue #1: a negative-DID install must still find its old configs, or E11 never clears them
    from types import SimpleNamespace
    good = [f"homeassistant/sensor/{discovery.BASE}_-1234567890_battery/config", f"homeassistant/sensor/{discovery.BASE}_1234567890_battery/config"]
    bad = [f"homeassistant/sensor/{discovery.BASE}_--1_battery/config", f"homeassistant/sensor/{discovery.BASE}_-_battery/config"]
    (tmp_path / discovery.STORED).write_text(json.dumps(good + bad))
    me = SimpleNamespace(store=SimpleNamespace(root=tmp_path), cfg=SimpleNamespace(discovery_prefix="homeassistant"))
    assert discovery.Discovery._stored(me) == good
