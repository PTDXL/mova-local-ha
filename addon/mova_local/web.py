"""Web port (RULES §4): read-only GET /api/state, the guarded debug command POST /api/command, the
camera endpoints under /api/live/ (VIDEO §4.3), the extras endpoints under /api/extras/ (EXTRAS §3) and
/api/say, /api/assistant, /api/talk and /api/listen (EXTRAS §6.4, §6.5, §6.8), and the read-only GET
/debug/mapprobe (ENTITIES §11 slice 7).

The debug endpoint is handed one command(method, params) callable built on robot.call with the DEBUG
origin, so every call passes the one guard (R1-R4, R12). This module has no way to publish by itself.

PHASE2 C3: default deny. Every route has one peer class (`ha`, `ingress` or `robot`, see peer_allowed); a peer in
no class gets 403 on every path, and a peer outside a route's class gets 403 before its body is read. Provider
routes (provider.py) are served with the opaque ctx they were registered with.
"""
import asyncio
import json
import re

from . import httpd, mapprobe
from .broker import RobotOffline, _peer_ip
from .commands import RateLimited
from .guard import Denied
from .robot import RobotError

_INGRESS = re.compile(r"/api/hassio_ingress/[^/]+")
COMMAND_TIMEOUT = 10.0  # inferred: the reference's camera-call timeout; vendor_lic never answers (PROTOCOL §4.3)


def _path(target):
    path = target.split("?", 1)[0]
    m = _INGRESS.match(path)
    if m:  # RULES §4: strip the ingress prefix before routing
        path = path[m.end():] or "/"
    return path


def route(method, target, state):
    """(status, body dict, extra headers) for one request. state() is only called for a valid GET."""
    if _path(target) != "/api/state":
        return 404, {"error": "not found"}, {}
    if method != "GET":  # inferred: read-only, so every other method is 405
        return 405, {"error": "method not allowed"}, {"Allow": "GET"}
    return 200, state(), {}


def parse_command(body):
    """(method, params) from exactly one form, or None. Shapes are inferred; RULES §4 names only the forms:
    {"action": {siid, aiid, in}}, {"method": m, "params": p}, {"set": item or [items]}, {"get": item or [items]}.
    """
    # inferred: one form per request, no extra keys; a single property item may come without a list
    keys = set(body)
    if keys == {"method", "params"}:
        return body["method"], body["params"]
    if keys == {"action"} and isinstance(body["action"], dict):
        return "action", body["action"]
    for form, method in (("set", "set_properties"), ("get", "get_properties")):
        if keys == {form}:
            items = body[form]
            items = [items] if isinstance(items, dict) else items
            return (method, items) if isinstance(items, list) else None
    return None


def failed(result):
    """RULES §4: a non-zero robot code is a failure, in an action result or in any property item."""
    # inferred: a result without a code (wifi.info) counts as success; one failing item fails the whole call
    items = result if isinstance(result, list) else [result]
    return any(isinstance(i, dict) and "code" in i and i["code"] != 0 for i in items)


# Class `ingress`: the Supervisor's ingress proxy only. [inferred: the usual Supervisor ingress address; PHASE2 Q6
# checks it live on the host network.] Loopback is never in it: on the host network HA core and every other
# host-network add-on arrive as loopback.
INGRESS_PEERS = {"172.30.32.2"}
SUPERVISOR_GATEWAY = "172.30.32.1"  # HA core on the Supervisor network, where rest_command calls come from
# Class `ha` (EXTRAS §2.1): loopback, HA core and the ingress proxy (accepted risk: host-network add-ons share them)
EXTRAS_PEERS = {"127.0.0.1", "::1", SUPERVISOR_GATEWAY} | INGRESS_PEERS
PEER_CLASSES = ("ingress", "ha", "robot")
LOOPBACK = frozenset({"127.0.0.1", "::1"})
_LOCAL_HOST = r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?"
LOCAL_HOST = re.compile(_LOCAL_HOST)
LOCAL_ORIGIN = re.compile(rf"https?://{_LOCAL_HOST}")
STANDALONE = False  # set by without_supervisor(standalone=True): every request must pass browser_local


def without_supervisor(standalone=False):
    """No Supervisor token (docs/DOCKER.md): 172.30.32.x is trusted nowhere, since off the Supervisor it can be any
    container on a Docker network; `ha` keeps loopback, `ingress` is empty. standalone (the root Dockerfile sets
    MOVA_LOCAL_STANDALONE=1) also makes loopback `ingress`, so the page works through an SSH tunnel. A browser on this
    host then reaches the listener directly, so from then on every request must also pass browser_local (DNS
    rebinding, cross-site GET). In place, because peer_allowed and json_object read the sets on every call."""
    global STANDALONE
    INGRESS_PEERS.clear()
    EXTRAS_PEERS.clear()
    EXTRAS_PEERS.update(LOOPBACK)
    if standalone:
        INGRESS_PEERS.update(LOOPBACK)
        STANDALONE = True


def browser_local(headers):
    """True when the request names this machine's loopback as Host, and a browser's Origin and Sec-Fetch-Site (when
    sent) say it comes from that same origin or was typed in. A rebound name or a foreign page fails here."""
    if not LOCAL_HOST.fullmatch(headers.get("host", "")):
        return False
    site = headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = headers.get("origin")
    return origin is None or LOCAL_ORIGIN.fullmatch(origin) is not None
ROBOT_ERRORS = (Denied, RobotOffline, TimeoutError, RobotError)


def _peer(req):
    return req.peer[7:] if (req.peer or "").startswith("::ffff:") else req.peer


def peer_allowed(peer, cls, device_ip=""):
    """True when peer belongs to cls: "ingress" (INGRESS_PEERS), "ha" (EXTRAS_PEERS), "robot" (device_ip; nobody
    while it is empty). The sets are read on every call, so a live check can change them."""
    plain = _peer_ip(peer) if peer else None
    if cls == "ingress":
        return plain in INGRESS_PEERS
    if cls == "ha":
        return plain in EXTRAS_PEERS
    return cls == "robot" and bool(device_ip) and plain is not None and plain == _peer_ip(device_ip)


def _json_type(req):
    return req.headers.get("content-type", "").split(";")[0].strip().lower() == "application/json"


def robot_error(e):
    """HTTP answer for one of ROBOT_ERRORS. inferred: HTTP statuses; the body's ok flag is the answer."""
    if isinstance(e, Denied):
        return 403, {"ok": False, "error": str(e)}, {}
    if isinstance(e, RobotOffline):
        return 503, {"ok": False, "error": "robot offline"}, {}
    if isinstance(e, TimeoutError):
        return 504, {"ok": False, "error": "no reply from the robot"}, {}
    return 502, {"ok": False, "error": f"robot error: {e}"}, {}


async def run_command(req, command):
    if not peer_allowed(req.peer, "ingress"):
        return 403, {"ok": False, "error": "debug endpoint: ingress only"}, {}
    if not _json_type(req):
        return 415, {"ok": False, "error": "Content-Type must be application/json"}, {}  # blocks no-preflight CSRF posts
    parsed = parse_command(await req.json())
    if parsed is None:
        return 400, {"ok": False, "error": "send exactly one of: action, method+params, set, get"}, {}
    try:
        result = await command(*parsed)
    except ROBOT_ERRORS as e:
        return robot_error(e)
    if failed(result):
        return 502, {"ok": False, "error": "robot returned a non-zero code", "result": result}, {}
    return 200, {"ok": True, "result": result}, {}


async def json_object(req, peers):
    """EXTRAS §2.1 gate: (body dict, None), or (None, error answer). The peer is checked before the body is read;
    an oversize body raises httpd.BadRequest, which httpd answers with 413."""
    if req.method != "POST":
        return None, (405, {"ok": False, "error": "method not allowed"}, {"Allow": "POST"})
    if _peer(req) not in peers:
        return None, (403, {"ok": False, "error": "ingress, loopback or Home Assistant only"}, {})
    return await _json_body(req)


async def _json_body(req):
    if not _json_type(req):
        return None, (415, {"ok": False, "error": "Content-Type must be application/json"}, {})
    try:
        body = json.loads(await req.body())  # not req.json(): it turns bad input into {}
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return None, (400, {"ok": False, "error": "body is not valid JSON"}, {})
    if not isinstance(body, dict):
        return None, (400, {"ok": False, "error": "body must be a JSON object"}, {})
    return body, None


LIVE = "/api/live/"
EXTRAS = "/api/extras/"
SAY = "/api/say"
ASSISTANT = "/api/assistant"
TALK = "/api/talk"
LISTEN = "/api/listen"
INGRESS_PREFIX = "/api/hassio_ingress/"
# peer class of every built-in route. /debug/mapprobe is `ha` here and narrows itself to loopback and ingress
# (its 0.1.9 peers); ingress-only would refuse the loopback test of tests/test_discovery_map.py
BUILT_IN = {"/api/state": "ha", "/api/command": "ingress", SAY: "ha", ASSISTANT: "ha", TALK: "ha", LISTEN: "ha",
            "/debug/mapprobe": "ha"}
BUILT_IN_PREFIXES = {LIVE: "ha", EXTRAS: "ha"}


def _built_in_class(path):
    return BUILT_IN.get(path) or next((c for p, c in BUILT_IN_PREFIXES.items() if path.startswith(p)), None)


def _provider_routes(ctx):
    """{path: {method: (handler, class)}} from ctx.providers; a bad or clashing route raises ValueError at start."""
    out = {}
    for p in getattr(ctx, "providers", ()):
        for (method, path), (handler, cls) in getattr(p, "routes", {}).items():
            if method not in ("GET", "POST") or cls not in PEER_CLASSES or not isinstance(path, str) \
                    or not path.startswith("/") or "?" in path or path.startswith(INGRESS_PREFIX) \
                    or _built_in_class(path) or method in out.get(path, {}):
                raise ValueError(f"provider route {method} {path!r} ({cls}) is malformed or already taken")
            out.setdefault(path, {})[method] = (handler, cls)
    return out


async def _run_route(req, ctx, handler):
    body = None
    if req.method == "POST":
        body, error = await _json_body(req)
        if error:
            return error
    try:
        return await handler(ctx, req, body)
    except RateLimited:
        return 429, {"ok": False, "error": "rate limit: try again later"}, {}
    except ROBOT_ERRORS as e:
        return robot_error(e)


def _refused(cls):
    return 403, {"ok": False, "error": f"{cls} peers only"}, {}


async def _gated(req, handle):
    """EXTRAS §2.1 gate, then handle(body); robot-call errors get the /api/command mapping (EXTRAS §3.1)."""
    body, error = await json_object(req, EXTRAS_PEERS)
    if error:
        return error
    try:
        return await handle(body)
    except ROBOT_ERRORS as e:
        return robot_error(e)


async def run_mapprobe(req, saved_map_file):
    """GET /debug/mapprobe (ENTITIES §11 slice 7): the read-only probe on the stored upload /9. No robot call."""
    if req.method != "GET":
        return 405, {"error": "method not allowed"}, {"Allow": "GET"}
    if _peer(req) not in {"127.0.0.1", "::1"} and not peer_allowed(req.peer, "ingress"):  # 0.1.9 peers, not HA core
        return 403, {"ok": False, "error": "debug endpoint: ingress or loopback only"}, {}
    file = saved_map_file()
    if file is None or not file.is_file():
        return 404, {"ok": False, "error": "no saved map (upload /9) stored yet"}, {}
    return 200, await asyncio.to_thread(mapprobe.probe, file), {}


async def serve(host, port, state, command=None, camera=None, extras=None, say=None, saved_map_file=None, ctx=None,
                device_ip=""):
    """Start the web listener. state() returns the snapshot; command(method, params) is the guarded robot call;
    camera answers /api/live/<name>; extras answers /api/extras/<name>, and say /api/say and /api/assistant, with the
    gated JSON object; saved_map_file returns the stored upload /9 for /debug/mapprobe. ctx: the provider Context,
    whose providers' routes are served (provider.py); device_ip: the peer of class `robot`."""
    routes = _provider_routes(ctx)

    async def handler(req):
        path = _path(req.target)
        if STANDALONE and not browser_local(req.headers):
            return 403, {"ok": False, "error": "open this page as 127.0.0.1 or localhost on this machine"}, {}
        if not any(peer_allowed(req.peer, c, device_ip) for c in PEER_CLASSES):
            return 403, {"ok": False, "error": "not allowed from this address"}, {}  # default deny
        if path in routes:
            methods = routes[path]
            if req.method not in methods:
                allowed = any(peer_allowed(req.peer, c, device_ip) for _, c in methods.values())
                return (405, {"error": "method not allowed"}, {"Allow": ", ".join(methods)}) if allowed \
                    else _refused("/".join(sorted({c for _, c in methods.values()})))
            route_handler, cls = methods[req.method]
            return await _run_route(req, ctx, route_handler) if peer_allowed(req.peer, cls, device_ip) \
                else _refused(cls)
        cls = _built_in_class(path)
        if cls is not None and not peer_allowed(req.peer, cls, device_ip):
            return _refused(cls)
        if camera is not None and path.startswith(LIVE):
            return await camera.handle(req.method, path[len(LIVE):], req.gone)
        if extras is not None and path.startswith(EXTRAS):
            return await _gated(req, lambda body: extras.handle(path[len(EXTRAS):], body))
        if say is not None and path == SAY:
            return await _gated(req, say.handle)
        if say is not None and path == ASSISTANT:
            return await _gated(req, say.assistant)
        if say is not None and path == TALK:
            return await _gated(req, say.talk)
        if say is not None and path == LISTEN:
            return await _gated(req, say.listen)
        if command is not None and path == "/api/command":
            if req.method != "POST":
                return 405, {"error": "method not allowed"}, {"Allow": "POST"}
            return await run_command(req, command)
        if saved_map_file is not None and path == "/debug/mapprobe":
            return await run_mapprobe(req, saved_map_file)
        return route(req.method, req.target, state)
    return await httpd.serve(host, port, handler)
