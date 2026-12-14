"""STUN / agent server on UDP 20002 (VIDEO §5.5): classic RFC 3489 answers and the `06 fc` forward.

Only datagrams from LAN addresses, the host itself and the robot (`device_ip`) are handled (PHASE2 §C3).

With `advertised` (the hub behind a port forward), the agent shows itself and every peer on this host as that
address, so the robot is only ever told addresses it can reach; forwards aimed at it go to this host."""
import asyncio
import ipaddress
import logging
import socket
import struct
import time

log = logging.getLogger(__name__)

BINDING_REQUEST, BINDING_RESPONSE = 0x0001, 0x0101
MAPPED, SOURCE, CHANGED = 1, 4, 5
FORWARD = b"\x06\xfc"
# inferred: robot and client share a LAN agent IP (§5.5), so a forward only ever goes to a LAN peer
LAN = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))
LOOPBACK = ipaddress.ip_network("127.0.0.0/8")  # our own p2p client on this host
ROBOT_FRESH = 25.0  # the robot sends keepalives every 10 s
MAX_ROUTES = 256  # inferred: far more peers than one robot and its clients use


def _attr(kind, addr):
    ip, port = addr
    return struct.pack(">HHBBH", kind, 8, 0, 1, port) + socket.inet_aton(ip)


def reply(request, peer, local):
    """56-byte binding response, or None when request is not a binding request."""
    # inferred: any 0x0001 of 20+ bytes is answered; the 0x12213443 transaction-id prefix is not required
    if len(request) < 20 or struct.unpack(">H", request[:2])[0] != BINDING_REQUEST:
        return None
    attrs = _attr(MAPPED, peer) + _attr(SOURCE, local) + _attr(CHANGED, local)  # both peers see "full cone"
    return struct.pack(">HH", BINDING_RESPONSE, len(attrs)) + request[4:20] + attrs


def forward(pkt):
    """(destination, datagram to send) for a forward packet, else None."""
    if len(pkt) < 28 or pkt[:2] != FORWARD:
        return None
    port = struct.unpack(">H", pkt[2:4])[0]
    return (socket.inet_ntoa(pkt[4:8]), port), pkt[:2] + pkt[8:]


def _ip(text):
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


class Agent:
    def __init__(self, device_ip=None, advertised=None):
        self._robot_seen = {}  # (ip, port) -> last seen
        self._probes = set()  # NAT probe ports, not the video socket
        self.routes = {}  # peer address -> transport that peer last used for STUN
        self.robot = _ip(device_ip) if device_ip else None
        self.advertised = advertised

    @property
    def robot_addr(self):
        """The robot's video socket: the newest fresh one, or None."""
        now = time.monotonic()
        live = [(t, a) for a, t in self._robot_seen.items() if now - t < ROBOT_FRESH and a not in self._probes]
        return max(live)[1] if live else None

    def _note_robot(self, addr, probe):
        now = time.monotonic()
        for old in [a for a, t in self._robot_seen.items() if now - t >= ROBOT_FRESH]:
            del self._robot_seen[old]
        self._robot_seen[addr] = now
        if probe:
            if len(self._probes) >= MAX_ROUTES:
                self._probes.clear()
            self._probes.add(addr)

    def allowed(self, src):
        ip = _ip(src)
        return ip is not None and (ip == self.robot or ip in LOOPBACK or any(ip in net for net in LAN))

    def datagram(self, transport, local, data, addr):
        addr = addr[:2]
        if not self.allowed(addr[0]):
            log.debug("dropped a datagram from a non-LAN, non-robot source")
            return
        shown_local, shown_peer = local, addr
        if self.advertised:
            shown_local = (self.advertised, local[1])
            if addr[0] == local[0] or _ip(addr[0]) in LOOPBACK:
                # inferred: the forward keeps the source port of this host's UDP (static-port outbound NAT)
                shown_peer = (self.advertised, addr[1])
        answer = reply(data, shown_peer, shown_local)
        if answer is not None:
            if self.robot is not None and _ip(addr[0]) == self.robot:
                self._note_robot(addr, probe=len(data) > 20)
            self.routes.pop(addr, None)  # re-insert: the dict's order is oldest STUN use first
            self.routes[addr] = transport
            if len(self.routes) > MAX_ROUTES:
                del self.routes[next(iter(self.routes))]
            transport.sendto(answer, addr)
            log.debug("stun %s -> %s %d bytes", addr, local, len(data))
            return
        fwd = forward(data)
        if fwd is None:
            log.debug("ignored a datagram that is neither STUN nor forward (%s, %d bytes, from %s)",
                      data[:4].hex(), len(data), addr)
            return
        dest, out = fwd
        if self.advertised and dest[0] == self.advertised:
            dest = (local[0], dest[1])  # a peer on this host, as shown to the robot
        if not any(ipaddress.ip_address(dest[0]) in net for net in LAN):
            log.debug("dropped a forward to a non-LAN address")  # never an open UDP relay
            return
        log.debug("fwd %s -> %s type %s %d", addr, dest, data[28:30].hex(), len(data))
        self.routes.get(dest, transport).sendto(out, dest)


class _Socket(asyncio.DatagramProtocol):
    def __init__(self, agent, on_lost):
        self.agent, self.on_lost = agent, on_lost

    def connection_made(self, transport):
        self.transport = transport
        self.local = transport.get_extra_info("sockname")[:2]

    def datagram_received(self, data, addr):
        try:
            self.agent.datagram(self.transport, self.local, data, addr)
        except OSError as e:
            log.info("STUN send failed: %s", e)

    def connection_lost(self, exc):
        if self.on_lost is not None:
            self.on_lost(exc)


async def start(ips, port, device_ip=None, on_lost=None, transports=None, advertised=None):
    """One socket per local IP, so replies leave from the IP the peer sent to. Returns (agent, transports).
    on_lost(exc) runs when a socket closes. transports: a list to fill, so a caller can close the sockets
    already open when a later bind fails. advertised: see the module docstring."""
    agent = Agent(device_ip, advertised)
    loop = asyncio.get_running_loop()
    transports = [] if transports is None else transports
    for ip in ips:
        transport, _ = await loop.create_datagram_endpoint(lambda: _Socket(agent, on_lost), local_addr=(ip, port))
        transports.append(transport)
    return agent, transports
