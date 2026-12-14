"""Local Tencent hub for real-time video (VIDEO §5.3-§5.6, PHASE2 §C), in the add-on process or alone
(python -m mova_local.hub <hub.json>).

Parts: the 8883 router with the TLS-PSK MQTT broker and its responder (router.py, mqtt.py), the STUN agent
(stun.py) and the hub HTTP server with /live.flv, /status, /talk, /talk_live (flv.py, talk.py). Video and talk
go through our own xnet client (hub/xnet), run as a subprocess. The PSK is held in memory only (PLAN §6).

Embedded API (for the add-on's __main__ and web layer):

    hub = await start_embedded(cfg, secret, *, mqtt_host=None)
        cfg: HubConfig (build it from the add-on options; `device_secret_file` may be "" when the secret is
             passed directly). secret: the PSK bytes, decode_secret(<base64 option>).
        mqtt_host: bind address of 8883; None = all interfaces (C3). STUN binds cfg.stun_ips, or cfg.bind_ip
             when set, the HTTP server cfg.http_host (default 127.0.0.1) on cfg.flv_port (default 18080).
        Never raises for a hub problem. It checks cfg and secret with load()'s rules (an invalid option fails
        by name, never by value), then runs the PSK self-test (C2: a loopback client with the right key and
        PSK-AES128-CBC-SHA on TLS 1.2 connects, a wrong key is refused, the identity hint arrives); on either
        failure nothing binds. If a part cannot bind, the parts already open are closed.
        cfg.device_ip and cfg.passthrough are read once: restart the hub when they change.
    hub.status            Status(state, video, line): state "running", "failed" or "stopped"; video True only
                          while running; line = one sentence for the setup page / /api/state, never a key or
                          an id. hub.status.as_dict() is JSON-able.
    await hub.stop()      (or await stop(hub)) closes every part; status "stopped" unless it had failed.
    await hub.wait()      returns once the hub is stopped or failed.
    hub.broker            TxBroker: xp2p_info and age() for the add-on's camera code.

A part that fails while running (a STUN socket closes) stops all hub parts together; the status says which.
The rest of the add-on keeps running in every case.
"""
import asyncio
import base64
import binascii
import dataclasses
import ipaddress
import json
import logging
import os
import ssl
from dataclasses import dataclass, field

from .. import httpd
from ..guard import TX_ID, TX_SECRET_MIN
from . import gateway, stun
from .gateway import PORT as GATEWAY_PORT
from .flv import Flv
from .mqtt import TxBroker, psk_context, psk_selftest
from .router import Router, parse_passthrough
from .talk import Talk

log = logging.getLogger(__name__)


class HubConfigError(ValueError):
    pass


# inferred: option names and the JSON options file; the spec names only the values the hub needs
@dataclass(frozen=True)
class HubConfig:
    product_key: str
    device_name: str
    device_secret_file: str  # base64 <SECRET>; never in the options file itself (VIDEO §5.4)
    # inferred: the first is the agent IP given to the puller; robot DNS and the puller use the same one (§5.5)
    stun_ips: list  # local IPv4 addresses to answer STUN on
    mqtt_port: int = 8883
    stun_port: int = 20002
    flv_port: int = 18080  # PHASE2 §C3: hub HTTP
    flv_allow: list = field(default_factory=lambda: ["127.0.0.1"])  # inferred: loopback only until set
    http_host: str = "127.0.0.1"  # PHASE2 §C3: the hub HTTP is loopback only
    device_ip: str = ""  # the robot: gets PSK on 8883 and may use STUN; "" = every 8883 peer gets PSK
    passthrough: str = ""  # host:port for other 8883 peers (C4); "" = they are closed
    psk_hint: str = "tx"  # [inferred] the identity hint of the working setup; "" = none (Q3)
    log_level: str = "info"
    xp2p_from_stun: bool = False  # Dreame: the robot never publishes xp2p info
    gateway: str = "off"  # VIDEO §5.8: "on" = answer the SDK's gateway calls here, "reset" = undo that, "off"
    gateway_port: int = GATEWAY_PORT  # 0 only in tests
    gateway_state: str = ""  # file kept while the robot holds our "on" setting; "" = not tracked
    # behind a port forward: STUN and the gateway bind here, our client uses it as its agent, and the robot is
    # told stun_ips[0]; "" = stun_ips are this host's own addresses
    bind_ip: str = ""


def _ipv4(v):
    try:
        return isinstance(v, str) and ipaddress.ip_address(v).version == 4
    except ValueError:
        return False


def _ip(v):
    try:
        ipaddress.ip_address(v)
        return isinstance(v, str)
    except ValueError:
        return False


def _passthrough(v):
    try:
        return isinstance(v, str) and bool(parse_passthrough(v))
    except ValueError:
        return False


CHECKS = {
    "product_key": lambda v: isinstance(v, str) and TX_ID.fullmatch(v),
    "device_name": lambda v: isinstance(v, str) and TX_ID.fullmatch(v),
    "device_secret_file": lambda v: isinstance(v, str) and os.path.isfile(v),
    "stun_ips": lambda v: isinstance(v, list) and v and all(_ipv4(i) for i in v),
    "flv_allow": lambda v: isinstance(v, list) and v and all(_ip(i) for i in v),
    "http_host": _ip,
    "device_ip": lambda v: v == "" or _ip(v),
    "passthrough": lambda v: v == "" or _passthrough(v),
    "psk_hint": lambda v: isinstance(v, str) and len(v) <= 128 and v.isascii() and v.isprintable(),
    "log_level": lambda v: v in ("debug", "info", "warning", "error"),
    "xp2p_from_stun": lambda v: type(v) is bool,
    "gateway": lambda v: v in gateway.MODES,
    "gateway_state": lambda v: isinstance(v, str),
    "bind_ip": lambda v: v == "" or _ipv4(v),
    # 0 = any free port: tests and start_embedded only; load() refuses it
    **{name: (lambda v: type(v) is int and 0 <= v <= 65535) for name in ("mqtt_port", "stun_port", "flv_port",
                                                                               "gateway_port")},
}


def agent_ip(cfg):
    """The local address of the STUN agent and the gateway."""
    return cfg.bind_ip or cfg.stun_ips[0]


def invalid(values, skip=()):
    """Names of the options in values that fail their check (names only, R6)."""
    return [name for name, ok in CHECKS.items() if name in values and name not in skip and not ok(values[name])]


def load(path):
    """Read and check the hub options. Errors name the option, never its value (R6)."""
    with open(path) as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise HubConfigError("hub options file is not a JSON object")
    known = {f.name for f in dataclasses.fields(HubConfig)}
    errors = [f"{k}: unknown option" for k in raw if k not in known]
    hints = {"device_secret_file": "a readable file holding the base64 device secret"}
    defaults = {f.name for f in dataclasses.fields(HubConfig) if f.default is not dataclasses.MISSING
                or f.default_factory is not dataclasses.MISSING}
    errors += [f"{name}: required ({hints.get(name, 'see the docs')})" for name in CHECKS
               if name not in raw and name not in defaults]
    bad = invalid(raw) + [p for p in ("mqtt_port", "stun_port", "flv_port", "gateway_port") if raw.get(p) == 0]
    errors += [f"{name}: invalid value" + (f" (needs {hints[name]})" if name in hints else "") for name in bad]
    if errors:
        raise HubConfigError("; ".join(errors))
    return HubConfig(**{k: v for k, v in raw.items() if k in known})


def decode_secret(text):
    """PSK bytes = base64-decode(<SECRET>) (VIDEO §5.4), same rule as the licence guard (R4)."""
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError, TypeError, AttributeError):
        raise HubConfigError("device secret: not strict base64") from None
    if len(key) < TX_SECRET_MIN:
        raise HubConfigError(f"device secret: shorter than {TX_SECRET_MIN} bytes")
    return key


def read_secret(path):
    try:
        with open(path, "rb") as f:
            text = f.read()
    except OSError:
        raise HubConfigError("device_secret_file: not readable strict base64") from None
    try:
        return decode_secret(text)
    except HubConfigError as e:
        raise HubConfigError(f"device_secret_file: {e}") from None


@dataclass
class Status:
    state: str = "starting"  # running | failed | stopped
    video: bool = False
    line: str = ""

    def as_dict(self):
        return dataclasses.asdict(self)


class Hub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.status = Status()
        self.broker = TxBroker(cfg.product_key, cfg.device_name)
        self.router = self.mqtt = self.flv = self.stun = self.gw = None
        self.udp = []
        self._closing, self._done, self._task = False, asyncio.Event(), None

    async def wait(self):
        await self._done.wait()

    async def stop(self):
        await self._close("stopped", "real-time video stopped")

    def _lost(self, exc):
        if not self._closing:  # a part died on its own: take the others down with it
            self._task = asyncio.get_running_loop().create_task(
                self._close("failed", "real-time video off: the STUN agent stopped"))

    async def _close(self, state, line):
        if self._closing:
            return await self._done.wait()
        self._closing = True
        if self.status.state in ("starting", "running"):
            self.status = Status(state, False, line)
            (log.error if state == "failed" else log.info)("%s", line)
        for t in self.udp:
            t.close()
        if self.flv is not None:
            await httpd.stop(self.flv)
        if self.gw is not None:
            await httpd.stop(self.gw)
        if self.mqtt is not None:
            self.mqtt.close()
            self.router.close()
            for s in list(self.broker._sessions):
                s.close()
            await self.mqtt.wait_closed()
        self._done.set()


stop = Hub.stop


async def _start_gateway(hub, cfg, secret):
    """VIDEO §5.8. Never fails the hub: a busy port 80 only means no answers there. The configureP2P params are
    set only once the port is open ("on"), so the robot is never pointed at a closed port; a reset needs no port."""
    mode = cfg.gateway
    if mode == "off" and cfg.gateway_state and os.path.exists(cfg.gateway_state):
        mode = "reset"  # the robot still holds our "on" setting: undo it rather than strand it
        log.warning("the robot still uses the hub as its gateway; sending it back to the Tencent gateway")
    params = gateway.params(mode, cfg.stun_ips[0])
    hub.broker.state_file = cfg.gateway_state
    if params is None:
        return ""
    if cfg.gateway != "off":
        # shortcut: the secret text is rebuilt from the PSK bytes, so a non-canonical base64 secret fails the
        # signature check (Tencent issues canonical ones); pass the option's text through if that ever happens
        gw = gateway.Gateway(hub.broker, cfg.stun_ips[0], base64.b64encode(secret).decode(), cfg.device_ip, params)
        try:
            hub.gw = await gateway.serve(agent_ip(cfg), cfg.gateway_port, gw)
        except OSError as e:
            log.error("gateway port %s:%s could not open (%s)", agent_ip(cfg), cfg.gateway_port,
                      e.strerror or type(e).__name__)
            if mode == "on":
                return f"; gateway off: port {cfg.gateway_port} could not open"
    hub.broker.gateway = params
    return f"; gateway {mode}"


async def start_embedded(cfg, secret, *, mqtt_host=None):
    """Start the hub parts (see the module docstring). Returns the Hub; check hub.status."""
    hub = Hub(cfg)
    # the add-on builds cfg by hand, so load()'s checks run here too; the secret is passed, not its file
    bad = invalid(dataclasses.asdict(cfg), skip={"device_secret_file"})
    if not isinstance(secret, bytes) or len(secret) < TX_SECRET_MIN:
        bad.append("secret")
    if bad:
        await hub._close("failed", f"real-time video off: invalid hub option {', '.join(bad)}")
        return hub
    identity = cfg.product_key + cfg.device_name  # PSK identity = <PK><DN> (VIDEO §5.4)
    try:
        ctx = psk_context(identity, secret, cfg.psk_hint)
        reason = await psk_selftest(ctx, identity, secret, cfg.psk_hint)
    except (RuntimeError, OSError, ssl.SSLError) as e:
        reason = str(e) or type(e).__name__
    if reason is not None:
        await hub._close("failed", f"real-time video off: TLS-PSK self-test failed ({reason})")
        return hub
    what = f"port {cfg.mqtt_port} for the robot's MQTT"
    try:
        hub.router = Router(ctx, hub.broker, cfg.device_ip, cfg.passthrough)
        hub.mqtt = await asyncio.start_server(hub.router.handle, mqtt_host, cfg.mqtt_port)
        what = f"STUN port {cfg.stun_port}"
        hub.stun, _ = await stun.start([cfg.bind_ip] if cfg.bind_ip else cfg.stun_ips, cfg.stun_port,
                                       cfg.device_ip or None, hub._lost, hub.udp,
                                       advertised=cfg.stun_ips[0] if cfg.bind_ip else None)
        what = f"hub HTTP port {cfg.http_host}:{cfg.flv_port}"
        agent_port = hub.udp[0].get_extra_info("sockname")[1]
        flv = Flv(cfg, hub.broker, agent_port, Talk(cfg, hub.broker, agent_port))
        if cfg.xp2p_from_stun:
            flv.stun = hub.stun
        hub.flv = await httpd.serve(cfg.http_host, cfg.flv_port, flv.handle)
    except OSError as e:
        await hub._close("failed", f"real-time video off: the {what} could not open ({e.strerror or type(e).__name__})")
        return hub
    line = await _start_gateway(hub, cfg, secret)
    hub.status = Status("running", True, "real-time video on" + line)
    log.info("hub running: MQTT %s, STUN %s, HTTP %s:%s, gateway %s", cfg.mqtt_port, cfg.stun_port, cfg.http_host,
             cfg.flv_port, cfg.gateway)
    return hub
