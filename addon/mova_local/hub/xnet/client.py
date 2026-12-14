"""xnet client session over asyncio UDP: handshake through the agent, xntp both ways, stream frames, HTTP.

Handshake as observed: STUN to the agent (learns our outer address), then 0431 (via the agent, aimed at the
peer's agent), 0405 (direct punch) and 04ff (via the agent, aimed at the peer). The peer answers 0432 and 0404
via the agent; we send 0401 direct, it answers 0405/0402 direct, we confirm with 0403 via the agent.
"""
import asyncio
import logging
import secrets
import socket
import time

from . import info, wire
from .xntp import Receiver, Sender

log = logging.getLogger(__name__)

AGENT_PORT = 20002
UA = "xnet/1.0.0"
NOT_READY = 75  # exit code of `live`/`pull` when no session opens (EX_TEMPFAIL): the hub answers 504, not 502
HANDSHAKE_TIMEOUT = 15.0  # as the wrapper: 15 s to get ready
RESEND = 0.5  # inferred: offer resend interval
TICK = 0.005
KEEPALIVE_SID, REQUEST_SID = 3, 5


class XnetError(Exception):
    pass


def _local_ip(towards):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(towards)  # no packet is sent; it only picks the route
        return s.getsockname()[0]
    finally:
        s.close()


class Session(asyncio.DatagramProtocol):
    """One xnet connection to a peer. Use `await Session.open(...)`, then request()/write()/close()."""

    def __init__(self, peer, agent):
        self.peer, self.agent = peer, agent
        self.shown_agent = agent  # the agent as the peer reaches it: its STUN SOURCE-ADDRESS (a forwarded hub)
        self.peer_agent, self.peer_outer = info.peer_addrs(peer)
        self.sid = secrets.token_bytes(4)
        self.stage = asyncio.get_running_loop().create_future()  # set when the handshake completes
        self.stun = asyncio.get_running_loop().create_future()
        self.closed = asyncio.get_running_loop().create_future()
        self.frames, self.handlers = wire.Frames(), {}
        self.transport = self.rx = self.tx = self._ticker = None
        self.outer = self.local = None
        self.got_answer = False

    # --- setup ---
    @classmethod
    async def open(cls, peer, agent_ip, agent_port=AGENT_PORT, timeout=HANDSHAKE_TIMEOUT):
        loop = asyncio.get_running_loop()
        s = cls(peer, (agent_ip, agent_port))
        local_ip = _local_ip(s.agent)
        await loop.create_datagram_endpoint(lambda: s, local_addr=(local_ip, 0))
        s.local = s.transport.get_extra_info("sockname")[:2]
        try:
            await asyncio.wait_for(s._handshake(), timeout)
        except (TimeoutError, OSError) as e:
            s.transport.close()
            raise XnetError(f"handshake failed: {str(e) or 'timeout'}") from None
        s.rx = Receiver(s._send, s._deliver, loop.time)
        s.tx = Sender(s._send, loop.time)
        s._ticker = loop.create_task(s._tick())
        return s

    async def _handshake(self):
        req = wire.stun_request()
        for _ in range(3):
            self._send(req, self.agent)
            try:
                self.outer = await asyncio.wait_for(asyncio.shield(self.stun), 0.5)
                break
            except TimeoutError:
                pass
        self.outer = self.outer or self.local  # inferred: the agent is ours and on the LAN; the local address will do
        while not self.stage.done():
            if not self.got_answer:
                self._via_agent(self.peer_agent, wire.offer(0x0431, self.sid, self.shown_agent, self.outer, self.local))
                self._direct(wire.message(0x0405))
                self._via_agent(self.peer_outer, wire.offer(0x04FF, self.sid, self.shown_agent, self.outer, self.local))
            else:
                self._direct(wire.message(0x0401))
            try:
                await asyncio.wait_for(asyncio.shield(self.stage), RESEND)
            except TimeoutError:
                pass

    def _via_agent(self, aim, msg):
        self._send(wire.via_agent(self.peer_outer, aim, self.shown_agent, self.outer, msg), self.agent)

    def _direct(self, msg):
        self._send(wire.direct(self.peer_outer, self.shown_agent, self.outer, msg), self.peer_outer)

    # --- datagrams ---
    def connection_made(self, transport):
        self.transport = transport

    def _send(self, data, addr=None):
        if self.transport is not None and not self.transport.is_closing():
            self.transport.sendto(data, addr or self.peer_outer)

    def datagram_received(self, data, addr):
        addr = addr[:2]
        if addr == self.agent and data[:2] == b"\x01\x01" and not self.stun.done():
            mapped = wire.stun_mapped(data)
            if mapped:
                self.shown_agent = wire.stun_mapped(data, 4) or self.agent
                self.stun.set_result(mapped)
            return
        kind = data[:2]
        if kind == wire.FWD:
            self._handshake_msg(data)
        elif addr != self.peer_outer:
            return  # data only from the peer itself
        elif kind == b"\x05\x01" and self.rx:
            self.rx.receive(data)
        elif kind == b"\x05\x02" and self.tx:
            self.tx.on_ack(data)
        elif kind == b"\x05\x04":
            log.info("peer closed the connection")
            self._finish()

    def _handshake_msg(self, data):
        h = wire.parse_handshake(data)
        if h is None or self.stage.done():
            return
        kind, items, *_ = h
        if kind in (0x0432, 0x0404) and items.get(0x0451) == self.sid:
            if kind == 0x0404 and not self.got_answer:
                self.got_answer = True
                self._direct(wire.message(0x0401))
        elif kind == 0x0402 and self.got_answer:
            self._via_agent(self.peer_outer, wire.message(0x0403))  # aimed at the peer, as observed
            self.stage.set_result(True)

    def error_received(self, exc):
        log.debug("udp error: %s", exc)

    def connection_lost(self, exc):
        self._finish()

    async def _tick(self):
        # a new receiver deadline is always >= 10 ms ahead, so waking at least every TICK never misses one
        loop = asyncio.get_running_loop()
        while not self.closed.done():
            now = loop.time()
            if self.rx.deadline is not None and now >= self.rx.deadline:
                self.rx.timer()
            self.tx.timer()
            nxt = now + TICK if self.rx.deadline is None else min(now + TICK, self.rx.deadline)
            await asyncio.sleep(max(0.0, nxt - loop.time()))

    # --- streams and HTTP ---
    def _deliver(self, data):
        for sid, kind, payload in self.frames.feed(data):
            handler = self.handlers.get(sid)
            if handler:
                handler(kind, payload)

    def write_frame(self, sid, kind, payload=b""):
        self.tx.write(wire.frame(sid, kind, payload))

    def head(self, method, path, query, client, extra=(), rid=True):
        q = f"{query}&_peername={client}&_sig={self.sig}" + (f"&req_id={secrets.token_hex(16)}" if rid else "")
        lines = [f"{method} /ipc.p2p.com/{path}?{q} HTTP/1.1", "Accept: */*", "Connection: Keep-Alive", *extra,
                 f"Host: {self.peer}.xnet", "Range: bytes=0-"]
        if method == "POST":
            lines.insert(3, "Content-Type: application/octet-stream")
            lines.append("Transfer-Encoding: chunked")
        lines += [f"User-Agent: {UA}", f"X-Forwarded-For: {client}"]
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def start(self, product_id, device_name):
        """Open the keepalive stream (kept open for the session), like the client does first."""
        self.sig = info.sig(product_id, device_name)
        self.client = info.client_name(self.peer)
        self.handlers[KEEPALIVE_SID] = lambda kind, payload: None
        self.write_frame(KEEPALIVE_SID, wire.HEAD,
                         self.head("POST", "keepalive", f"&_token={int(time.time() * 1000)}", self.client, rid=False))

    def close(self):
        if self.transport is not None and not self.transport.is_closing():
            self._send(wire.CLOSE_PKT)
            self.transport.close()
        self._finish()

    def _finish(self):
        if not self.closed.done():
            self.closed.set_result(True)
        if self._ticker:
            self._ticker.cancel()


class Response:
    """Collects one HTTP response on a stream: status, then the de-chunked body pieces in a queue."""

    def __init__(self):
        self.status = asyncio.get_running_loop().create_future()
        self.body, self.dechunk, self.chunked = asyncio.Queue(), wire.Dechunk(), False

    def __call__(self, kind, payload):
        if kind == wire.HEAD and not self.status.done():
            head = payload.split(b"\r\n\r\n")[0].decode("latin1").split("\r\n")
            try:
                code = int(head[0].split()[1])
            except (IndexError, ValueError):
                code = 0
            self.chunked = any(h.lower().startswith("transfer-encoding:") and "chunked" in h.lower() for h in head)
            self.status.set_result(code)
        elif kind == wire.BODY:
            try:
                data = self.dechunk.feed(payload) if self.chunked else payload
            except ValueError:
                self.body.put_nowait(None)
                return
            if data:
                self.body.put_nowait(data)
            if self.dechunk.done:
                self.body.put_nowait(None)
        elif kind == wire.END:
            self.body.put_nowait(None)


async def connect(xp2p_info, agent_ip, product_id, device_name, agent_port=AGENT_PORT):
    peer = info.decrypt_info(xp2p_info, product_id, device_name)
    s = await Session.open(peer, agent_ip, agent_port)
    s.start(product_id, device_name)
    return s


def live_request(s, query="action=live&channel=0&quality=standard"):
    resp = Response()
    s.handlers[REQUEST_SID] = resp
    head = s.head("GET", "ipc.flv", f"{query}&_crypto=off", s.client, extra=("Content-Length: 0",))
    s.tx.write(wire.frame(REQUEST_SID, wire.HEAD, head) + wire.frame(REQUEST_SID, wire.END))  # one datagram, as seen
    return resp


def voice_request(s, channel=0, sid=REQUEST_SID):
    resp = Response()
    s.handlers[sid] = resp
    s.write_frame(sid, wire.HEAD, s.head("POST", "voice", f"channel={channel}&_crypto=off", s.client))
    return resp


def chunk(data):
    return b"%x\r\n" % len(data) + data + b"\r\n"
