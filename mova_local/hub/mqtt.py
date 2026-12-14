"""TLS-PSK MQTT broker and responder for the robot's Tencent SDK (VIDEO §5.4).

In-process instead of mosquitto (inferred: PLAN §1 names a mosquitto config; in-process keeps the PSK in memory
only, per VIDEO §5.4, and the responder needs no loopback listener). Only PSK peers that present identity
<PK><DN> with the right key complete the handshake. inferred: no fan-out between clients; the broker only
answers per the responder table, and the robot's SDK is its only client.
"""
import asyncio
import json
import logging
import os
import re
import ssl
import time

from .. import mqtt_codec as m
from ..broker import _Session

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10.0  # inferred: same as the robot broker
KEEPALIVE_FACTOR = 1.5  # MQTT 3.1.1 §3.1.2.10
# inferred: XP2P<base64>%<sdk version> (VIDEO §5.4); it becomes an argument of the puller, so it is checked (R5)
XP2P_INFO = re.compile(r"XP2P[A-Za-z0-9+/=]{1,4000}%[A-Za-z0-9._-]{1,32}")
METHOD = re.compile(r"[A-Za-z0-9_]{1,64}")  # inferred: method names echoed back in <m>_reply
MAX_DEPTH = 8  # inferred: how deep a report is searched for the xp2p value
SELFTEST_TIMEOUT = 5.0  # inferred: a loopback handshake takes milliseconds; a hang counts as a failure
# observed (emulator): a configureP2P in the same burst as the SUBACK segfaults vm_tx (its cs_comm handle is set
# only after the subscription); sent 2 s after the SDK's first time request it is taken every time
CONFIGURE_DELAY = 2.0


def psk_context(identity, key, hint=None):
    """TLS 1.2 PSK server context (PSK-AES128-CBC-SHA among the ciphers). Needs Python 3.13+.
    hint: the PSK identity hint sent to clients (the working setup sends `tx`; whether the robot needs it: Q3)."""
    if not hasattr(ssl.SSLContext, "set_psk_server_callback"):
        raise RuntimeError("the hub needs Python 3.13 or newer (TLS-PSK support in the ssl module)")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers("PSK")
    # empty PSK = refused
    ctx.set_psk_server_callback(lambda ident: key if ident == identity else b"", identity_hint=hint or None)
    return ctx


async def _psk_try(port, identity, key, hints):
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    c.check_hostname, c.verify_mode = False, ssl.CERT_NONE  # PSK: no certificate
    c.maximum_version = ssl.TLSVersion.TLSv1_2
    c.set_ciphers("PSK-AES128-CBC-SHA")  # the cipher the robot's SDK needs (VIDEO §5.4)
    c.set_psk_client_callback(lambda hint: hints.append(hint) or (identity, key))
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port, ssl=c), SELFTEST_TIMEOUT)
    except (ssl.SSLError, OSError, TimeoutError):
        return False
    w.close()
    return True


async def psk_selftest(ctx, identity, key, hint=None):
    """PHASE2 §C2: a loopback client with the right key must connect and one with a wrong key must be refused.
    Returns None when both hold, else one line naming what failed (never a key or an id)."""
    srv = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0, ssl=ctx,
                                     ssl_handshake_timeout=SELFTEST_TIMEOUT)
    port, hints = srv.sockets[0].getsockname()[1], []
    try:
        right = await _psk_try(port, identity, key, hints)
        wrong = await _psk_try(port, identity, bytes(b ^ 0xFF for b in key), [])
    finally:
        srv.close()
        await srv.wait_closed()
    if not right:
        return "the right key was refused"
    if wrong:
        return "a wrong key was accepted"
    if hints != [hint or None]:
        return "the identity hint was not sent"
    return None


def find_xp2p(obj, depth=0):
    if depth > MAX_DEPTH:
        return None
    if isinstance(obj, dict):
        if "_sys_xp2p_info" in obj:
            return obj["_sys_xp2p_info"]
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = find_xp2p(child, depth + 1)
        if found is not None:
            return found
    return None


class TxBroker:
    def __init__(self, pk, dn, clock=time.monotonic, wall=time.time):
        self.pk, self.dn, self._clock, self._wall = pk, dn, clock, wall
        # inferred: kept in memory, not in a file: the FLV server runs in the same process, so the atomic
        # temp-file handoff of VIDEO §5.4 (between separate processes) is not needed
        self.xp2p_info = None
        self._at = None
        self._sessions = set()
        self.gateway = None  # configureP2P params (gateway.params), sent once per session; None = send nothing
        self.state_file = ""  # exists while the robot holds our "on" setting (so "off" can still undo it)

    def note_xp2p(self, info):
        """Keep a well-formed xp2p value (from an MQTT report or the gateway's /v1/p2p/report)."""
        if isinstance(info, str) and XP2P_INFO.fullmatch(info):
            self.xp2p_info, self._at = info, self._clock()  # never logged
            log.info("xp2p info updated")
        else:
            log.warning("ignored a malformed _sys_xp2p_info")

    def age(self):
        """Seconds since the last xp2p report, or None."""
        return None if self._at is None else self._clock() - self._at

    async def handle(self, reader, writer):
        s = _Session(reader, writer)
        self._sessions.add(s)
        try:
            await self._serve(s)
        except (m.ProtocolError, ConnectionError, TimeoutError, ssl.SSLError, OSError) as e:
            log.info("hub client closed: %s", e or type(e).__name__)
        finally:
            self._sessions.discard(s)
            s.close()
            if s.client_id is not None:
                # with "SDK client connected": when the robot's video service was away; a half-open session after a
                # Wi-Fi drop may end after the new one connected, hence the count
                log.info("SDK client gone (%d still connected)", sum(x.client_id is not None for x in self._sessions))

    async def _serve(self, s):
        buf, timeout = b"", CONNECT_TIMEOUT
        while True:
            data = await asyncio.wait_for(s.reader.read(65536), timeout)
            if not data:
                return
            packets, buf = m.parse(buf + data)
            for pkt in packets:
                if s.client_id is None:
                    if not isinstance(pkt, m.Connect):
                        raise m.ProtocolError("first packet is not CONNECT")
                    s.client_id = pkt.client_id or "(empty)"  # the PSK handshake already authenticated it
                    s.writer.write(m.build_connack(0))
                    timeout = pkt.keepalive * KEEPALIVE_FACTOR or None
                    log.info("SDK client connected")
                elif not self._packet(s, pkt):
                    return

    def _packet(self, s, pkt):
        w = s.writer
        if isinstance(pkt, m.Publish):
            if pkt.qos == 1:
                w.write(m.build_puback(pkt.packet_id))
            elif pkt.qos == 2:
                w.write(m.build_pubrec(pkt.packet_id))
                if pkt.packet_id in s.qos2_in:
                    return True
                s.qos2_in.add(pkt.packet_id)
            log.debug("SDK published on %s", self._shown(pkt.topic))  # topic only: payloads carry the xp2p info
            if pkt.topic == f"$sys/operation/{self.pk}/{self.dn}":
                self._arm(s)
            try:
                self.on_publish(pkt.topic, pkt.payload)
            except Exception:
                log.exception("hub responder failed")
        elif isinstance(pkt, m.Ack):
            if pkt.kind == m.PUBREL:
                s.qos2_in.discard(pkt.packet_id)
                w.write(m.build_pubcomp(pkt.packet_id))
        elif isinstance(pkt, m.Subscribe):
            for f, q in pkt.topics:
                s.subs[f] = q
            w.write(m.build_suback(pkt.packet_id, [q for _, q in pkt.topics]))
            log.debug("SDK subscribed to %s", ", ".join(self._shown(f) for f, _ in pkt.topics))
            if f"$video/down/service/{self.pk}/{self.dn}" in s.subs:
                self._arm(s)
        elif isinstance(pkt, m.Unsubscribe):
            for f in pkt.topics:
                s.subs.pop(f, None)
            w.write(m.build_unsuback(pkt.packet_id))
        elif pkt == m.Simple(m.PINGREQ):
            w.write(m.build_pingresp())
        elif pkt == m.Simple(m.DISCONNECT):
            return False
        else:
            raise m.ProtocolError("packet type not accepted from a client")
        return True

    def _shown(self, topic):
        """A topic for the log: the robot's ids are replaced, as the log is pasted into public issues."""
        return topic.replace(self.dn, "<DN>").replace(self.pk, "<PK>")

    def _arm(self, s):
        if self.gateway is not None and not getattr(s, "gateway_sent", False):
            s.gateway_sent = True
            asyncio.get_running_loop().call_later(CONFIGURE_DELAY, self._configure, s)

    def _configure(self, s):
        """Once per session (the robot saves it to flash), never right after the SUBACK (CONFIGURE_DELAY)."""
        down = f"$video/down/service/{self.pk}/{self.dn}"
        qos = s.granted(down)
        if qos is None or s.writer.is_closing() or s not in self._sessions:
            # #30 (V50 fw 4.3.9_3463): no configureP2P and no clue why; say which condition stopped it
            log.info("gateway: configureP2P not sent (%s)", "the SDK is not subscribed to its video topic"
                     if qos is None else "the SDK connection closed")
            return
        log.info("gateway: configureP2P sent")
        s.publish(down, json.dumps({"method": "configureP2P", "clientToken": "mova-local", "params": self.gateway},
                                   separators=(",", ":")).encode(), qos)

    def _taken(self):
        """The robot took our setting: remember an "on" setting on disk, forget it after a reset."""
        if not self.state_file:
            return
        try:
            if self.gateway:
                with open(self.state_file, "w") as f:
                    f.write("on\n")
                log.info("gateway: the robot now uses the hub; set hub_gateway to reset before leaving")
            elif os.path.exists(self.state_file):
                os.remove(self.state_file)
                log.info("gateway: the robot is back on the Tencent gateway")
        except OSError as e:
            log.warning("gateway state not saved: %s", type(e).__name__)

    def _send(self, topic, body):
        payload = json.dumps(body, separators=(",", ":")).encode()
        for s in list(self._sessions):
            qos = s.granted(topic)
            if qos is not None and not s.writer.is_closing():
                s.publish(topic, payload, qos)

    def on_publish(self, topic, payload):
        """Capture the xp2p info and answer per the VIDEO §5.4 table. Payloads are data (R5)."""
        try:
            msg = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            msg = None
        info = find_xp2p(msg)
        if info is not None:
            self.note_xp2p(info)
        pk, dn = self.pk, self.dn
        if topic == f"$video/up/service/{pk}/{dn}" and isinstance(msg, dict) and msg.get("method") == "configureP2PReply":
            taken = msg.get("code") == 0
            log.info("gateway setting %s by the robot", "taken" if taken else "refused")
            if taken:
                self._taken()
            return
        if topic == f"$sys/operation/{pk}/{dn}":
            now = self._wall()
            ms = int(now * 1000)
            self._send(f"$sys/operation/result/{pk}/{dn}", {"type": "get", "time": int(now), "ntptime1": ms,
                                                             "ntptime2": ms})
            return
        parts = topic.split("/")
        if len(parts) != 5 or parts[:2] != ["$thing", "up"] or parts[3:] != [pk, dn] or not parts[2] \
                or not isinstance(msg, dict):
            return
        method = msg.get("method")
        if not isinstance(method, str) or not METHOD.fullmatch(method):
            return
        body = {"method": f"{method}_reply", "clientToken": msg.get("clientToken"), "code": 0, "status": "success"}
        if method == "get_status":
            body["data"] = {"reported": {}, "control": {}}
        self._send(f"$thing/down/{parts[2]}/{pk}/{dn}", body)
