"""Pre-flight checks and auto-discovery for the setup page (PHASE2 §D1, §D2, §D5). Standard library only.

Every check is an async function returning a `Result(id, ok, outcome, message, detail)`; `as_dict()` is JSON-safe.
`outcome` is "ok" (or "connected") on success, otherwise one code per failure kind listed below. No result and no
log line carries the content of a certificate or key file, nor the text of an OpenSSL error (reason codes only).

Inputs are injected; this module imports nothing else from mova_local. What W passes (duck-typed):

    class BrokerStats(Protocol):       # robot broker (S0 counters), ALREADY FILTERED to the robot's peer
        tcp_accepted: int              #   (device_ip when pinned, else every device_* peer) since start
        tls_failed: int                #   TLS handshakes that failed, same peers
        robot_connected: bool          #   a device_<DID> session is up now

    class HubStatus(Protocol):         # built-in hub (H1); pass None when the hub option is off
        psk_self_test: bool | None     #   C2 self-test: True passed, False failed, None not run
        connect_age: float | None      #   seconds since the SDK's CONNECT on 8883, None if never
        xp2p_age: float | None         #   seconds since the last _sys_xp2p_info, None if never
        async def pull_frame(self) -> bytes   # one real-time frame (empty or raises = none)

    mqtt_probe: async () -> int        # connect to HA's broker and publish to a test topic; returns the CONNACK
                                       #   code (0 = accepted and published). Raises OSError/TimeoutError when the
                                       #   broker cannot be reached (socket.gaierror = name not found).
    entity_owner: async () -> str|None # E13: None when sensor.<P>_state is free or ours; else the platform holding
                                       #   it. Raises on any error (the check then fails closed).

Checks and outcome codes:
    python_psk          ok | python_too_old | no_psk_api | self_test_failed | self_test_not_run
    port:<n>/<proto>    ok | in_use | permission_denied | address_not_local | bind_error
    advertise_host      ok | unset | invalid | loopback | not_local | bind_error | bind_not_local | bind_differs
                        | hub_needs_local
    dns:<name>          ok | timeout | nxdomain | wrong_answer | server_error | bad_reply | unreachable | invalid_name
    dns                 no_resolver   (one result instead of the per-name ones)
    certificate         ok | not_set | not_found | unreadable | cert_invalid | key_invalid | key_encrypted
                        | key_mismatch | expired | not_yet_valid
    robot               connected | no_connection | tls_refused | no_connect_packet | broker_not_running
    ha_mqtt             ok | refused | not_found | no_listener | timeout | network_error | not_configured
    entity_ids          ok | held | check_failed
    video               ok | no_sdk_connect | no_xp2p_info | no_frame
    (any)               internal_error  (run_all: a check raised; detail carries the exception type only)

Checks that do not apply are left out of run_all's list, never shown as passed: python_psk and video when
ctx.hub is None, dns when ctx.dns_names is empty.

Ports are bound by test sockets, so they must be checked before our own listeners start: in setup mode the web
port is already ours, so W passes `ctx.ports` without the ports this process already listens on.
"""
import asyncio
import dataclasses
import datetime
import errno
import ipaddress
import os
import secrets
import socket
import ssl
import struct
import sys

PYTHON_OK = sys.version_info >= (3, 13) and hasattr(ssl.SSLContext, "set_psk_server_callback")
ROUTE_PROBE = "192.0.2.1"  # RFC 5737: connecting a UDP socket sends nothing, it only picks the route
C4_RECIPE = ("Another program uses 8883. Move the other add-on's host port in its own network settings, then set "
             "hub_passthrough to host:new_port so its clients still reach it.")


@dataclasses.dataclass
class Result:
    id: str
    ok: bool
    outcome: str
    message: str
    detail: dict = dataclasses.field(default_factory=dict)

    def as_dict(self):
        return dataclasses.asdict(self)


@dataclasses.dataclass
class Context:
    advertise_host: str = ""
    bind_host: str = ""
    ports: list = dataclasses.field(default_factory=list)  # (port, "tcp"|"udp", bind host; "" = all)
    resolver: str | None = None  # None: the default gateway
    dns_names: list = dataclasses.field(default_factory=list)
    dns_overrides: dict = dataclasses.field(default_factory=dict)  # name -> expected answer instead of expected_ip
    cert_file: str = ""
    key_file: str = ""
    broker_stats: object = None
    mqtt_probe: object = None
    entity_owner: object = None
    hub: object = None
    expected_ip: str = ""  # what DNS must answer; "" = advertise_host
    dns_port: int = 53
    dns_timeout: float = 2.0
    robot_wait: float = 0.0  # the page's D2 step 3 watch calls check_robot(stats, wait=180) itself
    broker_port: int = 19974
    vendor_port: int = 0  # broker port this vendor's robots were seen to dial; 0 = no hint
    entity_id_check: bool = True


# ---------------------------------------------------------------- Python and PSK (C2)

async def check_python(self_test, version=sys.version_info, psk_api=hasattr(ssl.SSLContext, "set_psk_server_callback")):
    def fail(outcome, why):
        return Result("python_psk", False, outcome, f"real-time video unavailable in this image: {why}",
                      {"python": ".".join(map(str, version[:3]))})
    if tuple(version[:2]) < (3, 13):
        return fail("python_too_old", "Python 3.13 or newer is needed")
    if not psk_api:
        return fail("no_psk_api", "this Python's ssl module has no TLS-PSK server support")
    if self_test is None:
        return fail("self_test_not_run", "the PSK self-test has not run")
    if not self_test:
        return fail("self_test_failed", "the PSK self-test failed")
    return Result("python_psk", True, "ok", "Python and TLS-PSK self-test passed",
                  {"python": ".".join(map(str, version[:3]))})


# ---------------------------------------------------------------- ports

def default_ports(advertise_host, hub=False, dns=False):
    """The D5 port list with the C3 bind addresses. A host that is not an IPv4 literal binds all addresses (no name
    lookup in the event loop); check_advertise_host reports it."""
    try:
        advertise_host = str(ipaddress.IPv4Address(advertise_host))
    except ValueError:
        advertise_host = ""
    ports = [(19974, "tcp", ""), (19980, "tcp", advertise_host), (8099, "tcp", "127.0.0.1")]
    if hub:
        ports += [(8883, "tcp", ""), (20002, "udp", ""), (18080, "tcp", "127.0.0.1")]
    if dns:
        ports.append((53, "udp", advertise_host))
    return ports


_BIND_ERRORS = {errno.EADDRINUSE: "in_use", errno.EACCES: "permission_denied",
                errno.EADDRNOTAVAIL: "address_not_local"}


def _bind_test(port, proto, host):
    """None when the port can be bound, else (outcome, errno name)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM)
    try:
        if proto == "tcp":  # as asyncio.start_server does, so a TIME_WAIT left behind does not count as taken
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        if proto == "tcp":
            s.listen()
    except OSError as e:
        return _BIND_ERRORS.get(e.errno, "bind_error"), errno.errorcode.get(e.errno, str(e.errno))
    finally:
        s.close()
    return None


async def check_ports(ports):
    out = []
    for port, proto, host in ports:
        rid, detail = f"port:{port}/{proto}", {"port": port, "proto": proto, "host": host or "all"}
        failed = _bind_test(port, proto, host)
        if failed is None:
            out.append(Result(rid, True, "ok", f"{port}/{proto} is free", detail))
            continue
        outcome, name = failed
        msg = {"in_use": f"{port}/{proto} is already in use",
               "permission_denied": f"{port}/{proto} may not be bound by this process",
               "address_not_local": f"{port}/{proto}: {host} is not an address of this machine"}.get(
            outcome, f"{port}/{proto} cannot be bound ({name})")
        if port == 8883 and outcome == "in_use":
            msg += ". " + C4_RECIPE
        out.append(Result(rid, False, outcome, msg, {**detail, "errno": name}))
    return out


# ---------------------------------------------------------------- advertise_host and discovery (D1)

def is_local(ip):
    """True when `ip` is an address of this host (a socket can be bound to it)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((ip, 0))
        return True
    except OSError as e:
        if e.errno == errno.EADDRNOTAVAIL:
            return False
        raise


def discover_advertise_host(probe=ROUTE_PROBE):
    """The IPv4 this host uses toward `probe` (default: the default route), or None. Sends no packet."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect((probe, 9))
            ip = s.getsockname()[0]
    except OSError:
        return None
    return None if ip == "0.0.0.0" else ip


def default_gateway(route_table="/proc/net/route"):
    """The IPv4 default gateway from the Linux route table, or None (other systems, no default route)."""
    try:
        with open(route_table) as f:
            lines = f.read().splitlines()[1:]
    except OSError:
        return None
    for line in lines:
        fields = line.split()
        try:
            if len(fields) > 3 and fields[1] == "00000000" and int(fields[3], 16) & 2:  # RTF_GATEWAY
                return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
        except (ValueError, struct.error):
            continue
    return None


async def check_advertise_host(host, bind_host="", hub=False):
    def fail(outcome, msg, **detail):
        return Result("advertise_host", False, outcome, msg, detail)
    if not host:
        return fail("unset", "advertise_host is not set", suggested=discover_advertise_host())
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return fail("invalid", "advertise_host must be an IPv4 address")
    if ip.is_unspecified or ip.is_multicast or ip == ipaddress.IPv4Address("255.255.255.255"):
        return fail("invalid", f"{host} cannot be advertised to the robot")
    if ip.is_loopback:
        return fail("loopback", f"{host} is a loopback address; the robot cannot reach it")
    try:
        local = is_local(host)
    except OSError as e:
        return fail("bind_error", f"{host} could not be tested", errno=errno.errorcode.get(e.errno, str(e.errno)))
    # not local: a port forward or a bridge container, the robot reaches us through it
    if bind_host and (not local or bind_host not in ("0.0.0.0", host)):
        try:
            bind_ok = bind_host == "0.0.0.0" or is_local(bind_host)
        except OSError:
            bind_ok = False
        if not bind_ok:
            return fail("bind_not_local", f"bind_host {bind_host} is not an address of this machine")
        if local:
            return fail("bind_differs", f"advertise_host {host} and bind_host {bind_host} are different addresses of "
                                        f"this machine: the robot is told {host}, but uploads, DNS and real-time video "
                                        f"listen on {bind_host}. Leave bind_host empty, or set advertise_host to "
                                        f"{bind_host} if the robot can reach it")
        if hub and bind_host == "0.0.0.0":
            return fail("hub_needs_local", f"{host} is not an address of this machine, and the built-in hub's STUN "
                                           "port needs one address to bind: set bind_host to this machine's address")
        return Result("advertise_host", True, "ok",
                      f"{host} is not an address of this machine; listening on {bind_host}", {})
    if not local:
        return fail("not_local", f"{host} is not an address of this machine", suggested=discover_advertise_host())
    return Result("advertise_host", True, "ok", f"{host} is an address of this machine", {})


# ---------------------------------------------------------------- DNS (D3)

def build_query(name, qid):
    """A recursive A query for `name`."""
    labels = name.rstrip(".").split(".")
    if not name or len(name.rstrip(".")) > 253 or not all(0 < len(x) < 64 and x.isascii() for x in labels):
        raise ValueError("not a DNS name")
    qname = b"".join(bytes([len(x)]) + x.encode() for x in labels) + b"\0"
    return struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">HH", 1, 1)


def _skip_name(buf, i):
    while True:
        n = buf[i]
        if n & 0xC0 == 0xC0:
            return i + 2
        if n == 0:
            return i + 1
        i += 1 + n


def parse_reply(buf, qid):
    """(rcode, [A addresses]) for a reply to `qid`; None for a datagram that is not that reply.
    Raises ValueError for a malformed reply."""
    try:
        rid, flags, qd, an, _, _ = struct.unpack_from(">HHHHHH", buf)
        if rid != qid or not flags & 0x8000:
            return None
        i = 12
        for _ in range(qd):
            i = _skip_name(buf, i) + 4
        ips = []
        for _ in range(an):
            i = _skip_name(buf, i)
            rtype, rclass, _ttl, rdlen = struct.unpack_from(">HHIH", buf, i)
            i += 10
            if i + rdlen > len(buf):
                raise ValueError("truncated record")
            if rtype == 1 and rclass == 1 and rdlen == 4:
                ips.append(socket.inet_ntoa(buf[i:i + 4]))
            i += rdlen
        if i > len(buf):
            raise ValueError("truncated reply")
    except (struct.error, IndexError) as e:
        raise ValueError("malformed reply") from e
    return flags & 0xF, ips


async def dns_query(resolver, name, port=53, timeout=2.0):
    """(rcode, [A addresses]). Raises TimeoutError, ConnectionRefusedError (port unreachable), ValueError."""
    loop = asyncio.get_running_loop()
    qid = secrets.randbelow(0x10000)
    packet = build_query(name, qid)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setblocking(False)
        s.connect((resolver, port))
        await loop.sock_sendall(s, packet)
        deadline = loop.time() + timeout
        while True:
            left = deadline - loop.time()
            if left <= 0:
                raise TimeoutError
            reply = parse_reply(await asyncio.wait_for(loop.sock_recv(s, 4096), left), qid)
            if reply is not None:  # a reply with another id is not ours: keep waiting
                return reply


async def _check_name(resolver, name, expected, port, timeout):
    rid, detail = f"dns:{name}", {"name": name, "resolver": resolver, "expected": expected}

    def fail(outcome, msg, **more):
        return Result(rid, False, outcome, f"{name}: {msg}", {**detail, **more})
    try:
        build_query(name, 0)
    except ValueError:
        return fail("invalid_name", "not a valid DNS name")
    try:
        rcode, ips = await dns_query(resolver, name, port, timeout)
    except ValueError:
        return fail("bad_reply", f"{resolver} sent a malformed reply")
    except TimeoutError:
        return fail("timeout", f"no answer from {resolver} within {timeout:g} s")
    except ConnectionRefusedError:
        return fail("unreachable", f"{resolver} does not answer DNS on port {port}")
    except OSError as e:
        return fail("unreachable", f"{resolver} cannot be reached ({errno.errorcode.get(e.errno, e.errno)})")
    if rcode == 3:
        return fail("nxdomain", f"{resolver} says no such name")
    if rcode:
        return fail("server_error", f"{resolver} answered with error code {rcode}", rcode=rcode)
    if expected not in ips:
        return fail("wrong_answer", f"answers {', '.join(ips) or 'no address'} instead of {expected}", answers=ips)
    return Result(rid, True, "ok", f"{name} answers {expected}", {**detail, "answers": ips})


async def check_dns(resolver, names, expected, port=53, timeout=2.0, overrides=None):
    """One result per name, in order. `overrides`: name -> the answer expected instead of `expected`."""
    try:
        ipaddress.IPv4Address(resolver or "")
    except ValueError:
        return [Result("dns", False, "no_resolver", "no DNS server to ask: name one by its IPv4 address",
                       {"resolver": resolver})]
    overrides = overrides or {}
    return list(await asyncio.gather(*(_check_name(resolver, n, overrides.get(n, expected), port, timeout)
                                       for n in names)))


# ---------------------------------------------------------------- certificate (D2 step 2)

class _Encrypted(Exception):
    pass


def _no_password():
    raise _Encrypted  # an encrypted key would otherwise prompt on the terminal


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


async def check_certificate(cert_file, key_file, now=None):
    """Both PEM files parse, the key belongs to the first certificate, the certificate is in its validity period
    when the standard library can read it. Never reads anything into the result but codes and dates."""
    rid = "certificate"

    def fail(outcome, msg, **detail):
        return Result(rid, False, outcome, msg, detail)
    for label, path in (("certificate", cert_file), ("key", key_file)):
        if not path:
            return fail("not_set", f"no {label} file given", file=label)
        if not os.path.isfile(path):
            return fail("not_found", f"the {label} file does not exist", file=label)
        if not os.access(path, os.R_OK):
            return fail("unreadable", f"the {label} file cannot be read by the add-on", file=label)
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=cert_file)
    except (ssl.SSLError, ValueError, UnicodeError):
        return fail("cert_invalid", "the certificate file holds no readable PEM certificate", file="certificate")
    try:
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert_file, key_file, password=_no_password)
    except _Encrypted:
        return fail("key_encrypted", "the key is protected by a passphrase; give an unencrypted key", file="key")
    except ssl.SSLError as e:
        reason = getattr(e, "reason", None)
        if reason == "KEY_VALUES_MISMATCH":
            return fail("key_mismatch", "the key does not belong to the first certificate", file="key")
        return fail("key_invalid", "the key file holds no readable PEM private key", file="key",
                    reason=reason if isinstance(reason, str) else None)
    decode = getattr(ssl._ssl, "_test_decode_cert", None)  # shortcut: private CPython helper; expiry unknown if gone
    try:
        info = decode(cert_file) if decode else {}
        not_before = ssl.cert_time_to_seconds(info["notBefore"]) if "notBefore" in info else None
        not_after = ssl.cert_time_to_seconds(info["notAfter"]) if "notAfter" in info else None
    except (ssl.SSLError, ValueError):
        not_before = not_after = None
    now = datetime.datetime.now(datetime.UTC).timestamp() if now is None else now
    detail = {}
    if not_after is not None:
        detail = {"not_after": _iso(not_after), "days_left": int((not_after - now) // 86400)}
        if now > not_after:
            return fail("expired", f"the certificate expired on {detail['not_after']}", **detail)
    if not_before is not None and now < not_before:
        return fail("not_yet_valid", f"the certificate is valid only from {_iso(not_before)}", **detail)
    return Result(rid, True, "ok", "certificate and key belong together", detail)


# ---------------------------------------------------------------- robot reachable (D2 step 3)

async def check_robot(stats, wait=0.0, poll=1.0, broker_port=19974, vendor_port=0):
    """Reads the broker counters now, or watches up to `wait` seconds for the robot's CONNECT."""
    if stats is None:
        return Result("robot", False, "broker_not_running", "the robot broker is not running", {})
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while not stats.robot_connected and loop.time() < deadline:
        await asyncio.sleep(min(poll, max(0.0, deadline - loop.time())))
    detail = {"tcp_accepted": stats.tcp_accepted, "tls_failed": stats.tls_failed}
    if stats.robot_connected:
        return Result("robot", True, "connected", "the robot is connected", detail)
    if stats.tls_failed:
        return Result("robot", False, "tls_refused",
                      "the robot connects but refuses the TLS handshake: it does not accept this certificate chain",
                      detail)
    if stats.tcp_accepted:
        return Result("robot", False, "no_connect_packet",
                      "the robot completed TLS but sent no MQTT CONNECT that was accepted", detail)
    hint = f" (this vendor's robots seen so far dial {vendor_port}: check broker_port)" \
        if vendor_port and vendor_port != broker_port else ""
    return Result("robot", False, "no_connection",
                  f"no connection from the robot: check its DNS answers and that a firewall does not block {broker_port}"
                  + hint, detail)


# ---------------------------------------------------------------- HA MQTT

async def check_ha_mqtt(probe, timeout=10.0):
    def fail(outcome, msg, **detail):
        return Result("ha_mqtt", False, outcome, msg, detail)
    if probe is None:
        return fail("not_configured", "no Home Assistant MQTT broker: install the Mosquitto broker add-on (found by itself"
                    " after a restart of this add-on) or set mqtt_host")
    try:
        code = await asyncio.wait_for(probe(), timeout)
    except socket.gaierror:
        return fail("not_found", "the MQTT broker's name does not resolve")
    except ConnectionRefusedError:
        return fail("no_listener", "nothing listens on the MQTT broker's port")
    except TimeoutError:
        return fail("timeout", f"the MQTT broker did not answer within {timeout:g} s")
    except OSError as e:
        return fail("network_error", "the MQTT broker cannot be reached",
                    errno=errno.errorcode.get(e.errno, str(e.errno)))
    if code:
        return fail("refused", f"the MQTT broker refused the connection (code {code})", code=code)
    return Result("ha_mqtt", True, "ok", "connected to Home Assistant's MQTT broker and published a test message", {})


# ---------------------------------------------------------------- entity ids (E13)

async def check_entity_ids(owner, timeout=10.0):
    try:
        if owner is None:
            raise LookupError("no check function")
        holder = await asyncio.wait_for(owner(), timeout)
    except Exception as e:  # E13 fails closed: any error means "not proven free"
        return Result("entity_ids", False, "check_failed",
                      "could not ask Home Assistant whether the entity ids are free", {"error": type(e).__name__})
    if holder is None:
        return Result("entity_ids", True, "ok", "the entity ids are free", {})
    holder = str(holder)[:80]
    return Result("entity_ids", False, "held", f"the entity ids are held by the {holder} integration",
                  {"holder": holder})


async def skipped_entity_ids():
    return Result("entity_ids", True, "skipped", "not checked: entity_id_check is off", {})


# ---------------------------------------------------------------- video

async def check_video(hub, frame_timeout=15.0):
    def fail(outcome, msg):
        return Result("video", False, outcome, msg, detail)
    detail = {"connect_age": hub.connect_age, "xp2p_age": hub.xp2p_age}
    if hub.connect_age is None:
        return fail("no_sdk_connect", "the robot's video service has not connected to the hub on 8883")
    if hub.xp2p_age is None:
        return fail("no_xp2p_info", "the robot has not reported its video address yet")
    # no age limit: live 06/12 the robot reported once per session and a frame still came 5.8 h later
    try:
        frame = await asyncio.wait_for(hub.pull_frame(), frame_timeout)
    except (OSError, TimeoutError, ValueError):
        frame = b""
    if not frame:
        return fail("no_frame", "no frame could be pulled from the robot")
    return Result("video", True, "ok", "a real-time frame was pulled", {**detail, "frame_bytes": len(frame)})


# ---------------------------------------------------------------- all

async def _guard(rid, coro):
    try:
        return await coro
    except Exception as e:  # one broken check must not take the page down
        return Result(rid, False, "internal_error", "this check could not run", {"error": type(e).__name__})


async def run_all(ctx):
    """Every applicable check, in page order, as a flat list of Results. Never raises."""
    hub = ctx.hub
    jobs = []
    if hub is not None:
        async def python_psk():
            return await check_python(getattr(hub, "psk_self_test", None))
        jobs.append(("python_psk", python_psk()))
    jobs.append(("ports", check_ports(ctx.ports)))
    jobs.append(("advertise_host", check_advertise_host(ctx.advertise_host, ctx.bind_host, ctx.hub is not None)))
    if ctx.dns_names:
        jobs.append(("dns", check_dns(ctx.resolver or default_gateway(), ctx.dns_names, ctx.expected_ip or ctx.advertise_host,
                                      port=ctx.dns_port, timeout=ctx.dns_timeout, overrides=ctx.dns_overrides)))
    jobs += [("certificate", check_certificate(ctx.cert_file, ctx.key_file)),
             ("robot", check_robot(ctx.broker_stats, wait=ctx.robot_wait, broker_port=ctx.broker_port,
                                   vendor_port=ctx.vendor_port)),
             ("ha_mqtt", check_ha_mqtt(ctx.mqtt_probe))]
    jobs.append(("entity_ids", check_entity_ids(ctx.entity_owner) if ctx.entity_id_check else skipped_entity_ids()))
    if hub is not None:
        jobs.append(("video", check_video(hub)))
    out = []
    for r in await asyncio.gather(*(_guard(rid, coro) for rid, coro in jobs)):
        out.extend(r if isinstance(r, list) else [r])
    return out
