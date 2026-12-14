"""Datagram formats (all big-endian except the three doubles in an ACK, which are little-endian as observed).

Handshake (`06 fc`): through the agent a datagram carries dest outer, dest aim, flags, src agent, src outer
(6-byte port+IPv4 each, flags u16) then `u16 type, u16 len` and TLVs `u16 t, u16 l, value`. The agent drops
the first address; a direct datagram has the 22-byte header without it.
Data (0501, 37-byte header), ACK (0502, 58 bytes + run-length map), close (0504). Stream frames ride on the
ordered data bytes: `u32 stream id, u32 len, u8 type` (1 body, 2 head, 3 end, 4 stream close).
"""
import secrets
import struct

from .info import _addr, pack_addr

FWD = b"\x06\xfc"
STUN_REQ, STUN_ID = 0x0001, b"\x12\x21\x34\x43"
DATA, ACK, CLOSE = 0x0501, 0x0502, 0x0504
CLOSE_PKT = struct.pack(">HH", CLOSE, 4)
PROBE, FIN = 2, 1
HDR = struct.Struct(">HHIIIIIIIIB")  # type, len, pid, cid, confirm, round, sent, sec, usec, rtt_us, flags
ACK_A, ACK_B = struct.Struct(">HHII"), struct.Struct(">IIIIIH")  # around the 3 little-endian doubles
ACK_LEN = 58
BODY, HEAD, END = 1, 2, 3
STREAM_CLOSE = 4  # the SDK ends a voice stream with this frame, no payload (seen from Tencent's client, 08/12)
FRAME = struct.Struct(">IIB")
MSS = 1135  # inferred: largest payload the robot sends; ours stays at or under it


def stun_request():
    return struct.pack(">HH", STUN_REQ, 0) + STUN_ID + secrets.token_bytes(12)


def stun_mapped(reply, kind=1):
    """MAPPED-ADDRESS (kind 1) or SOURCE-ADDRESS (kind 4) of a binding response, or None."""
    if len(reply) < 20 or reply[:2] != b"\x01\x01":
        return None
    p = 20
    while p + 4 <= len(reply):
        t, n = struct.unpack(">HH", reply[p:p + 4])
        if t == kind and n >= 8:
            return _addr(reply[p + 6:p + 12])
        p += 4 + n
    return None


def tlvs(items):
    return b"".join(struct.pack(">HH", t, len(v)) + v for t, v in items)


def message(kind, items=()):
    body = tlvs(items)
    return struct.pack(">HH", kind, len(body)) + body


def via_agent(dest_outer, dest_aim, src_agent, src_outer, msg):
    return FWD + pack_addr(dest_outer) + direct(dest_aim, src_agent, src_outer, msg)[2:]


def direct(dest, src_agent, src_outer, msg):
    return FWD + pack_addr(dest) + b"\0\0" + pack_addr(src_agent) + pack_addr(src_outer) + msg


def parse_handshake(pkt):
    """A received `06 fc` datagram (22-byte header form) -> (type, {tlv: value}, src_agent, src_outer) or None."""
    if len(pkt) < 26 or pkt[:2] != FWD:
        return None
    kind, n = struct.unpack(">HH", pkt[22:26])
    items, p, end = {}, 26, min(len(pkt), 26 + n)
    while p + 4 <= end:
        t, ln = struct.unpack(">HH", pkt[p:p + 4])
        items.setdefault(t, pkt[p + 4:p + 4 + ln])
        p += 4 + ln
    return kind, items, _addr(pkt[10:16]), _addr(pkt[16:22])


def offer(kind, sid, agent, outer, local):
    """The client's 0431 (towards the peer's agent) or 04ff (towards the peer itself), as observed.
    inferred: which of outer/local fills 0442 and the second candidate; they were equal in every capture.
    The second candidate's flags were 0x803e in one captured 0431 and 0x003e in the others; we send 0x003e."""
    relay = kind == 0x0431
    return message(kind, [
        (0x0451, sid),
        (0x0400, b"\x04\x04" if relay else b"\x00\x80"),
        (0x0442, pack_addr(agent if relay else outer)),
        (0x0443, b"\x3f" if relay else b"\x3e"),
        (0x0445, pack_addr(agent)),
        (0x0444, pack_addr(outer)),
        (0x0446, pack_addr(local)),
        (0x0448, bytes(7)),
        (0x0450, b"\0\0\x04\x3f" + pack_addr(agent) + pack_addr(agent)),
        (0x0450, b"\0\0\x00\x3e" + pack_addr(outer) + pack_addr(agent)),
    ])


def answer(kind, sid, agent, outer):
    """A device's 0432 (relay) or 0404 (direct) answer, as observed from the robot (device emulator only)."""
    relay = kind == 0x0432
    return message(kind, [
        (0x0451, sid),
        (0x0400, b"\x04\x04" if relay else b"\x00\x00"),
        (0x0442, pack_addr(agent if relay else outer)),
        (0x0443, b"\x3f" if relay else b"\x3e"),
        (0x0445, pack_addr(agent)),
        (0x0444, pack_addr(outer)),
        (0x0446, pack_addr(outer)),
        (0x0448, bytes(7)),
        (0x0450, b"\0\0\x04\x3f" + pack_addr(agent) + pack_addr(agent)),
        (0x0450, b"\0\0\x00\x3e" + pack_addr(outer) + pack_addr(agent)),
    ])


def frame(sid, kind, payload=b""):
    return FRAME.pack(sid, len(payload), kind) + payload


class Frames:
    """Splits the ordered data bytes into (stream id, type, payload)."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        out, p = [], 0
        while p + 9 <= len(self.buf):
            sid, n, kind = FRAME.unpack_from(self.buf, p)
            if p + 9 + n > len(self.buf):
                break
            out.append((sid, kind, bytes(self.buf[p + 9:p + 9 + n])))
            p += 9 + n
        del self.buf[:p]
        return out


class Dechunk:
    """Incremental HTTP/1.1 chunked decoder. `done` once the zero chunk is seen."""

    def __init__(self):
        self.buf, self.left, self.done = bytearray(), None, False

    def feed(self, data):
        self.buf += data
        out = bytearray()
        while not self.done:
            if self.left is None:
                i = self.buf.find(b"\r\n")
                if i < 0:
                    if len(self.buf) > 64:
                        raise ValueError("bad chunk size line")
                    break
                self.left = int(bytes(self.buf[:i]).split(b";")[0], 16)
                del self.buf[:i + 2]
                if self.left == 0:
                    self.done = True
                    break
            take = min(self.left, len(self.buf))
            out += self.buf[:take]
            del self.buf[:take]
            self.left -= take
            if self.left:
                break
            if len(self.buf) < 2:
                self.left = 0  # still owe the CRLF
                break
            if self.buf[:2] != b"\r\n":
                raise ValueError("bad chunk end")
            del self.buf[:2]
            self.left = None
        return bytes(out)
