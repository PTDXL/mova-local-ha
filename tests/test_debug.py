"""Slice 11: guarded debug command POST /api/command (RULES §4, R1-R4, R12)."""
import asyncio
import base64
import inspect
import json

import pytest
from conftest import DID, http_request
from test_cloud_api import app_ctx, ctrl, reply, run

from mova_local import guard, web

LIC = {"vendor": "tx", "productKey": "PK0placeholder", "deviceName": "DN0placeholder",
       "deviceSecret": base64.b64encode(b"not-a-real-secret").decode()}  # built by code (PLAN §3 R6)


def upload(name):
    return {"action": {"siid": 4, "aiid": 6, "in": [{"piid": 10, "value": json.dumps(
        {"name": name, "object": "aiimg_1.jpg", "pwd": ""})}]}}


async def debug(app, body, target="/api/command", method="POST"):
    port = app.web.sockets[0].getsockname()[1]
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    status, _, data = await http_request(port, method, target, raw, {"Content-Type": "application/json"}, tls=False)
    return status, json.loads(data)


async def answered(app, c, body, result, target="/api/command"):
    """Send a debug command, check what reached the robot, answer it, return (status, response, robot command)."""
    task = asyncio.create_task(debug(app, body, target))
    cmd = await ctrl(c)
    await reply(c, cmd["id"], result)
    return (*await task, cmd)


@pytest.fixture(autouse=True)
def loopback_as_ingress(monkeypatch):
    """The debug endpoint is ingress-only (PHASE2 C3); the test client can only come from loopback, so it stands in
    for the ingress proxy here. test_web.py checks that real loopback is refused."""
    monkeypatch.setattr(web, "INGRESS_PEERS", {"172.30.32.2", "127.0.0.1"})


@pytest.fixture
def checks(monkeypatch):
    """Every guard.check call, with its origin: proof the endpoint cannot reach the robot around the guard."""
    seen = []
    real = guard.Guard.check

    def spy(self, method, params, origin):
        seen.append((method, origin))
        return real(self, method, params, origin)
    monkeypatch.setattr(guard.Guard, "check", spy)
    return seen


def stored_backup(tmp_path):
    """The debug licence push needs a stored backup (guard, audit 05/12)."""
    d = tmp_path / "secrets"
    d.mkdir(exist_ok=True)
    (d / "licence_backup.json").write_text(json.dumps({"vendor": "ali", "licence": "placeholder"}))


def test_every_allowed_method_goes_through_the_guard(tls_files, tmp_path, checks):
    stored_backup(tmp_path)

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, body, cmd = await answered(app, c, {"action": {"siid": 7, "aiid": 1, "in": []}}, {"code": 0, "out": []})
            assert (status, body) == (200, {"ok": True, "result": {"code": 0, "out": []}})
            assert cmd["method"] == "action" and cmd["params"] == {"did": DID, "siid": 7, "aiid": 1, "in": []}

            items = [{"did": DID, "siid": 3, "piid": 1, "value": 80, "code": 0}]
            for body_in in ({"get": {"siid": 3, "piid": 1}}, {"get": [{"siid": 3, "piid": 1}]},
                            {"method": "get_properties", "params": [{"siid": 3, "piid": 1}]}):
                status, body, cmd = await answered(app, c, body_in, items)
                assert status == 200 and body["result"] == items
                assert cmd["method"] == "get_properties" and cmd["params"] == [{"did": DID, "siid": 3, "piid": 1}]

            for body_in in ({"set": {"siid": 4, "piid": 4, "value": 2}},
                            {"method": "set_properties", "params": [{"siid": 4, "piid": 4, "value": 2}]}):
                status, body, cmd = await answered(app, c, body_in, [{"siid": 4, "piid": 4, "code": 0}])
                assert status == 200 and body["ok"] is True
                assert cmd["method"] == "set_properties" and cmd["params"] == [{"did": DID, "siid": 4, "piid": 4, "value": 2}]

            status, body, cmd = await answered(app, c, {"method": "wifi.info", "params": {}}, {"ssid": "x"})
            assert (status, body["result"]) == (200, {"ssid": "x"}) and cmd["params"] == {}  # no code: success

            status, body, cmd = await answered(app, c, {"method": "vendor_lic", "params": LIC}, {"code": 0})
            assert status == 200 and cmd["method"] == "vendor_lic" and cmd["params"] == LIC  # debug origin only (R4)

            status, body, cmd = await answered(app, c, upload("/data/record/ai_image/1.jpg"), {"code": 0, "out": []})
            assert status == 200 and json.loads(cmd["params"]["in"][0]["value"])["name"] == "/data/record/ai_image/1.jpg"
            assert (tmp_path / "ai_image_requests.txt").read_text().splitlines() == ["/data/record/ai_image/1.jpg"]

            await c.nothing()
            assert len(checks) == 9 and {o for _, o in checks} == {guard.DEBUG}
    run(go())


@pytest.mark.parametrize("body, rule", [
    ({"method": "miIO.restore", "params": {}}, "R1"),
    ({"method": "miIO.restore", "params": []}, "R1"),
    ({"method": "factory_reset", "params": []}, "R1"),
    ({"set": {"siid": 99, "piid": 8, "value": '{"bittest":[19,0]}'}}, "R12"),
    ({"set": [{"siid": 4, "piid": 4, "value": 1}, {"siid": 99, "piid": 8, "value": "x"}]}, "R12"),
    ({"method": "set_properties", "params": [{"siid": 99, "piid": 8, "value": "x"}]}, "R12"),
    ({"set": {"siid": 99, "piid": 35, "value": 1}}, "R12"),  # mop test status, same factory service
    ({"action": {"siid": 99, "aiid": 2, "in": []}}, "R12"),
    (upload("/data/config/x"), "R2"),
    (upload("/tmp/x"), "R2"),
    (upload("/data/log/ai_record/clip.h264"), "R2"),  # never issued, and issue() is internal-only
    ({"method": "vendor_lic", "params": {**LIC, "deviceSecret": ""}}, "R4"),
    ({"method": "vendor_lic", "params": {**LIC, "productKey": ""}}, "R4"),
    ({"method": "vendor_lic", "params": {k: v for k, v in LIC.items() if k != "deviceName"}}, "R4"),
    ({"method": "vendor_lic", "params": {**LIC, "vendor": "ali"}}, "R4"),
    ({"action": {"siid": "7", "aiid": 1}}, "R2"),
    ({"method": "get_properties", "params": {"siid": 3, "piid": 1}}, "R1"),
    ({"get": [{"siid": 3, "piid": 1, "value": 1}]}, "R1"),
])
def test_denied_never_reaches_the_robot(tls_files, tmp_path, checks, body, rule):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, resp = await debug(app, body)
            assert status == 403 and resp["ok"] is False and resp["error"].startswith(rule)
            await c.nothing()  # zero bytes reached the robot
            assert checks and checks[-1][1] == guard.DEBUG
            # positive control: the same endpoint does reach the robot
            status, resp, _ = await answered(app, c, {"action": {"siid": 7, "aiid": 1}}, {"code": 0})
            assert status == 200
    run(go())


def test_second_upload_of_a_path_is_denied(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, _, _ = await answered(app, c, upload("/data/record/ai_image/2.jpg"), {"code": 0})
            assert status == 200
            status, resp = await debug(app, upload("/data/record/ai_image/2.jpg"))
            assert status == 403 and resp["error"].startswith("R3")
            await c.nothing()
    run(go())


def test_non_zero_robot_code_is_a_failure(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, body, _ = await answered(app, c, {"action": {"siid": 7, "aiid": 1}}, {"code": -1, "out": []})
            assert status == 502 and body["ok"] is False and body["result"] == {"code": -1, "out": []}
            items = [{"siid": 3, "piid": 1, "value": 1, "code": 0}, {"siid": 4, "piid": 7, "code": -4}]
            status, body, _ = await answered(app, c, {"get": [{"siid": 3, "piid": 1}, {"siid": 4, "piid": 7}]}, items)
            assert status == 502 and body["ok"] is False
            task = asyncio.create_task(debug(app, {"action": {"siid": 7, "aiid": 1}}))
            cmd = await ctrl(c)
            await c.publish(f"/recv/{DID}/x/m/eu/", json.dumps({"id": cmd["id"], "data": {"error": "boom"}}).encode())
            status, body = await task
            assert status == 502 and body["ok"] is False
    run(go())


def test_no_reply_and_offline_are_failures(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(web, "COMMAND_TIMEOUT", 0.1)
    stored_backup(tmp_path)

    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, body = await debug(app, {"method": "vendor_lic", "params": LIC})
            assert status == 504 and body["ok"] is False
            await ctrl(c)  # it was sent; vendor_lic gets no reply (PROTOCOL §4.3)
            c.close()
            await asyncio.sleep(0.1)
            status, body = await debug(app, {"action": {"siid": 7, "aiid": 1}})
            assert status == 503 and body == {"ok": False, "error": "robot offline"}
    run(go())


@pytest.mark.parametrize("body", [
    {}, {"action": [7, 1]}, {"action": "7/1"}, {"get": 5}, {"set": "x"}, {"method": "action"},
    {"params": {}}, {"action": {"siid": 7, "aiid": 1}, "get": [{"siid": 3, "piid": 1}]},
    {"method": "action", "params": {}, "extra": 1}, b"not json", b"[1, 2]",
])
def test_malformed_body_is_400(tls_files, tmp_path, body):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, resp = await debug(app, body)
            assert status == 400 and resp["ok"] is False
            await c.nothing()
    run(go())


def test_routes_methods_and_ingress(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            status, resp = await debug(app, b"", method="GET")
            assert status == 405
            status, resp, _ = await answered(app, c, {"action": {"siid": 7, "aiid": 1}}, {"code": 0},
                                             target="/api/hassio_ingress/tok123/api/command")
            assert status == 200 and resp["ok"] is True
            status, resp = await debug(app, b"", target="/api/state", method="GET")
            assert status == 200 and resp["online"] is True
    run(go())


def test_web_module_cannot_publish_by_itself():
    src = inspect.getsource(web)
    assert "send_to_robot" not in src and "Broker" not in src and "INTERNAL" not in src and "RELAY" not in src
    assert inspect.signature(web.serve).parameters.keys() == {"host", "port", "state", "command", "camera", "extras",
                                                                  "say", "saved_map_file", "ctx", "device_ip"}
    # provider routes get the opaque ctx; web.py itself never builds one (no robot.call, no origin here)
    assert "Context(" not in src and "robot.call(" not in src and ".call(" not in src
    # /debug/mapprobe gets a file path getter only and hands the path to the read-only probe
    assert src.count("saved_map_file()") == 1 and src.count("mapprobe.probe") == 1
    # the camera gets only the HTTP method, the name under /api/live/ and the client watch (Request.gone), never
    # params for the robot
    assert src.count("camera.") == 1 and "camera.handle(req.method, path[len(LIVE):], req.gone)" in src
    # extras get only the name under /api/extras/ and the gated JSON object (EXTRAS §2.1)
    assert src.count("extras.") == 1 and "extras.handle(path[len(EXTRAS):], body)" in src
    # say gets only the gated JSON object of /api/say, /api/assistant, /api/talk and /api/listen (EXTRAS §6.4, §6.5, §6.8)
    assert src.count("say.") == 4 and all(f"_gated(req, say.{name})" in src
                                          for name in ("handle", "assistant", "talk", "listen"))


def test_command_needs_json_content_type(tls_files, tmp_path, checks):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            port = app.web.sockets[0].getsockname()[1]
            raw = json.dumps({"action": {"siid": 7, "aiid": 1}}).encode()
            for hdrs in ({}, {"Content-Type": "text/plain"}, {"Content-Type": "application/x-www-form-urlencoded"}):
                status, _, _ = await http_request(port, "POST", "/api/command", raw, hdrs, tls=False)
                assert status == 415
            await c.nothing()
            assert not checks  # refused before the guard, nothing published
            status, _, _ = await answered(app, c, {"action": {"siid": 7, "aiid": 1}}, {"code": 0})
            assert status == 200  # positive control
    run(go())


def test_command_refuses_other_peers(tls_files, tmp_path, checks, monkeypatch):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            monkeypatch.setattr(web, "INGRESS_PEERS", {"172.30.32.2"})  # the real value: loopback is not ingress
            status, resp = await debug(app, {"action": {"siid": 7, "aiid": 1}})
            assert status == 403 and "ingress" in resp["error"]
            await c.nothing()
            assert not checks
            monkeypatch.setattr(web, "INGRESS_PEERS", {"127.0.0.1"})
            status, _, _ = await answered(app, c, {"action": {"siid": 7, "aiid": 1}}, {"code": 0})
            assert status == 200
    run(go())
