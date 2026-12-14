"""Pre-flight checks (PHASE2 §D5). Every check has a positive control here: a listener we start, a resolver we
run on loopback, a key that does not match, so a "pass" is shown able to fail.

Only loopback sockets; addresses outside loopback are RFC 5737 placeholders. Keys are made at test time.
"""
import asyncio
import errno
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import types

import pytest

from mova_local import preflight as pf

EXPECTED = "192.0.2.10"  # placeholder <HA_IP>
NAME = "mqtt.example.test"


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def dumped(results):
    """The page serves this; it must be JSON and carry no file content."""
    if isinstance(results, pf.Result):
        results = [results]
    return json.dumps([r.as_dict() for r in results])


# ---------------------------------------------------------------- result type

def test_result_shape():
    r = pf.Result("x", True, "ok", "fine", {"a": 1})
    assert r.as_dict() == {"id": "x", "ok": True, "outcome": "ok", "message": "fine", "detail": {"a": 1}}


# ---------------------------------------------------------------- python and psk

def test_python_and_psk_pass():
    r = run(pf.check_python(True, version=(3, 13, 0), psk_api=True))
    assert (r.id, r.ok, r.outcome) == ("python_psk", True, "ok")


@pytest.mark.parametrize("args,outcome", [
    (dict(self_test=True, version=(3, 12, 9), psk_api=True), "python_too_old"),
    (dict(self_test=True, version=(3, 13, 0), psk_api=False), "no_psk_api"),
    (dict(self_test=False, version=(3, 13, 0), psk_api=True), "self_test_failed"),
    (dict(self_test=None, version=(3, 13, 0), psk_api=True), "self_test_not_run"),
])
def test_python_and_psk_fail(args, outcome):
    r = run(pf.check_python(**args))
    assert (r.ok, r.outcome) == (False, outcome)
    assert "real-time video unavailable" in r.message


# ---------------------------------------------------------------- ports

def _free_port(kind):
    with socket.socket(socket.AF_INET, kind) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_ports_free_pass():
    tcp, udp = _free_port(socket.SOCK_STREAM), _free_port(socket.SOCK_DGRAM)
    res = run(pf.check_ports([(tcp, "tcp", "127.0.0.1"), (udp, "udp", "127.0.0.1")]))
    assert [(r.id, r.ok, r.outcome) for r in res] == [(f"port:{tcp}/tcp", True, "ok"), (f"port:{udp}/udp", True, "ok")]


def test_port_taken_by_tcp_listener():
    async def go():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)  # same options as a real listener
        port = server.sockets[0].getsockname()[1]
        try:
            return port, await pf.check_ports([(port, "tcp", "127.0.0.1")])
        finally:
            server.close()
            await server.wait_closed()
    port, (r,) = run(go())
    assert (r.id, r.ok, r.outcome) == (f"port:{port}/tcp", False, "in_use")
    assert r.detail["port"] == port and str(port) in r.message


def test_port_taken_by_udp_socket():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        (r,) = run(pf.check_ports([(port, "udp", "127.0.0.1")]))
    assert (r.ok, r.outcome) == (False, "in_use")


def test_port_bind_address_not_local():
    (r,) = run(pf.check_ports([(_free_port(socket.SOCK_STREAM), "tcp", "192.0.2.1")]))
    assert (r.ok, r.outcome) == (False, "address_not_local")


def _bind_raises(monkeypatch, err):
    """8883 and 53 are never really bound in a test: the bind is made to fail with the errno the OS would give."""
    def bind(self, addr):
        raise OSError(err, "placeholder")
    monkeypatch.setattr(pf.socket.socket, "bind", bind)


def test_port_8883_taken_shows_c4_recipe(monkeypatch):
    _bind_raises(monkeypatch, errno.EADDRINUSE)
    (r,) = run(pf.check_ports([(8883, "tcp", "")]))
    assert (r.ok, r.outcome) == (False, "in_use")
    assert "hub_passthrough" in r.message


def test_port_permission_denied(monkeypatch):
    _bind_raises(monkeypatch, errno.EACCES)
    (r,) = run(pf.check_ports([(53, "udp", "")]))
    assert (r.ok, r.outcome) == (False, "permission_denied")
    assert "hub_passthrough" not in r.message


def test_default_ports_follow_options():
    base = pf.default_ports("192.0.2.10")
    assert [(p, t) for p, t, _ in base] == [(19974, "tcp"), (19980, "tcp"), (8099, "tcp")]
    full = pf.default_ports("192.0.2.10", hub=True, dns=True)
    assert [(p, t) for p, t, _ in full] == [(19974, "tcp"), (19980, "tcp"), (8099, "tcp"), (8883, "tcp"),
                                            (20002, "udp"), (18080, "tcp"), (53, "udp")]
    assert dict(((p, t), h) for p, t, h in full)[(53, "udp")] == "192.0.2.10"
    assert dict(((p, t), h) for p, t, h in full)[(18080, "tcp")] == "127.0.0.1"


# ---------------------------------------------------------------- advertise_host

def test_is_local():
    assert pf.is_local("127.0.0.1") is True
    assert pf.is_local("192.0.2.1") is False  # positive control: RFC 5737, never ours


@pytest.mark.parametrize("host,outcome", [
    ("", "unset"), ("not-an-ip", "invalid"), ("0.0.0.0", "invalid"), ("224.0.0.1", "invalid"),
    ("255.255.255.255", "invalid"), ("127.0.0.1", "loopback"), ("192.0.2.1", "not_local"),
])
def test_advertise_host_fail(host, outcome):
    r = run(pf.check_advertise_host(host))
    assert (r.id, r.ok, r.outcome) == ("advertise_host", False, outcome)


def test_advertise_host_forwarded_passes_with_bind_host():
    r = run(pf.check_advertise_host("192.0.2.1", bind_host="0.0.0.0"))
    assert (r.ok, r.outcome) == (True, "ok") and "0.0.0.0" in r.message


def test_advertise_host_forwarded_fails_with_a_foreign_bind_host_or_the_hub():
    r = run(pf.check_advertise_host("192.0.2.1", bind_host="198.51.100.7"))
    assert (r.ok, r.outcome) == (False, "bind_not_local")
    r = run(pf.check_advertise_host("192.0.2.1", bind_host="0.0.0.0", hub=True))
    assert (r.ok, r.outcome) == (False, "hub_needs_local") and "STUN" in r.message
    assert "bind_host" in r.message


def test_advertise_host_forwarded_passes_with_the_hub_on_a_local_bind_host():
    r = run(pf.check_advertise_host("192.0.2.1", bind_host="127.0.0.1", hub=True))
    assert (r.ok, r.outcome) == (True, "ok")


@pytest.mark.parametrize("bind_host,outcome", [
    ("", "ok"), ("0.0.0.0", "ok"), ("192.0.2.1", "ok"), ("192.0.2.2", "bind_differs"), ("198.51.100.7", "bind_not_local"),
])
@pytest.mark.parametrize("hub", [False, True])
def test_local_advertise_host_with_bind_host(monkeypatch, bind_host, outcome, hub):
    monkeypatch.setattr(pf, "is_local", lambda ip: ip.startswith("192.0.2."))
    r = run(pf.check_advertise_host("192.0.2.1", bind_host=bind_host, hub=hub))
    assert (r.ok, r.outcome) == (outcome == "ok", outcome)


def test_advertise_host_unset_suggests_discovered(monkeypatch):
    monkeypatch.setattr(pf, "discover_advertise_host", lambda: "192.0.2.10")
    r = run(pf.check_advertise_host(""))
    assert r.detail["suggested"] == "192.0.2.10"


def test_advertise_host_pass_on_discovered_address():
    host = pf.discover_advertise_host()
    if host is None or host.startswith("127."):
        pytest.skip("no non-loopback IPv4 default route on this machine")
    r = run(pf.check_advertise_host(host))
    assert (r.ok, r.outcome) == (True, "ok")


def test_discover_uses_routing_probe():
    assert pf.discover_advertise_host(probe="127.0.0.1") == "127.0.0.1"
    found = pf.discover_advertise_host()
    assert found is None or pf.is_local(found)


def test_default_gateway_from_route_table(tmp_path):
    head = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    link = "eth0\t000200C0\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"  # 192.0.2.0/24, no gateway
    default = "eth0\t00000000\t010200C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"  # via 192.0.2.1
    table = tmp_path / "route"
    table.write_text(head + link + default)
    assert pf.default_gateway(str(table)) == "192.0.2.1"
    table.write_text(head + link)
    assert pf.default_gateway(str(table)) is None
    assert pf.default_gateway(str(tmp_path / "missing")) is None


# ---------------------------------------------------------------- DNS

def test_query_packet():
    q = pf.build_query("a.example.test", 0x1234)
    assert q == (struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"\x01a\x07example\x04test\x00"
                 + struct.pack(">HH", 1, 1))
    for bad in ("", "a..b", "x" * 64 + ".test", "é.test", ("a." * 130) + "test"):
        with pytest.raises(ValueError):
            pf.build_query(bad, 1)


class FakeResolver(asyncio.DatagramProtocol):
    """modes: answer (CNAME then A, compressed names), nxdomain, refused, silent, garbage, empty, wrong_id."""

    def __init__(self, modes, answer=EXPECTED):
        self.modes, self.answer = modes, answer

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        qid, rest = data[:2], data[12:]
        end = rest.index(b"\x00") + 5
        question = rest[:end]
        name = rest[:end - 4]  # with its terminating zero
        labels, i = [], 0
        while name[i]:
            labels.append(name[i + 1:i + 1 + name[i]].decode())
            i += 1 + name[i]
        mode = self.modes.get(".".join(labels), "answer")
        if mode == "silent":
            return
        if mode == "garbage":
            self.transport.sendto(qid + b"\x81", addr)
            return
        if mode == "wrong_id":  # a reply that is not ours, then the real one
            other = bytes([qid[0] ^ 0xFF, qid[1]])
            self.transport.sendto(self._reply(other, question, 0, [_a("198.51.100.66")]), addr)
            mode = "answer"
        rcode = {"nxdomain": 3, "refused": 5}.get(mode, 0)
        records = [] if mode in ("nxdomain", "refused", "empty") else [
            b"\xc0\x0c" + struct.pack(">HHIH", 5, 1, 60, 4) + b"\x01b\xc0\x0e",  # CNAME b.<rest of qname>
            _a(self.answer)]
        self.transport.sendto(self._reply(qid, question, rcode, records), addr)

    @staticmethod
    def _reply(qid, question, rcode, records):
        return qid + struct.pack(">HHHHH", 0x8180 | rcode, 1, len(records), 0, 0) + question + b"".join(records)


def _a(ip):
    return b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(ip)


async def _with_resolver(modes, fn, answer=EXPECTED):
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(lambda: FakeResolver(modes, answer),
                                                       local_addr=("127.0.0.1", 0))
    try:
        return await fn(transport.get_extra_info("sockname")[1])
    finally:
        transport.close()


def _dns(modes, names, answer=EXPECTED, expected=EXPECTED):
    return run(_with_resolver(modes, lambda port: pf.check_dns("127.0.0.1", names, expected, port=port,
                                                               timeout=0.3), answer))


def test_dns_pass():
    (r,) = _dns({}, [NAME])
    assert (r.id, r.ok, r.outcome) == (f"dns:{NAME}", True, "ok")
    assert r.detail["answers"] == [EXPECTED]


def test_dns_wrong_answer():
    (r,) = _dns({}, [NAME], answer="198.51.100.7")
    assert (r.ok, r.outcome) == (False, "wrong_answer")
    assert r.detail["answers"] == ["198.51.100.7"] and r.detail["expected"] == EXPECTED


def test_dns_override_expects_its_own_answer():
    other = "198.51.100.5"
    (r,) = run(_with_resolver({}, lambda port: pf.check_dns("127.0.0.1", [NAME], EXPECTED, port=port, timeout=0.3,
                                                             overrides={NAME: other}), other))
    assert (r.ok, r.detail["expected"]) == (True, other)


@pytest.mark.parametrize("mode,outcome", [
    ("nxdomain", "nxdomain"), ("silent", "timeout"), ("garbage", "bad_reply"), ("refused", "server_error"),
    ("empty", "wrong_answer"),
])
def test_dns_failures_told_apart(mode, outcome):
    (r,) = _dns({NAME: mode}, [NAME])
    assert (r.ok, r.outcome) == (False, outcome)
    assert NAME in r.message


def test_dns_ignores_reply_with_another_id():
    (r,) = _dns({NAME: "wrong_id"}, [NAME])
    assert (r.ok, r.outcome, r.detail["answers"]) == (True, "ok", [EXPECTED])


def test_dns_one_result_per_name():
    res = _dns({"b.example.test": "nxdomain"}, ["a.example.test", "b.example.test"])
    assert [(r.id, r.outcome) for r in res] == [("dns:a.example.test", "ok"), ("dns:b.example.test", "nxdomain")]


def test_dns_unreachable_resolver():
    port = _free_port(socket.SOCK_DGRAM)  # nothing listens: the host answers port unreachable
    (r,) = run(pf.check_dns("127.0.0.1", [NAME], EXPECTED, port=port, timeout=0.3))
    assert (r.ok, r.outcome) == (False, "unreachable")


def test_dns_invalid_name_and_no_resolver():
    (r,) = run(pf.check_dns("127.0.0.1", ["a..b"], EXPECTED, port=9, timeout=0.3))
    assert r.outcome == "invalid_name"
    (r,) = run(pf.check_dns(None, [NAME], EXPECTED))
    assert (r.id, r.ok, r.outcome) == ("dns", False, "no_resolver")
    (r,) = run(pf.check_dns("resolver.example.test", [NAME], EXPECTED))
    assert r.outcome == "no_resolver"


# ---------------------------------------------------------------- certificate

@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl CLI not available to make throwaway test keys")
    d = tmp_path_factory.mktemp("pf-tls")
    p = {k: d / f"{k}.pem" for k in ("cert", "key", "other_key", "enc_key", "junk")}
    ec = ["-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1"]
    subprocess.run([openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-keyout", str(p["key"]), "-out", str(p["cert"]), "-days", "2", "-subj", "/CN=test-only",
                    "-addext", "basicConstraints=critical,CA:FALSE"], check=True, capture_output=True)
    subprocess.run([openssl, "genpkey", *ec, "-out", str(p["other_key"])], check=True, capture_output=True)
    subprocess.run([openssl, "genpkey", *ec, "-aes256", "-pass", "pass:placeholder", "-out", str(p["enc_key"])],
                   check=True, capture_output=True)
    p["junk"].write_text("SECRET-MARKER-LINE not a pem\n")
    return {k: str(v) for k, v in p.items()}


def _content_absent(r, caplog, *paths):
    text = dumped(r) + caplog.text
    for path in paths:
        for line in open(path).read().splitlines():
            if len(line) > 8 and "-----" not in line:
                assert line not in text


def test_certificate_pass(keys, caplog):
    r = run(pf.check_certificate(keys["cert"], keys["key"]))
    assert (r.id, r.ok, r.outcome) == ("certificate", True, "ok")
    assert 0 <= r.detail["days_left"] <= 2 and r.detail["not_after"].endswith("Z")
    _content_absent(r, caplog, keys["cert"], keys["key"])


def test_certificate_from_conftest_pair(tls_files):
    assert run(pf.check_certificate(*tls_files)).ok is True


@pytest.mark.parametrize("cert,key,outcome", [
    ("cert", "other_key", "key_mismatch"),
    ("cert", "enc_key", "key_encrypted"),
    ("cert", "junk", "key_invalid"),
    ("cert", "cert", "key_invalid"),
    ("junk", "key", "cert_invalid"),
    ("key", "key", "cert_invalid"),
])
def test_certificate_failures(keys, caplog, cert, key, outcome):
    r = run(pf.check_certificate(keys[cert], keys[key]))
    assert (r.ok, r.outcome) == (False, outcome)
    _content_absent(r, caplog, keys[cert], keys[key])


def test_certificate_missing(keys, tmp_path):
    assert run(pf.check_certificate("", keys["key"])).outcome == "not_set"
    r = run(pf.check_certificate(keys["cert"], str(tmp_path / "nope.pem")))
    assert (r.outcome, r.detail["file"]) == ("not_found", "key")


def test_certificate_unreadable(keys, tmp_path):

    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    locked = tmp_path / "locked.pem"
    locked.write_bytes(open(keys["key"], "rb").read())
    locked.chmod(0)
    r = run(pf.check_certificate(keys["cert"], str(locked)))
    assert (r.outcome, r.detail["file"]) == ("unreadable", "key")


def test_certificate_expiry(keys):
    far = 4_000_000_000  # 2096
    r = run(pf.check_certificate(keys["cert"], keys["key"], now=far))
    assert (r.ok, r.outcome) == (False, "expired")
    r = run(pf.check_certificate(keys["cert"], keys["key"], now=0))
    assert (r.ok, r.outcome) == (False, "not_yet_valid")


def test_certificate_ssl_error_text_never_used(keys, monkeypatch):
    """Even if OpenSSL put text in its message, only the reason code may reach the result."""
    def boom(self, *a, **k):
        raise ssl.SSLError(1, "SECRET-MARKER-LINE")
    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", boom)
    r = run(pf.check_certificate(keys["cert"], keys["key"]))
    assert r.outcome == "key_invalid" and "SECRET-MARKER-LINE" not in dumped(r)


# ---------------------------------------------------------------- robot reachable

def _stats(accepted=0, failed=0, connected=False):
    return types.SimpleNamespace(tcp_accepted=accepted, tls_failed=failed, robot_connected=connected)


@pytest.mark.parametrize("stats,ok,outcome", [
    (_stats(1, 0, True), True, "connected"),
    (_stats(0, 0, False), False, "no_connection"),
    (_stats(3, 3, False), False, "tls_refused"),
    (_stats(2, 0, False), False, "no_connect_packet"),
    (None, False, "broker_not_running"),
])
def test_robot(stats, ok, outcome):
    r = run(pf.check_robot(stats))
    assert (r.id, r.ok, r.outcome) == ("robot", ok, outcome)


def test_robot_watch_sees_late_connect():
    stats = _stats()

    async def go():
        async def later():
            await asyncio.sleep(0.1)
            stats.tcp_accepted, stats.robot_connected = 1, True
        task = asyncio.create_task(later())
        r = await pf.check_robot(stats, wait=2, poll=0.02)
        await task
        return r
    assert run(go()).outcome == "connected"
    assert run(pf.check_robot(_stats(), wait=0.1, poll=0.02)).outcome == "no_connection"


# ---------------------------------------------------------------- HA MQTT

def _raises(exc):
    async def probe():
        raise exc
    return probe


def _returns(code):
    async def probe():
        return code
    return probe


async def _never():
    await asyncio.sleep(60)


@pytest.mark.parametrize("probe,ok,outcome", [
    (_returns(0), True, "ok"),
    (_returns(5), False, "refused"),
    (_raises(socket.gaierror(8, "x")), False, "not_found"),
    (_raises(ConnectionRefusedError()), False, "no_listener"),
    (_never, False, "timeout"),
    (_raises(OSError(65, "x")), False, "network_error"),
    (None, False, "not_configured"),
])
def test_ha_mqtt(probe, ok, outcome):
    r = run(pf.check_ha_mqtt(probe, timeout=0.2))
    assert (r.id, r.ok, r.outcome) == ("ha_mqtt", ok, outcome)


def test_ha_mqtt_against_a_listener():
    """Positive control with a real socket: a probe that connects gets through, the same probe after the listener
    is gone reports no_listener."""
    async def go():
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def probe():
            _, w = await asyncio.open_connection("127.0.0.1", port)
            w.close()
            return 0
        first = await pf.check_ha_mqtt(probe, timeout=1)
        server.close()
        await server.wait_closed()
        return first, await pf.check_ha_mqtt(probe, timeout=1)
    first, second = run(go())
    assert (first.outcome, second.outcome) == ("ok", "no_listener")


# ---------------------------------------------------------------- entity ids

def _owner(value):
    async def owner():
        return value
    return owner


def test_entity_ids():
    assert run(pf.check_entity_ids(_owner(None))).outcome == "ok"
    r = run(pf.check_entity_ids(_owner("dreame_vacuum")))
    assert (r.id, r.ok, r.outcome, r.detail["holder"]) == ("entity_ids", False, "held", "dreame_vacuum")
    assert "dreame_vacuum" in r.message
    r = run(pf.check_entity_ids(_raises(PermissionError("auth")), timeout=0.2))
    assert (r.ok, r.outcome, r.detail["error"]) == (False, "check_failed", "PermissionError")
    assert run(pf.check_entity_ids(_never, timeout=0.2)).outcome == "check_failed"
    assert run(pf.check_entity_ids(None)).outcome == "check_failed"


# ---------------------------------------------------------------- video

def _hub(connect_age=5.0, xp2p_age=10.0, frame=b"FLV\x01", self_test=True):
    async def pull_frame():
        if isinstance(frame, BaseException):
            raise frame
        if frame == "never":
            await asyncio.sleep(60)
        return frame
    return types.SimpleNamespace(connect_age=connect_age, xp2p_age=xp2p_age, pull_frame=pull_frame,
                                 psk_self_test=self_test)


@pytest.mark.parametrize("hub,ok,outcome", [
    (_hub(), True, "ok"),
    (_hub(connect_age=None), False, "no_sdk_connect"),
    (_hub(xp2p_age=None), False, "no_xp2p_info"),
    (_hub(xp2p_age=6 * 3600.0), True, "ok"),  # live 06/12: one report per session, video still plays hours later
    (_hub(frame=b""), False, "no_frame"),
    (_hub(frame=OSError("x")), False, "no_frame"),
    (_hub(frame="never"), False, "no_frame"),
])
def test_video(hub, ok, outcome):
    r = run(pf.check_video(hub, frame_timeout=0.2))
    assert (r.id, r.ok, r.outcome) == ("video", ok, outcome)


# ---------------------------------------------------------------- run_all

def _ctx(**kw):
    base = dict(advertise_host="127.0.0.1", ports=[], resolver=None, dns_names=[], cert_file="", key_file="",
                broker_stats=None, mqtt_probe=None, entity_owner=None, hub=None)
    base.update(kw)
    return pf.Context(**base)


def test_run_all_hub_off_leaves_hub_checks_out():
    res = run(pf.run_all(_ctx()))
    ids = [r.id for r in res]
    assert ids == ["advertise_host", "certificate", "robot", "ha_mqtt", "entity_ids"]
    json.dumps([r.as_dict() for r in res])


def test_run_all_with_everything(keys, monkeypatch):
    port = _free_port(socket.SOCK_STREAM)

    async def go():
        return await _with_resolver({}, lambda dns_port: pf.run_all(_ctx(
            ports=[(port, "tcp", "127.0.0.1")], resolver="127.0.0.1", dns_port=dns_port, dns_timeout=0.3,
            dns_names=[NAME], expected_ip=EXPECTED, cert_file=keys["cert"], key_file=keys["key"],
            broker_stats=_stats(1, 0, True), mqtt_probe=_returns(0), entity_owner=_owner(None), hub=_hub())))
    res = run(go())
    by = {r.id: r for r in res}
    assert list(by) == ["python_psk", f"port:{port}/tcp", "advertise_host", f"dns:{NAME}", "certificate", "robot",
                        "ha_mqtt", "entity_ids", "video"]
    expect_python = pf.PYTHON_OK
    assert by["python_psk"].ok is expect_python
    assert all(r.ok for k, r in by.items() if k not in ("python_psk", "advertise_host"))
    assert by["advertise_host"].outcome == "loopback"


def test_run_all_never_raises(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("SECRET-MARKER-LINE")
    monkeypatch.setattr(pf, "check_robot", boom)
    res = run(pf.run_all(_ctx()))
    r = next(r for r in res if r.id == "robot")
    assert (r.ok, r.outcome, r.detail) == (False, "internal_error", {"error": "RuntimeError"})
    assert "SECRET-MARKER-LINE" not in dumped(res)


def test_run_all_resolver_defaults_to_gateway(monkeypatch):
    seen = {}

    async def fake_dns(resolver, names, expected, port=53, timeout=2.0, overrides=None):
        seen["resolver"], seen["expected"] = resolver, expected
        return []
    monkeypatch.setattr(pf, "default_gateway", lambda: "192.0.2.1")
    monkeypatch.setattr(pf, "check_dns", fake_dns)
    run(pf.run_all(_ctx(dns_names=[NAME], advertise_host="192.0.2.10")))
    assert seen == {"resolver": "192.0.2.1", "expected": "192.0.2.10"}


def test_certificate_without_expiry_reader(keys, monkeypatch):
    monkeypatch.delattr(ssl._ssl, "_test_decode_cert", raising=False)
    r = run(pf.check_certificate(keys["cert"], keys["key"], now=4_000_000_000))
    assert (r.ok, r.outcome, r.detail) == (True, "ok", {})  # expiry unknown, not guessed


def test_default_gateway_skips_malformed_lines(tmp_path):
    table = tmp_path / "route"
    table.write_text("Iface\tDestination\tGateway\tFlags\n"
                     "eth0\t00000000\tzz\t0003\n"
                     "eth0\t00000000\t010200C0\t0003\n")
    assert pf.default_gateway(str(table)) == "192.0.2.1"


def test_default_ports_never_bind_a_name():
    assert dict(((p, t), h) for p, t, h in pf.default_ports("homeassistant.example.test", dns=True)) == {
        (19974, "tcp"): "", (19980, "tcp"): "", (8099, "tcp"): "127.0.0.1", (53, "udp"): ""}


def test_run_all_survives_a_broken_hub_attribute():
    class Hub:
        connect_age = xp2p_age = None

        @property
        def psk_self_test(self):
            raise RuntimeError("placeholder")
    res = run(pf.run_all(_ctx(hub=Hub())))
    by = {r.id: r for r in res}
    assert by["python_psk"].outcome == "internal_error" and by["video"].outcome == "no_sdk_connect"
