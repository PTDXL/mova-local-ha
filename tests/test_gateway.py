"""The local Tencent gateway (hub/gateway.py, VIDEO §5.8): configureP2P over MQTT, then signed and encrypted
POSTs to the hub, as captured from the SDK in the emulator (2026-12-11)."""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import shutil
import socket
import subprocess

import pytest

from mova_local import mqtt_codec as m
from mova_local.hub import aes, gateway
from mova_local.hub import mqtt as hubmqtt
from test_hub import hub_files  # noqa: F401 (pytest fixture)
from test_hub import DN, INFO, KEY, PK, make_cfg, packets, psk_client, read_secret, run, start_embedded

SECRET_TEXT = base64.b64encode(KEY).decode()


@pytest.fixture(autouse=True)
def quick_configure(monkeypatch):
    monkeypatch.setattr(hubmqtt, "CONFIGURE_DELAY", 0.4)


async def started(cfg):
    hub = await start_embedded(cfg, read_secret(cfg.device_secret_file), mqtt_host="127.0.0.1")
    assert hub.status.state == "running", hub.status
    return hub


def port(server):
    return server.sockets[0].getsockname()[1]


async def post(hub, path, plain, secret=SECRET_TEXT, method="POST", ts="1796978232", nonce="12345", sig=None):
    """POST like the SDK: AES body, base64, HMAC signature over the request. Returns (status, json body)."""
    body = base64.b64encode(gateway._aes(json.dumps(plain).encode(), secret[:16].encode(), False))
    h = {"Host": "127.0.0.1", "X-TC-Timestamp": ts, "X-TC-Nonce": nonce,
         "X-TC-Client-ID": f"{PK}/{DN}", "X-TC-Request-ID": "ab" * 20}
    msg = "\n".join(["POST", h["Host"], path, "", "HmacSha256", h["X-TC-Timestamp"], h["X-TC-Nonce"],
                     h["X-TC-Client-ID"], h["X-TC-Request-ID"], hashlib.sha256(body).hexdigest()])
    h["X-TC-Signature"] = sig or base64.b64encode(hmac.new(secret.encode(), msg.encode(),
                                                           hashlib.sha256).digest()).decode()
    r, w = await asyncio.open_connection("127.0.0.1", port(hub.gw))
    head = "".join(f"{k}: {v}\r\n" for k, v in h.items()).encode("latin-1")
    w.write(f"{method} {path} HTTP/1.1\r\n".encode() + head + f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
    raw = await asyncio.wait_for(r.read(), 5)
    w.close()
    head, _, rest = raw.partition(b"\r\n\r\n")
    assert b"Content-Length:" in head and b"Connection:" in head  # the SDK rejects a reply without them
    return int(head.split(b" ")[1]), json.loads(rest)


def opened(reply):
    return json.loads(gateway._aes(base64.b64decode(reply["Payload"]), SECRET_TEXT[:16].encode(), True).rstrip(b"\0"))


def test_aes_matches_fips197_and_openssl():
    rk = aes._round_keys(bytes(range(16)))
    ct = aes.encrypt_block(rk, bytes.fromhex("00112233445566778899aabbccddeeff"))
    assert ct.hex() == "69c4e0d86a7b0430d8cdb78070b4c55a" and aes.decrypt_block(rk, ct).hex().startswith("0011")
    key, data = os.urandom(16), os.urandom(160)
    assert aes.cbc(aes.cbc(data, key, gateway.IV), key, gateway.IV, True) == data
    if shutil.which("openssl"):
        ref = subprocess.run(["openssl", "enc", "-aes-128-cbc", "-K", key.hex(), "-iv", gateway.IV.hex(), "-nopad"],
                             input=data, capture_output=True, check=True).stdout
        assert aes.cbc(data, key, gateway.IV) == ref
    with pytest.raises(ValueError):
        aes.cbc(b"short", key, gateway.IV)


def test_gateway_binds_bind_ip_and_tells_the_robot_stun_ips(tmp_path, hub_files):
    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, stun_ips=["192.0.2.5"], bind_ip="127.0.0.1",
                                     gateway="on", gateway_port=0))
        try:
            assert hub.gw.sockets[0].getsockname()[0] == "127.0.0.1"
            assert hub.broker.gateway == {"gatewayhost": "192.0.2.5", "gatewayprotocol": "http"}
            status, reply = await post(hub, "/v1/config/p2p", {"s": "x"})
            assert status == 200 and opened(reply)["Config"]["gatewayhost"] == "192.0.2.5"
        finally:
            await hub.stop()
    run(go())


def test_gateway_answers_ntp_config_and_takes_the_p2p_report(tmp_path, hub_files):
    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0))
        try:
            status, reply = await post(hub, "/v1/ntp", {"s": "d7d96061"})
            assert status == 200 and reply["RequestId"] == "ab" * 20
            ntp = opened(reply)
            assert set(ntp) == {"Time", "NTP1", "NTP2"} and abs(ntp["NTP2"] / 1000 - ntp["Time"]) < 1

            status, reply = await post(hub, "/v1/config/p2p", {"s": "x"})
            assert status == 200 and opened(reply) == {"Config": {"gatewayhost": "127.0.0.1",
                                                                  "gatewayprotocol": "http"}}

            status, reply = await post(hub, "/v1/p2p/report", {"s": "x", "P2PInfo": INFO}, nonce="1")
            assert status == 200 and "Payload" not in reply and hub.broker.xp2p_info == INFO
            await post(hub, "/v1/p2p/report", {"s": "x", "P2PInfo": "-rf; x"}, nonce="2")
            assert hub.broker.xp2p_info == INFO  # a malformed value is never kept (it becomes a puller argument)

            status, reply = await post(hub, "/v1/device/report", {"s": "x"})
            assert status == 200 and reply == {"RequestId": "ab" * 20}
        finally:
            await hub.stop()
    run(go())


def test_a_replayed_report_is_ignored(tmp_path, hub_files):
    other = "XP2P" + base64.b64encode(b"another-session").decode() + "%2.4.72"

    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0))
        try:
            await post(hub, "/v1/p2p/report", {"P2PInfo": INFO}, ts="100", nonce="a")
            await post(hub, "/v1/p2p/report", {"P2PInfo": other}, ts="101", nonce="b")
            assert hub.broker.xp2p_info == other
            await post(hub, "/v1/p2p/report", {"P2PInfo": INFO}, ts="100", nonce="a")  # the old request again
            await post(hub, "/v1/p2p/report", {"P2PInfo": INFO}, ts="101", nonce="b")
            assert hub.broker.xp2p_info == other
            await post(hub, "/v1/p2p/report", {"P2PInfo": INFO}, ts="101", nonce="c")  # same second, new nonce
            assert hub.broker.xp2p_info == INFO
        finally:
            await hub.stop()
    run(go())


def test_gateway_refuses_bad_signatures_a_get_and_other_peers(tmp_path, hub_files):
    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0))
        try:
            wrong = base64.b64encode(b"another-secret-entirely").decode()
            assert (await post(hub, "/v1/ntp", {"s": "x"}, secret=wrong))[0] == 401
            assert (await post(hub, "/v1/ntp", {"s": "x"}, sig="\xff\xfe"))[0] == 401  # no traceback, no 500
            assert (await post(hub, "/v1/ntp", {"s": "x"}, method="GET"))[0] == 405
        finally:
            await hub.stop()
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0, device_ip="192.0.2.7"))
        try:
            assert (await post(hub, "/v1/ntp", {"s": "x"}))[0] == 403
        finally:
            await hub.stop()
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0, device_ip="127.0.0.1"))
        try:
            assert (await post(hub, "/v1/ntp", {"s": "x"}))[0] == 200
        finally:
            await hub.stop()
    run(go())


async def sdk_session(hub):
    """CONNECT and SUBSCRIBE like the SDK; nothing may follow the SUBACK in the same burst (it crashes vm_tx)."""
    r, w = await asyncio.open_connection("127.0.0.1", hub.mqtt.sockets[0].getsockname()[1], ssl=psk_client())
    w.write(m.build_connect(PK + DN, PK + DN, None, 60))
    w.write(m.build_subscribe(1, [(f"$video/down/service/{PK}/{DN}", 1), (f"$sys/operation/result/{PK}/{DN}", 0)]))
    assert [type(p) for p in await packets(r, 2)] == [m.Connack, m.Suback]
    with pytest.raises(TimeoutError):
        await packets(r, 1, timeout=0.2)
    return r, w


async def time_request(r, w):
    """The SDK's time request: returns the packets that follow it (time reply, then configureP2P if any)."""
    w.write(m.build_publish(f"$sys/operation/{PK}/{DN}", b'{"type":"get"}'))
    got = list(await packets(r, 1))
    if len(got) < 2:
        try:
            got += await packets(r, 1, timeout=0.5)
        except TimeoutError:
            pass
    return got


@pytest.mark.parametrize("mode, params", [("on", {"gatewayhost": "127.0.0.1", "gatewayprotocol": "http"}),
                                          ("reset", {}), ("off", None)])
def test_configure_p2p_after_the_time_request_once_per_session(tmp_path, hub_files, mode, params):
    state = tmp_path / "gw_on"
    if mode == "reset":
        state.write_text("on\n")

    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway=mode, gateway_port=0, gateway_state=str(state)))
        try:
            assert (hub.gw is None) == (mode == "off")
            r, w = await sdk_session(hub)
            got = await time_request(r, w)
            assert got[0].topic == f"$sys/operation/result/{PK}/{DN}"
            if params is None:
                assert len(got) == 1
            else:
                assert got[1].topic == f"$video/down/service/{PK}/{DN}"
                assert json.loads(got[1].payload) == {"method": "configureP2P", "clientToken": "mova-local",
                                                      "params": params}
                assert len(await time_request(r, w)) == 1  # once per session: the robot saves it to flash
                w.write(m.build_publish(f"$video/up/service/{PK}/{DN}", json.dumps(
                    {"method": "configureP2PReply", "clientToken": "mova-local", "code": 0}).encode()))
                await asyncio.sleep(0.1)
                assert state.exists() == (mode == "on")  # "on" is remembered, a taken reset forgets it
            w.close()
        finally:
            await hub.stop()
    run(go())



def test_configure_p2p_without_a_time_request(tmp_path, hub_files):
    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0))
        try:
            r, w = await sdk_session(hub)
            got = await packets(r, 1)
            assert got[0].topic == f"$video/down/service/{PK}/{DN}"
            assert json.loads(got[0].payload)["method"] == "configureP2P"
            assert len(await time_request(r, w)) == 1
            w.close()
        finally:
            await hub.stop()
    run(go())


def test_the_log_says_why_no_configure_p2p_went_out(tmp_path, hub_files, caplog):
    """#30 (V50 fw 4.3.9_3463): no configureP2P and no log line saying why. The log now names the SDK's topics,
    with the robot's ids masked (logs go into public issues), and the condition that stopped configureP2P."""
    caplog.set_level(logging.DEBUG, logger="mova_local.hub.mqtt")

    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="on", gateway_port=0))
        try:
            r, w = await asyncio.open_connection("127.0.0.1", hub.mqtt.sockets[0].getsockname()[1], ssl=psk_client())
            w.write(m.build_connect(PK + DN, PK + DN, None, 60))
            w.write(m.build_subscribe(1, [(f"$sys/operation/result/{PK}/{DN}", 0)]))  # no video topic
            assert [type(p) for p in await packets(r, 2)] == [m.Connack, m.Suback]
            assert len(await time_request(r, w)) == 1
            await asyncio.sleep(hubmqtt.CONFIGURE_DELAY + 0.2)
            w.close()
        finally:
            await hub.stop()
    run(go())
    text = caplog.text
    assert "SDK subscribed to $sys/operation/result/<PK>/<DN>" in text
    assert "SDK published on $sys/operation/<PK>/<DN>" in text
    assert "configureP2P not sent (the SDK is not subscribed to its video topic)" in text
    assert PK not in text and DN not in text


def test_off_still_undoes_a_setting_the_robot_holds(tmp_path, hub_files):
    state = tmp_path / "gw_on"
    state.write_text("on\n")

    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="off", gateway_port=0, gateway_state=str(state)))
        try:
            assert hub.gw is None  # "off" opens no port
            r, w = await sdk_session(hub)
            got = await time_request(r, w)
            assert json.loads(got[1].payload)["params"] == {}
            w.write(m.build_publish(f"$video/up/service/{PK}/{DN}", json.dumps(
                {"method": "configureP2PReply", "clientToken": "mova-local", "code": 0}).encode()))
            await asyncio.sleep(0.1)
            assert not state.exists()
            w.close()
        finally:
            await hub.stop()
    run(go())


@pytest.mark.parametrize("mode, sent", [("on", None), ("reset", {})])
def test_a_busy_gateway_port_never_stops_the_hub(tmp_path, hub_files, mode, sent):
    busy = socket.socket()
    busy.bind(("127.0.0.1", 0))
    busy.listen()

    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway=mode, gateway_port=busy.getsockname()[1]))
        try:
            assert hub.gw is None and "gateway" in hub.status.line
            r, w = await sdk_session(hub)
            got = await time_request(r, w)
            # "on" never points the robot at a closed port; a reset needs no port
            assert (json.loads(got[1].payload)["params"] if len(got) > 1 else None) == sent
            w.close()
        finally:
            await hub.stop()
    try:
        run(go())
    finally:
        busy.close()


def test_reset_answers_an_empty_config(tmp_path, hub_files):
    async def go():
        hub = await started(make_cfg(tmp_path, hub_files, gateway="reset", gateway_port=0))
        try:
            status, reply = await post(hub, "/v1/config/p2p", {"s": "x"})
            assert status == 200 and opened(reply) == {"Config": {}}  # observed: the SDK applies it and goes back
        finally:
            await hub.stop()
    run(go())


def test_gateway_option_is_checked(tmp_path, hub_files):
    async def go():
        hub = await start_embedded(make_cfg(tmp_path, hub_files, gateway="yes"), read_secret(hub_files),
                                   mqtt_host="127.0.0.1")
        assert hub.status.state == "failed" and "gateway" in hub.status.line
    run(go())
