"""Plain-HTTP stand-in for the Tencent IoT Video gateway (VIDEO §5.8), so the robot's SDK never needs
ap-singapore.gateway.iotvideo.tencentcs.com.

The broker tells the SDK to use it: configureP2P on $video/down/service/<PK>/<DN> with gatewayprotocol "http"
(mqtt.py). The SDK then POSTs to <hub ip>:80 [observed, emulator 2026-12-11, SDK 2.4.50]:
- body: base64(AES-128-CBC(key = the first 16 characters of the device secret text, IV = sixteen ASCII "0",
  zero padding));
- X-TC-Signature: base64(HMAC-SHA256(key = the device secret text, "POST\\n<Host>\\n<path>\\n\\nHmacSha256\\n<ts>\\n
  <nonce>\\n<client id>\\n<request id>\\n<sha256 hex of the body as sent>")).
Replies: 200 {"RequestId", "Payload"}, Payload encrypted the same way; a missing Payload counts as success.
"""
import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import time

from .. import httpd
from ..broker import _peer_ip
from . import aes

log = logging.getLogger(__name__)

PORT = 80  # observed: in http mode the SDK connects to port 80 whatever gatewayhost names
BODY_MAX = 8192  # inferred: the SDK caps its messages at 4 KB
IV = b"0" * 16
MODES = ("off", "on", "reset")
KNOWN = ("/v1/ntp", "/v1/config/p2p", "/v1/p2p/report")  # other paths are logged as "other" (no request text)


def params(mode, host):
    """configureP2P params for a hub_gateway mode: "on" = this hub over plain HTTP; "reset" = {} (each message
    replaces the whole set and left-out fields go back to the SDK defaults [static]); "off" = None, send nothing."""
    return {"on": {"gatewayhost": host, "gatewayprotocol": "http"}, "reset": {}}.get(mode)


def _aes(data, key, decrypt):
    if not decrypt:
        data += b"\0" * (-len(data) % 16 or 16)  # zero padding, a full block when aligned (as the SDK does)
    return aes.cbc(data, key, IV, decrypt)


class Gateway:
    def __init__(self, broker, host, secret_text, device_ip="", gateway=None, wall=time.time):
        self.broker, self.config, self._wall = broker, gateway, wall
        self._secret = secret_text.encode()
        self._key = self._secret[:16]
        self.robot = _peer_ip(device_ip) if device_ip else None
        self.host = host
        self._last_ts, self._nonces = -1, set()  # replay guard for /v1/p2p/report (audit M2)

    def signed(self, req, body):
        h = req.headers
        msg = "\n".join(["POST", h.get("host", ""), req.path, "", "HmacSha256", h.get("x-tc-timestamp", ""),
                         h.get("x-tc-nonce", ""), h.get("x-tc-client-id", ""), h.get("x-tc-request-id", ""),
                         hashlib.sha256(body).hexdigest()])
        sig = base64.b64encode(hmac.new(self._secret, msg.encode(), hashlib.sha256).digest()).decode()
        return hmac.compare_digest(sig.encode(), h.get("x-tc-signature", "").encode("latin-1", "replace"))

    async def handle(self, req):
        if self.robot is not None and _peer_ip(req.peer or "") != self.robot:
            return 403, {"error": "forbidden"}, {}
        if req.method != "POST":
            return 405, {"error": "method not allowed"}, {"Allow": "POST"}
        body = await req.body(BODY_MAX)
        name = req.path if req.path in KNOWN else "other"
        if not self.signed(req, body):
            log.warning("gateway: %s refused, bad signature", name)
            return 401, {"error": "bad signature"}, {}
        reply = {"RequestId": req.headers.get("x-tc-request-id", "")[:44] or "mova-local"}
        payload = await self._payload(req, body)
        if payload is not None:
            sealed = await asyncio.to_thread(_aes, json.dumps(payload, separators=(",", ":")).encode(), self._key, False)
            reply["Payload"] = base64.b64encode(sealed).decode()
        log.info("gateway: answered %s", name)
        return 200, reply, {}

    def _fresh(self, headers):
        """Refuse a replayed report: timestamps never go back and a nonce is used once per timestamp.
        inferred: the robot sets its clock from /v1/ntp before it reports; a hub restart clears this."""
        try:
            ts = int(headers.get("x-tc-timestamp", ""))
        except ValueError:
            return False
        nonce = headers.get("x-tc-nonce", "")
        if ts < self._last_ts or (ts == self._last_ts and nonce in self._nonces):
            return False
        if ts > self._last_ts:
            self._last_ts, self._nonces = ts, set()
        self._nonces.add(nonce)
        return True

    async def _payload(self, req, body):
        path = req.path
        if path == "/v1/ntp":
            now = self._wall()
            return {"Time": int(now), "NTP1": int(now * 1000), "NTP2": int(now * 1000)}
        if path == "/v1/config/p2p":
            return {"Config": self.config if self.config is not None else {}}  # echo, or the SDK drops our setting
        if path == "/v1/p2p/report":  # the xp2p info, which some models (X50) never publish over MQTT [inferred]
            if not self._fresh(req.headers):
                log.warning("gateway: a replayed p2p report was ignored")
                return None
            try:
                plain = await asyncio.to_thread(_aes, base64.b64decode(body, validate=True), self._key, True)
                info = json.loads(plain.rstrip(b"\0")).get("P2PInfo")
            except (binascii.Error, ValueError, AttributeError):
                log.warning("gateway: unreadable p2p report")
                return None
            self.broker.note_xp2p(info)
        return None


async def serve(host, port, gateway):
    return await httpd.serve(host, port, gateway.handle)
