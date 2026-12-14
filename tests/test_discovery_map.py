"""ENTITIES slice 7 wiring: camera.<P>_map, room ids for clean_segment, current_room, vacuum segments, map
requests (§6.4), the map_layout option and the read-only /debug/mapprobe endpoint. Fixtures built by code."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from conftest import DID, http_request
from test_cloud_api import ROBOT_STATUS, ctrl, dumps, reply, run
from test_commands import FakeRobot
from test_config import REQUIRED, write
from test_discovery import BASE, ha_ctx
from test_discovery_all import P, PREFIX, SHADOW, by_entity, push
from test_forward import saved_list, write_saved
from test_mapimg import A_ID, B_ID, ROWS, make_frame

from mova_local import commands, discovery, frames, mapimg
from mova_local.config import ConfigError, load
from mova_local.discovery import Discovery

IMAGE, ATTRS, AVAIL = f"{BASE}/camera/map/image", f"{BASE}/camera/map/attributes", f"{BASE}/avail/map"
IN_A = (-875, -375, 45)  # centre of cell (2, 2): room A of the synthetic map
IN_B = (-625, -425, 90)  # cell (7, 1): room B


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(discovery, "TICK", 0.05)


def save(tmp_path, frame=None):
    write_saved(tmp_path, saved_list(frames.encode(frame or make_frame())))


async def live(c, robot, tail=None):
    text = frames.encode(make_frame(robot=robot, frame_type="P", tail=tail or {}))
    await c.publish(ROBOT_STATUS, dumps({"id": 1, "data": {"method": "properties_changed", "params": [
        {"did": DID, "siid": 6, "piid": 1, "value": text}]}}))


def image_pubs(ha):
    return [p for p in ha.pubs if p.topic == IMAGE and p.payload]


def test_camera_config_image_once_and_pose_attributes(tls_files, tmp_path):
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: IMAGE in ha.retained and ATTRS in ha.retained)
            cfg = by_entity(ha)[f"camera.{P}_shadow_map"]
            assert cfg["name"] == "Current Map" and cfg["topic"] == IMAGE and cfg["json_attributes_topic"] == ATTRS
            assert cfg["unique_id"] == f"mova_local_{DID}_shadow_map"
            assert cfg["availability"] == [{"topic": f"{BASE}/availability"}, {"topic": AVAIL}]
            assert f"{PREFIX}/camera/mova_local_{DID}_shadow_map/config" in ha.retained
            assert ha.retained[AVAIL] == b"online"
            assert ha.retained[IMAGE] == mapimg.build(make_frame()).png
            first = json.loads(ha.retained[ATTRS])
            assert set(first["rooms"]) == {str(A_ID), str(B_ID)} and first["map_id"] == 3
            assert first["vacuum_position"] is None and first["updated_at"]
            assert len(first["calibration_points"]) == 3
            await live(c, IN_B)
            await ha.until(lambda: json.loads(ha.retained[ATTRS])["vacuum_position"] is not None)
            after = json.loads(ha.retained[ATTRS])
            assert after["vacuum_position"] == {"x": IN_B[0], "y": IN_B[1], "a": IN_B[2]}
            assert after["updated_at"] == first["updated_at"]  # a pose update never touches the image
            await asyncio.sleep(0.2)
            assert len(image_pubs(ha)) == 1 and all(p.retain for p in image_pubs(ha))
    run(go())


def test_image_again_only_when_the_picture_changes(tls_files, tmp_path):
    save(tmp_path)
    bigger_b = ROWS[:3] + [".Aaa#bbb."] + ROWS[4:]

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ATTRS in ha.retained)
            first = json.loads(ha.retained[ATTRS])
            save(tmp_path, make_frame(rows=bigger_b))
            await ha.until(lambda: len(image_pubs(ha)) == 2)
            second = json.loads(ha.retained[ATTRS])
            assert ha.retained[IMAGE] == mapimg.build(make_frame(rows=bigger_b)).png != image_pubs(ha)[0].payload
            assert second["updated_at"] != first["updated_at"]
            assert second["rooms"][str(B_ID)]["y1"] > first["rooms"][str(B_ID)]["y1"]
            tail = {"seg_inf": {str(B_ID): {"type": 7, "index": 0}}}  # new names, same pixels and colours
            save(tmp_path, make_frame(rows=bigger_b, tail=tail))
            await ha.until(lambda: json.loads(ha.retained[ATTRS])["rooms"][str(B_ID)]["name"] == "Balcony")
            await asyncio.sleep(0.2)
            assert len(image_pubs(ha)) == 2
            assert json.loads(ha.retained[ATTRS])["updated_at"] == second["updated_at"]
    run(go())


def test_image_over_the_cap_not_published(tls_files, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="mova_local.discovery")
    monkeypatch.setattr(discovery, "IMAGE_MAX", 10)
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ATTRS in ha.retained and ha.retained.get(AVAIL) == b"offline")
            await asyncio.sleep(0.3)  # several ticks
            assert IMAGE not in ha.retained
            assert app.discovery.commands.rooms() == {A_ID, B_ID}  # rooms and attributes still there
    run(go())
    assert sum("byte cap" in r.getMessage() for r in caplog.records) == 1


def test_unusable_map_keeps_discovery_running(tls_files, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="mova_local.discovery")

    def broken(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(mapimg, "build", broken)
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.retained.get(AVAIL) == b"offline")
            await push(c, ((3, 1), 64))
            await ha.until(lambda: ha.retained.get(f"{BASE}/sensor/battery_level/state") == b"64")
            assert IMAGE not in ha.retained and ATTRS not in ha.retained
    run(go())
    assert sum("saved map not usable" in r.getMessage() for r in caplog.records) == 1


def test_no_saved_map_camera_unavailable(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ha.retained.get(AVAIL) == b"offline")
            assert f"camera.{P}_shadow_map" in by_entity(ha)
            assert IMAGE not in ha.retained and ATTRS not in ha.retained
            assert app.discovery.commands.rooms() is None
    run(go())


def test_rooms_current_room_and_segments(tls_files, tmp_path):
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: IMAGE in ha.retained)
            assert app.discovery.commands.rooms() == {A_ID, B_ID}
            assert ha.retained[f"{BASE}/avail/current_room"] == b"offline"
            await push(c, ((4, 7), 3), ((2, 1), 2))  # task open, robot idle: no map request
            await live(c, IN_A, {"combinecleanedarea": [[B_ID]], "combinenotcleanedarea": [[A_ID]]})
            await ha.until(lambda: ha.retained.get(f"{BASE}/avail/current_room") == b"online")
            name = mapimg.build(make_frame()).rooms[str(A_ID)]["name"]
            assert ha.retained[f"{BASE}/sensor/current_room/state"] == name.encode()
            assert json.loads(ha.retained[f"{BASE}/sensor/current_room/attributes"])["room_id"] == A_ID
            await ha.until(lambda: json.loads(ha.retained[f"{BASE}/vacuum/attributes"])["current_segment"] == A_ID)
            vac = json.loads(ha.retained[f"{BASE}/vacuum/attributes"])
            assert vac["completed_segments"] == [B_ID]
            cam = json.loads(ha.retained[ATTRS])
            assert (cam["completed_segments"], cam["pending_segments"]) == ([B_ID], [A_ID])
    run(go())


def test_clean_segment_accepts_room_of_the_saved_map(tls_files, tmp_path):
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            topic = f"{BASE}/vacuum/send_command"
            await ha.until(lambda: IMAGE in ha.retained and any(topic in [t for t, _ in s.topics] for s in ha.subs))
            ha.send(topic, json.dumps({"command": "clean_segment", "segments": [A_ID + 1]}).encode())  # not a room
            await c.nothing(0.3)
            ha.send(topic, json.dumps({"command": "clean_segment", "segments": [B_ID]}).encode())
            cmd = await ctrl(c)
            assert (cmd["params"]["siid"], cmd["params"]["aiid"]) == (4, 1)
            assert json.loads(cmd["params"]["in"][1]["value"])["selects"][0][0] == B_ID
    run(go())


def test_segments_and_clean_area(tls_files, tmp_path):
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            topic, state = f"{BASE}/vacuum/clean_segments", f"{BASE}/vacuum/state"
            await ha.until(lambda: IMAGE in ha.retained and any(topic in [t for t, _ in s.topics] for s in ha.subs))
            assert by_entity(ha)[f"vacuum.{P}_shadow"]["clean_segments_command_topic"] == topic
            await ha.until(lambda: f"{BASE}/vacuum/attributes" in ha.retained)
            assert state not in ha.retained  # 2.1 unknown: no state yet, and the attributes still go out
            await push(c, ((2, 1), 13), ((2, 2), 0), ((4, 4), 2))
            await ha.until(lambda: "segments" in json.loads(ha.retained.get(state, b"{}")))
            rooms = mapimg.build(make_frame()).rooms  # saved map 3
            assert json.loads(ha.retained[state]) == {"state": "docked", "fan_speed": "strong", "segments": {
                f"3_{A_ID}": rooms[str(A_ID)]["name"], f"3_{B_ID}": rooms[str(B_ID)]["name"]}}
            ha.send(topic, json.dumps([f"4_{A_ID}"]).encode())  # a room of another saved map
            await c.nothing(0.3)
            ha.send(topic, json.dumps([f"3_{B_ID}", f"3_{A_ID}"]).encode())
            cmd = await ctrl(c)
            assert (cmd["params"]["siid"], cmd["params"]["aiid"]) == (4, 1)
            assert [s[0] for s in json.loads(cmd["params"]["in"][1]["value"])["selects"]] == [B_ID, A_ID]
    run(go())


def test_segments_follow_a_new_saved_map(tls_files, tmp_path):
    save(tmp_path)

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            topic, state = f"{BASE}/vacuum/clean_segments", f"{BASE}/vacuum/state"
            await push(c, ((2, 1), 13), ((2, 2), 0))

            def segments():
                return json.loads(ha.retained.get(state, b"{}")).get("segments", {})
            await ha.until(lambda: f"3_{A_ID}" in segments())
            ha.send(topic, b'["9_9"]')  # refused; the command side has now read map 3's segments
            await c.nothing(0.3)
            save(tmp_path, make_frame(map_id=4, tail={"seg_inf": {str(B_ID): {"type": 7, "index": 0}}}))
            await ha.until(lambda: f"4_{A_ID}" in segments())
            assert segments()[f"4_{B_ID}"] == "Balcony" and not any(k.startswith("3_") for k in segments())
            ha.send(topic, json.dumps([f"3_{A_ID}"]).encode())  # mapped on the old map: left out, so refused
            await c.nothing(0.3)
            ha.send(topic, json.dumps([f"4_{B_ID}"]).encode())
            cmd = await ctrl(c)
            assert [s[0] for s in json.loads(cmd["params"]["in"][1]["value"])["selects"]] == [B_ID]
    run(go())


def test_no_segments_without_a_saved_map(tls_files, tmp_path):
    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await push(c, ((2, 1), 13), ((2, 2), 0))
            await ha.until(lambda: f"{BASE}/vacuum/state" in ha.retained)
            assert "segments" not in json.loads(ha.retained[f"{BASE}/vacuum/state"])
            ha.send(f"{BASE}/vacuum/clean_segments", b'["3_4"]')
            await c.nothing(0.3)
    run(go())


def test_map_request_through_the_shared_limiter(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "MAP_SILENCE", 0.1)  # silence re-asks fast; the 3 s limit must still hold

    async def go():
        async with ha_ctx(tls_files, tmp_path, **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: IMAGE not in ha.retained and ha.retained.get(AVAIL) == b"offline")
            await c.nothing(0.3)  # idle: no request
            await push(c, ((2, 1), 1))  # sweeping -> vacuum state cleaning
            cmd = await ctrl(c)
            assert cmd["params"] == {"did": DID, "siid": 6, "aiid": 1, "in": [
                {"piid": 2, "value": commands.MAP_REQUEST}]}
            await reply(c, cmd["id"], {"code": 0})  # answered: only the 3 s limit can hold the next one back
            await c.nothing(1.5)  # silence says ask again every tick; under REFRESH_DELAY (2 s), so no read-back
    run(go())


def _tick_discovery(monkeypatch):
    robot = FakeRobot.__new__(FakeRobot)
    robot.cache = {}
    d = Discovery(SimpleNamespace(map_layout="", select_saved_map_before_room_clean=False), None, robot, None, None,
                  forward=SimpleNamespace(live=None, saved_map=lambda: None))
    sent = []
    monkeypatch.setattr(d.commands, "send_command", sent.append)
    return d, sent


def test_map_request_timing(monkeypatch):
    d, sent = _tick_discovery(monkeypatch)
    times = []
    for now, cleaning, new_frame in [(0, False, False), (1, True, False), (2, True, False), (60.9, True, False),
                                     (61, True, False), (62, True, True), (100, True, False), (122, True, False),
                                     (130, False, False), (131, True, False), (140, False, False), (300, False, False)]:
        if new_frame:
            d.forward.live = object()
        n = len(sent)
        d._map_tick(cleaning, now)
        if len(sent) > n:
            times.append(now)
    assert times == [1, 61, 122, 131]
    assert set(sent) == {b"request_map"}


def test_map_layout_option(tmp_path):
    assert load(write(tmp_path, REQUIRED)).map_layout == ""
    for value in ("A", "B", "C"):
        assert load(write(tmp_path, {**REQUIRED, "map_layout": value})).map_layout == value
    for bad in ("D", "a", 1):
        with pytest.raises(ConfigError):
            load(write(tmp_path, {**REQUIRED, "map_layout": bad}))


def test_map_layout_forces_the_pixel_layout(tls_files, tmp_path):
    save(tmp_path)  # a layout A map; forcing B gives other rooms

    async def go():
        async with ha_ctx(tls_files, tmp_path, map_layout="B", **SHADOW) as (ha, (app, c, aport, bport)):
            await ha.until(lambda: ATTRS in ha.retained)
            assert json.loads(ha.retained[ATTRS])["rooms"] == mapimg.build(make_frame(), "B").rooms
            assert mapimg.build(make_frame(), "B").rooms != mapimg.build(make_frame()).rooms
    run(go())


def test_debug_mapprobe_reads_the_stored_map_only(tls_files, tmp_path):
    from test_cloud_api import app_ctx

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, bport):
            wport = app.web.sockets[0].getsockname()[1]
            status, _, body = await http_request(wport, "GET", "/debug/mapprobe", tls=False)
            assert status == 404
            save(tmp_path)
            status, hdrs, body = await http_request(wport, "GET", "/debug/mapprobe", tls=False)
            text = body.decode()
            assert status == 200 and hdrs["content-type"].startswith("text/plain")
            assert "file: upload /9 JSON" in text and "entries: 1" in text and "layout A" in text
            assert "Zz" not in text  # a custom room name is a tail value: never printed
            status, _, _ = await http_request(wport, "POST", "/debug/mapprobe", tls=False)
            assert status == 405
            status, _, _ = await http_request(wport, "GET", "/api/hassio_ingress/tok/debug/mapprobe", tls=False)
            assert status == 200
            await c.nothing(0.3)  # never a robot call
    run(go())


@pytest.mark.parametrize("map_id", [None, 3])
def test_select_saved_map_before_room_clean(tmp_path, monkeypatch, map_id):
    monkeypatch.setattr(commands, "SELECT_MAP_WAIT", 0.4)

    async def go():
        robot = FakeRobot(tmp_path)
        cmd = commands.Commands(robot, rooms=lambda: {A_ID}, saved_map_id=lambda: map_id)
        try:
            cmd.send_command(json.dumps({"command": "clean_segment", "segments": [A_ID]}).encode())
            await asyncio.sleep(0.15)
            pairs = [(p["siid"], p["aiid"]) for _, p in robot.calls]
            assert pairs == ([(6, 2)] if map_id else [(4, 1)])
            if map_id:
                assert robot.calls[0][1]["in"] == [{"piid": 4, "value": '{"sm":{},"mapid":3}'}]
                await asyncio.sleep(0.6)
                assert [(p["siid"], p["aiid"]) for _, p in robot.calls] == [(6, 2), (4, 1)]
        finally:
            await cmd.stop()
    run(go())
