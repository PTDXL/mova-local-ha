"""Map edits (PHASE2 §A5, §B3, §B4): class R edits with undo, class X edits behind a typed confirmation and a
one-use guard ticket, the map vault routes, and fast mapping. Provider seam: see provider.py.

Wiring for slice W (one line each; the Vault is shared with uploads.Uploads(..., vault=vault)):
    vault = mapvault.Vault(store)
    mapedit.MapEdit(guard, store, vault, forward.saved_map_file, lambda: forward.live, cfg.advertise_host,
                    cfg.upload_http_port, destructive_enabled=False)
destructive_enabled follows the option map_destructive (default false). Restore from the vault passed its live test
(Q1, 06/12, firmware 4.3.9: a renamed room came back, the map image byte-identical). While it is off every class X
route answers 409, issues no ticket and calls the robot not at all (x/multi_floor excepted: R18, not class X).

Every edit is action 6/2 with piid 4 = a compact JSON object [T dreame/device.py:6480-6552]. Coordinates are robot
millimetres. Payload shapes follow Tasshack dreame-vacuum v2.0.3 (MIT), cited [T file:line]; protocol facts only.

Class R routes (peer class "ha"; POST bodies are JSON objects, unknown keys refused):
    POST /api/mapedit/room/rename   {"map_id", "room", "name"}     nsr, name base64, type 0  [T map.py:3199-3215]
    POST /api/mapedit/room/type     {"map_id", "room", "type"}     nsr, the app's form: every typed or named room as
                                    read, the changed one {type, next free index [inferred]} [T types.py:3911-3917]
    POST /api/mapedit/room/hidden   {"map_id", "room", "hidden"}   delsr (whole sorted list) [T device.py:7623-7653]
    POST /api/mapedit/zones         {"map_id", "walls"?, "no_go"?, "no_mop"?}: vw with every key of the saved vw
                                    echoed (cliff, addcpt, nocpt, unknown ones), the named lists replaced
    POST /api/mapedit/thresholds    {"map_id", "passable"?, "impassable"?, "ramps"?}: vws vwsl/npthrsd/ramp, ≤20
                                    each, every other vws key (pthrsd) echoed (map.md SillAndRampPage)
    POST /api/mapedit/curtains      {"map_id", "lines"}: curtain.line, ≤10 (map.md CurtainPage)
    POST /api/mapedit/low_lying     {"map_id", "areas": [8-int quads]}: asa ≤20; hide_sneak always as read
    POST /api/mapedit/carpets       {"map_id", "add"?: [{"shape": "rect"|"ellipse", "coords": [4 ints], "type": 5|6|7,
                                    "tassels"?: [4 × 0|1], "tassel_length"?: 0|2|5}], "remove"?: [added ids]}:
                                    cpt.addcpt ≤20, new items id -1; nocpt as read
    POST /api/mapedit/carpets/masks {"map_id", "masks": [[x0, y0, x1, y1]]}: cpt.nocpt ≤50 [not live-tested]
    POST /api/mapedit/carpets/cleanset {"map_id", "carpets": [[from 0|1|2, id, type 1|2|3|6|7, bits -1..31]]}:
                                    carpetcleanset, changed carpets only; the current list from the saved map, else
                                    the live frame of that map
    GET  /api/mapedit/multi_floor   {"on": bool | None (unread), "maps": saved map count | None (no /9)}
    POST /api/mapedit/furniture     {"map_id", "add"?: [{"type": 1-25, "x", "y", "w"?, "h"?, "angle"?: 0|90|180|270}],
                                    "move"?: [{"id", "x", "y", "w"?, "h"?, "angle"?}], "remove"?: [ids],
                                    "read"?: funiture_info as read}: ids are indexes in funiture_info (fids repeat);
                                    read is required with move/remove, 409 when /9 changed since. mapfurniture_v2,
                                    the full list (report furniture.md, set_furniture); only a saved map whose tail
                                    has funiture_info (409 otherwise: the v1 mapfurniture/mfet form is not built); not
                                    while a task is open. Undo is built from the robot's rows then (furniture_undo),
                                    refused unless they are what the edit should have produced. obstacleconfirm
                                    (pets) has no route: the guard allows the key, nothing sends it yet
    Lists are full replacements. An item equal to the first values of a saved item is sent as that raw item (keeps
    angles and values the robot adds); other items are ints, a new rect/mop/ramp gets a 5th value 0 (angle).
    POST /api/mapedit/floor_plan/wall {"map_id", "room", "wall": [x0, y0, x1, y1] (its stored coords, Segment
                                    "orig"), "position": new x of a vertical wall / y of a horizontal one}:
                                    wallInfoV3 + doorInfoV3 (WallEditPage, report walls FACTS.md): the wall in
                                    every visible room holding it, each such room's previous wall end and next wall
                                    begin, and the door on it, as [stored 4, new 4]; changed items only. Range as
                                    the app: between the nearest overlapping parallel walls, else stored ± 5000 mm;
                                    100 mm steps. Not while a task is open; hidden rooms refused. The app has no
                                    separate door edit: a door only moves with its wall
    POST /api/mapedit/select        {"map_id"}: select a saved map (sm), as the app's map list does
    POST /api/mapedit/floor_plan/reset {"map_id"}: every moved wall and door back to its stored coords (the app's
                                    reset button); 409 when nothing is moved
    POST /api/mapedit/router        {"map_id", "x", "y"}           wrp                       [T device.py:6451-6460]
    POST /api/mapedit/map/rename    {"map_id", "name"}             nrism                     [T device.py:6554-6567]
    POST /api/mapedit/map/rotate    {"map_id"?, "rotation"}        smra, 0/90/180/270        [T device.py:6569-6587]
    POST /api/mapedit/map/select    {"map_id"}                     sm                        [T device.py:6886-6894]
    GET  /api/mapedit/edits         {"edits": [record + "undone", newest first]}
    POST /api/mapedit/undo          {} or {"id": newest}: sends the newest not-undone edit's inverse
    send_commands: selected_map {"map_id"}, map_rotation {"map_id"?, "rotation"}
Each edit is written to /data/map_edits.jsonl BEFORE it is sent: {"id", "t", "kind", "map_id", "sent",
"inverse"}; an undo appends {"undo": id, "t"}; a class X op that the robot accepted appends {"barrier": op,
"t"}, and edits before it are "sealed": listed, never undone (their inverse was taken from the replaced map). The inverse comes from mapdata.inverse / inverse_map_list on the
saved map list (/9); an edit whose inverse is unknown is refused. Tail edits (room, zones, router) only on the
selected map (Tasshack selects first, an extra write we do not make). After an edit, the next one waits until the
robot uploads /9 again (or STALE_AFTER seconds), so no inverse is taken from a stale /9.

Vault routes (peer class "ha", class H [inferred]):
    POST /api/mapvault/backup       {"map_id"}: 6/3 + wait (mapvault.Vault.backup); selected map only
    GET  /api/mapvault              {"entries": Vault.entries()}

Class X routes (peer class "ingress"; every body carries "confirm", the name the user typed):
    POST /api/mapedit/x/merge       {"map_id", "rooms": [a, b, ... ≤20], "confirm": name of room a, "no_backup"?} msr
                                    (no_backup: go on when the backup fails; merge and split only)
    POST /api/mapedit/x/split       {"map_id", "room", "line": [x0,y0,x1,y1], "confirm": room name, "no_backup"?}
    POST /api/mapedit/x/delete      {"map_id", "confirm": map name}                                     cm
    POST /api/mapedit/x/temp        {"action": "save"|"discard"|"replace", "map_id" (replace), "confirm"}  cw
                                    confirm = "temporary map" (save, discard) or the replaced map's name
    POST /api/mapedit/x/restore     {"map_id", "name": vault archive, "confirm": map name}             6.10
    POST /api/mapedit/x/mapping     {"mode": "fast"|"clean", "confirm": selected map name or "new map"}  4/1;
                                    6.7 must read 1 unless /9 lists no map (no /9 counts as "a map may exist")
    POST /api/mapedit/x/multi_floor {"on": bool}: 6.7 alone with a multi_floor ticket (R18), not behind
                                    map_destructive; off only while /9 lists exactly one map
A map's name is its saved-list name, else "Map <id>"; a room's name is mapdata's display name. Order: enabled,
body, the server's own read of /9 and the confirmation, then a fresh robot read (docked, no open task, 6.11 and
6.14 not running, the temporary-map state the op needs from the newest live frame: unknown = refused; delete also
needs 6.7 multi-floor on), then a vault backup of the map (a failure refuses, except merge/split with no_backup; fast mapping
and temp save back up the selected map when there is one; discard none), the fresh read again, then guard.issue_edit and one call. A non-zero robot code answers 502
(class R: the journaled edit is voided; undo: not marked done).
"""
import asyncio
import base64
import json
import logging
import time

from . import entities, guard as guard_mod, mapdata, mapimg, replies
from . import store as store_mod
from .mapvault import BackupFailed

log = logging.getLogger(__name__)

JOURNAL = "map_edits.jsonl"
NO_LIVE_FRAME = ("temporary map state unknown: no live map frame since the add-on started. A docked robot sends one "
                 "only after a map edit: make a small one (add and undo a no-go zone) or start a clean, then try again")
NO_UPLOAD_KINDS = frozenset({"low_lying"})  # live 06/12: no /9 upload after these, see MapEdit._nudge
STALE_AFTER = 120.0  # inferred: the robot re-uploads /9 within seconds of an edit [observed for rename]
MAX_NAME = 40  # inferred
MAX_ITEMS = 50  # inferred: zones per list
MAX_COORD = 100_000  # inferred: robot millimetres, 100 m either way
ROTATIONS = (0, 90, 180, 270)
ROOM_TYPES = frozenset(mapimg.ROOM_TYPE_NAMES) - {0}
TEMP_NAME, NEW_MAP = "temporary map", "new map"
NOT_PROVEN = "destructive map edits are off: turn on the map_destructive option"
X_KINDS = {"merge": "map", "split": "map", "delete": "map", "temp": "map", "restore": "restore", "mapping": "mapping"}
CW = {"save": 5, "discard": 0, "replace": 1}  # [T device.py:6931-6953]
MAPPING = {"fast": [{"piid": 1, "value": 21}],  # [T device.py:5332-5366, 4596-4619]
           "clean": [{"piid": 1, "value": 2}, {"piid": 10, "value": "3"}]}  # [T device.py:5368-5390]
NEEDED = ((3, 2), (4, 1), (4, 7), (6, 11), (6, 14))  # must be read before class X
OPTIONAL = ((4, 17), (4, 25))  # read too: task_open and on_dock use them when the robot has them
MULTI_FLOOR = (6, 7)
DELETE_NEEDS = "multi-floor maps are off: deleting one map would delete all of them"
MAPPING_NEEDS = "multi-floor maps are off: a new map could replace the saved one (turn multi-floor on first)"
MAX_MERGE = 20  # map.md EditMapView: msr takes 2..20 adjacent rooms
# (max items, accepted sizes of a new item, size a new item is padded to with 0, box: mapdata shows the item with
# sorted corners) per list; limits from map.md
VW = {"line": (MAX_ITEMS, (4,), 4, False), "rect": (MAX_ITEMS, (4, 5), 5, True), "mop": (MAX_ITEMS, (4, 5), 5, True)}
VWS = {"vwsl": (20, (4,), 4, False), "npthrsd": (20, (4,), 4, False), "ramp": (20, (4, 5), 5, True)}
CURTAINS, LOW_LYING, CARPETS, CARPET_MASKS = (10, (4,), 4, False), (20, (8,), 8, False), 20, (50, (4,), 4, True)
CARPET_SHAPES = {"rect": 0, "ellipse": 1}
CARPET_TYPES, TASSEL_LENGTHS = (5, 6, 7), (0, 2, 5)  # long, short, other pile; tassel length (map.md)
CLEANSET_FROM, CLEANSET_TYPES = (0, 1, 2), (1, 2, 3, 6, 7)  # detected/added/room; avoid/lift/remove mop/ignore/cross
RUNNING = 2  # 6.11 and 6.14 [T dreame/types.py:975-993]
FURNITURE_KEY = "mapfurniture_v2"
FURNITURE_TOLERANCE = 1  # mm (and degrees): undo compares the robot's rows with what an edit should have produced
MAX_FURNITURE = 30  # rows sent, delete rows included (furniture.md §5) [inferred: the app counts the raw list]
UNCHANGED, CHANGED, DELETED = 0, 1, 3  # editType (furniture.md §1); the app never writes 2
WALL_REACH, WALL_STEP = 5000, 100  # mm: WallEditPage's limit without a neighbour wall, and its move step


class Refused(Exception):
    def __init__(self, status, error):
        super().__init__(error)
        self.status, self.error = status, error


def _need(ok, error, status=400):
    if not ok:
        raise Refused(status, error)


def _keys(body, required, optional=()):
    _need(isinstance(body, dict) and set(required) <= set(body) <= set(required) | set(optional),
          "unknown or missing keys")


def _int(v, lo=-MAX_COORD, hi=MAX_COORD):
    return type(v) is int and lo <= v <= hi


def _map_id(v):
    _need(_int(v, 0, 2 ** 31 - 1), "map_id must be an int")
    return v


def _text(v):
    _need(isinstance(v, str) and 1 <= len(v) <= MAX_NAME and v.isprintable(), f"name must be 1 to {MAX_NAME} "
          "printable characters")
    return v


def _compact(obj):
    return json.dumps(obj, separators=(",", ":"))


def _check(result, edit=False):
    """A non-zero robot code is not raised by ctx.call (provider.py): answer 502 with it. edit: a 6/2 reply, where
    out piid 6 > 0 is a refusal too (PLAN3 B2); 6.10 and 4/1 replies keep the code-only check."""
    items = result if isinstance(result, list) else [result]
    bad = next((i.get("code") if isinstance(i, dict) else "?" for i in items
                if not (isinstance(i, dict) and i.get("code", 0) == 0)), None) if items else "?"
    _need(bad is None, f"the robot refused it (code {bad})", 502)
    if edit:
        status, value = replies.map_edit_reply(result)
        _need(status != replies.REFUSED, f"the robot refused the edit (value {value})", 502)
    return result


# ---- pure builders ----------------------------------------------------------------------------------------------

def edit_params(payload):
    return {"siid": 6, "aiid": 2, "in": [{"piid": 4, "value": _compact(payload)}]}


def merge(map_id, *rooms):
    return {"msr": list(rooms), "mapid": map_id}  # [T device.py:7093-7116]; 2..20 rooms (map.md)


def split(map_id, room, line):
    return {"dsrid": [*line, room], "mapid": map_id}  # [T device.py:7118-7145]


def temp(action, map_id=None):
    return {"cw": CW[action], **({"mapid": map_id} if action == "replace" else {})}


def delete(map_id):
    return {"cm": {}, "mapid": map_id}  # [T device.py:6896-6929]


def restore_params(map_id, url):
    """6.10 [T device.py:7005-7015]; the guard (R15) accepts only our vault URL for the ticket's name."""
    return [{"siid": 6, "piid": 10, "value": _compact({"map_id": map_id, "map_url": url})}]


def mapping_params(mode):
    return {"siid": 4, "aiid": 1, "in": [dict(i) for i in MAPPING[mode]]}


def _room(model, room):
    _need(_int(room, 1, 255) and str(room) in model["rooms"], "room is not on this map")
    return model["rooms"][str(room)]


def _with_map(inverse, map_id):
    return None if inverse is None else {**inverse, "mapid": map_id}


def rename_room(model, map_id, room, name):
    r = _room(model, room)
    new = {"name": base64.b64encode(_text(name).encode()).decode(), "type": 0, "index": 0,
           **({"roomID": r["unique_id"]} if r["unique_id"] else {})}
    return {"nsr": {str(room): new}, "mapid": map_id}, _with_map(mapdata.inverse(model, "nsr", [room]), map_id)


def _type_index(model, room, room_type):
    """The changed room's index: the next free one for its type [T types.py:3911-3917] [inferred: map.md writes
    "index: <room num>" for the app's form, which may mean something else; T4 compares the read-back]."""
    index = 0
    for other in sorted(model["rooms"].values(), key=lambda o: o["index"]):
        if other["id"] != room and other["type"] == room_type and other["index"] == index:
            index += 1
    return index


def set_room_type(model, map_id, room, room_type):
    """The app's form (map.md EditMapView): every typed or named room as read, the changed one with its new type."""
    r = _room(model, room)
    _need(type(room_type) is int and room_type in ROOM_TYPES, "unknown room type")
    now = (mapdata.inverse(model, "nsr") or {"nsr": {}})["nsr"]
    rooms = {k: v for k, v in now.items() if v.get("type") not in (None, 0) or "name" in v}
    rooms[str(room)] = {"type": room_type, "index": _type_index(model, room, room_type),
                        **({"roomID": r["unique_id"]} if r["unique_id"] else {})}
    inverse = mapdata.inverse(model, "nsr", [int(k) for k in rooms])
    return {"nsr": dict(sorted(rooms.items(), key=lambda kv: int(kv[0]))), "mapid": map_id}, _with_map(inverse, map_id)


def set_room_hidden(model, map_id, room, hidden):
    _room(model, room)
    _need(type(hidden) is bool, "hidden must be true or false")
    now = set(model["hidden"] or ())
    new = sorted(now | {room} if hidden else now - {room})
    return {"delsr": new, "mapid": map_id}, _with_map(mapdata.inverse(model, "delsr"), map_id)


def _box(v):
    """[min x, min y, max x, max y] of the first four values, as mapdata shows a rect; None when not numbers."""
    if not (isinstance(v, list) and len(v) >= 4 and all(type(n) in (int, float) for n in v[:4])):
        return None
    return [min(v[0], v[2]), min(v[1], v[3]), max(v[0], v[2]), max(v[1], v[3])]


def _new_list(items, current, rule, what):
    """The list to send. An item equal to the first values of a current item (for a box: its sorted corners, as
    mapdata shows it) is that raw item, which keeps angles and the values the robot adds; any other item is ints,
    padded with 0 (a new rect's angle)."""
    limit, sizes, pad, box = rule
    _need(isinstance(items, list) and len(items) <= limit, f"{what}: a list of at most {limit} items")
    out = []
    for i in items:
        _need(isinstance(i, list) and len(i) >= min(sizes), f"{what}: items are lists of ints")
        old = next((c for c in current if isinstance(c, list) and (
            c[:len(i)] == i or (box and len(i) == 4 and _box(i) is not None and _box(c) == _box(i)))), None)
        if old is None:
            _need(len(i) in sizes and all(_int(v) for v in i), f"{what}: items are {' or '.join(map(str, sizes))} ints")
            old = i + [0] * (pad - len(i))
        out.append(old)
    return out


def _set_lists(model, kind, rules, changes):
    """kind "vw" or "vws": the named lists replaced, every other key as read."""
    _need(changes, "nothing to change")
    inverse = mapdata.inverse(model, kind)
    if inverse is None:
        return None, None
    now = inverse[kind]
    return {kind: {**now, **{k: _new_list(v, now[k], rules[k], k) for k, v in changes.items()}}}, inverse


def set_zones(model, changes):
    """changes: {"line"|"rect"|"mop": [[x0, y0, x1, y1(, angle)], ...]}; every other vw key as read."""
    return _set_lists(model, "vw", VW, changes)


def set_thresholds(model, changes):
    """changes: {"vwsl"|"npthrsd": [[x0, y0, x1, y1]], "ramp": [[x0, y0, x1, y1(, angle)]]} (map.md
    SillAndRampPage); every other vws key (pthrsd, cliff) as read."""
    return _set_lists(model, "vws", VWS, changes)


def set_curtains(model, lines):
    inverse = mapdata.inverse(model, "curtain")
    if inverse is None:
        return None, None
    return {"curtain": {"line": _new_list(lines, inverse["curtain"]["line"], CURTAINS, "lines")}}, inverse


def set_low_lying(model, areas):
    """asa: the drawn areas, 8-value quads; hide_sneak always as read (map.md EditSneakAreaPage)."""
    inverse = mapdata.inverse(model, "asa")
    if inverse is None:
        return None, None
    return {"asa": _new_list(areas, inverse["asa"], LOW_LYING, "areas"), "hide_sneak": inverse["hide_sneak"]}, inverse


def _bits(v, n):
    return isinstance(v, list) and len(v) == n and all(type(b) is int and b in (0, 1) for b in v)


def carpet_item(spec):
    """A new addcpt item, the app's form (map.md carpet_CarpetEditPage): [x0, y0, x1, y1 | cx, cy, rx, ry, id -1
    (robot assigns), shape, type]; with tassels the app writes slots 8-12 and leaves 7 empty (null). Live 06/12: both
    forms stored, kept as 8 values [.., id, shape, type, 0] (tassels dropped); 13 values with a 0 in slot 7 were not."""
    _need(isinstance(spec, dict) and {"shape", "coords", "type"} <= set(spec) <= {
        "shape", "coords", "type", "tassels", "tassel_length"}, "a carpet is {shape, coords, type, tassels?, "
          "tassel_length?}")
    shape, coords = CARPET_SHAPES.get(spec["shape"]) if isinstance(spec["shape"], str) else None, spec["coords"]
    _need(shape is not None, "shape must be rect or ellipse")
    _need(isinstance(coords, list) and len(coords) == 4 and all(_int(v) for v in coords)
          and (shape == 0 or min(coords[2:]) > 0), "coords: 4 ints (ellipse: cx, cy, rx, ry with rx, ry > 0)")
    _need(type(spec["type"]) is int and spec["type"] in CARPET_TYPES, "type must be 5, 6 or 7")
    tassels, length = spec.get("tassels", [0, 0, 0, 0]), spec.get("tassel_length", 0)
    _need(_bits(tassels, 4), "tassels: 4 values, 0 or 1")
    _need(type(length) is int and length in TASSEL_LENGTHS, "tassel_length must be 0, 2 or 5")
    item = [*coords, -1, shape, spec["type"]]
    return item + [None, *tassels, length] if length or any(tassels) else item


def set_carpets(model, add, remove):
    """cpt with addcpt = the added carpets as read, minus `remove` (their ids), plus `add`; nocpt as read."""
    inverse = mapdata.inverse(model, "cpt")
    _need(inverse is not None, "the current value is unknown, so this edit could not be undone", 409)
    now = inverse["cpt"]["addcpt"]
    ids = {c[4] for c in now if isinstance(c, list) and len(c) > 4 and _int(c[4])}
    _need(isinstance(remove, list) and all(_int(i, 0) and i in ids for i in remove), "remove: ids of added carpets")
    _need(isinstance(add, list) and (add or remove), "nothing to change")
    kept = [c for c in now if not (isinstance(c, list) and len(c) > 4 and c[4] in remove)]
    new = kept + [carpet_item(s) for s in add]
    _need(len(new) <= CARPETS, f"at most {CARPETS} added carpets")
    return {"cpt": {"addcpt": new, "nocpt": inverse["cpt"]["nocpt"]}}, inverse


def set_carpet_masks(model, masks):
    """cpt with nocpt = rectangles that hide detected carpets [inferred from T map.py:2219-2235]; addcpt as read."""
    inverse = mapdata.inverse(model, "cpt")
    _need(inverse is not None, "the current value is unknown, so this edit could not be undone", 409)
    nocpt = _new_list(masks, inverse["cpt"]["nocpt"], CARPET_MASKS, "masks")
    return {"cpt": {"addcpt": inverse["cpt"]["addcpt"], "nocpt": nocpt}}, inverse


def set_carpet_cleanset(current, items):
    """carpetcleanset with only the changed carpets [T device.py:7549, map.py:3239-3264]; current: the map's list.
    Item [from 0 detected / 1 added / 2 room, carpet id, type, bits 1 first, 2 boost, 4 fine, 8 side brush, 16
    raise (-1 = default)] (map.md SingleCarpetSetPageV3). Only carpets the list already holds."""
    _need(isinstance(current, list), "the carpet settings of this map are unknown (not in the saved or live map)", 409)
    _need(isinstance(items, list) and items and len(items) <= CARPETS + MAX_ITEMS, "carpets: a list of items")
    old = []
    for i in items:
        _need(isinstance(i, list) and len(i) == 4 and all(_int(v) for v in i) and i[0] in CLEANSET_FROM
              and i[2] in CLEANSET_TYPES and -1 <= i[3] <= 31, "items are [from 0-2, id, type 1/2/3/6/7, bits 0-31]")
        was = next((c for c in current if isinstance(c, list) and c[:2] == i[:2]), None)
        _need(was is not None, f"carpet {i[0]}/{i[1]} has no settings on this map")
        old.append(was)
    return {"carpetcleanset": items}, {"carpetcleanset": old}


def _num(v, lo=-MAX_COORD, hi=MAX_COORD):
    """A finite int or float in range (the robot stores x, y, angle and scale as floats; NaN fails the range)."""
    return type(v) in (int, float) and lo <= v <= hi


def _furniture_rows(model):
    """The saved map's funiture_info rows (furniture.md §3); 409 when absent (v1 branch, not built) or unreadable.
    Rows are addressed by index: fids repeat (every robot row read live had fid 0)."""
    rows = (model["raw"] or {}).get("funiture_info")
    _need(rows is not None, "this map has no funiture_info: the app's v1 furniture form is not supported", 409)
    _need(isinstance(rows, list) and all(isinstance(r, list) and len(r) >= 15 and _int(r[0], 0, 2 ** 31 - 1)
                                         and type(r[1]) is int and all(_num(r[i]) for i in (3, 4, 6, 7, 9))
                                         and r[13] in (UNCHANGED, CHANGED, 2, DELETED) for r in rows),
          "the furniture list cannot be read", 409)
    return rows


def _catalogue_size(ftype, angle):
    _, w, h = mapdata.FURNITURE[ftype]
    return (h, w) if angle % 180 else (w, h)


def _place(spec, required, ftype, angle, size):
    """(x, y, w, h, angle) of an add or move item. size: the current (w, h) at `angle`. A quarter turn swaps w and h
    (the app's rotate button, furniture.md §1); a given w or h must be 0.5x to 2x the catalogue size at the new angle
    [inferred: at 90/270 the limits swap too]."""
    _need(isinstance(spec, dict) and set(required) <= set(spec) <= set(required) | {"w", "h", "angle"},
          f"furniture items are {{{', '.join(required)}, w?, h?, angle?}}")
    _need(_num(spec["x"]) and _num(spec["y"]), "x and y must be numbers")
    new = spec.get("angle", angle)
    _need(type(new) is int and new in ROTATIONS, "angle must be 0, 90, 180 or 270")
    w, h = size if (new - angle) % 180 == 0 else size[::-1]
    for key, base in zip(("w", "h"), _catalogue_size(ftype, new)):
        _need(key not in spec or _int(spec[key], (base + 1) // 2, 2 * base), f"{key}: 0.5x to 2x the catalogue size")
    return spec["x"], spec["y"], spec.get("w", w), spec.get("h", h), new


def _moved(r, x, y, w, h, angle):
    """r[:13] with the new geometry; a value equal to the one read keeps its form (the robot's 90.0 stays 90.0)."""
    new = list(r[:13])
    for k, v in zip((6, 7, 3, 4, 9), (x, y, w, h, angle)):
        if v != new[k]:
            new[k] = v
    return new


def _furniture_list(rows, moved, gone, added):
    """The full mapfurniture_v2 list (furniture.md §1-2). rows: as read; moved {index: r[:13] with the new geometry};
    gone: indexes; added: 13-value rows. Unchanged rows go out exactly as read, slots 0-14 (slot 15, inHideArea, is
    never sent). A moved row goes out in place with editType 1 / isCurrentEdit 1; when the row read was editType 0
    the app also appends a copy of it with editType 3 (@44496082), when it was 1 (every live robot row) it does not.
    A removed row stays with editType 3. Added rows: editType 1 / isCurrentEdit 1."""
    sent, tail = [], []
    for i, r in enumerate(rows):
        if i in gone:
            sent.append([*r[:13], DELETED, r[14]])
        elif i in moved:
            sent.append([*moved[i], CHANGED, 1])
            if r[13] == UNCHANGED:
                tail.append([*r[:13], DELETED, r[14]])
        else:
            sent.append(list(r[:15]))
    sent += [[*a, CHANGED, 1] for a in added] + tail
    _need(len(sent) <= MAX_FURNITURE, f"at most {MAX_FURNITURE} furniture rows, delete rows included")
    return sent


def set_furniture(model, add, move, remove, read=None):
    """({"mapfurniture_v2": the full list}, the undo record). move/remove ids are indexes in funiture_info; `read` is
    that list as the caller read it (required with move or remove, 409 when /9 changed since: an index from an older
    read could hit another row). An added item gets the smallest fid no row uses, room 0, the catalogue size,
    scale 1. A rotate-only change goes out as editType 1 (the app sends 0 [inferred: whether the robot applies a
    rotated row sent as 0 is unknown]). Types outside 1-25 and rows already editType 3 are echoed, never edited.
    The undo record holds the list as read and what changed; furniture_undo builds the undo from the list the robot
    holds then."""
    rows = _furniture_rows(model)
    _need(isinstance(add, list) and isinstance(move, list) and isinstance(remove, list) and (add or move or remove),
          "nothing to change")
    if move or remove or read is not None:
        _need(read is not None, "move and remove need read: the funiture_info list their ids index")
        _need(read == rows, "the robot's furniture list changed since the page read it: press "
                                "\"Discard furniture changes\", then make them again", 409)

    def target(i):
        _need(_int(i, 0, len(rows) - 1), f"no furniture row {i!r}")
        _need(rows[i][1] in mapdata.FURNITURE and rows[i][13] != DELETED, f"furniture row {i} cannot be edited")
        return i

    moved = {}
    for m in move:
        i = target(m.get("id") if isinstance(m, dict) else None)
        r = rows[i]
        _need(r[9] in ROTATIONS, f"furniture row {i} has an angle the app never sends", 409)
        moved[i] = _moved(r, *_place(m, ("id", "x", "y"), r[1], int(r[9]), (r[3], r[4])))
    gone = {target(i) for i in remove}
    _need(len(moved) + len(gone) == len(set(moved) | gone) == len(move) + len(remove),
          "each id may be moved or removed once")
    used, added = {r[0] for r in rows}, []
    for a in add:
        _need(isinstance(a, dict) and type(a.get("type")) is int and a["type"] in mapdata.FURNITURE,
              "type must be 1 to 25")
        x, y, w, h, angle = _place(a, ("type", "x", "y"), a["type"], 0, _catalogue_size(a["type"], 0))
        fid = min(set(range(len(used) + 1)) - used)  # calculateId: the smallest id not in use (furniture.md §1)
        used.add(fid)
        added.append([fid, a["type"], 0, w, h, 0, x, y, 0, angle, 0, 0, 1])
    sent = _furniture_list(rows, moved, gone, added)
    return {FURNITURE_KEY: sent}, {"read": rows, "added": added, "removed": [rows[i] for i in sorted(gone)],
                                   "moved": [[rows[i], new] for i, new in moved.items()]}


def _same(a, b):
    """fid, type, w, h, x, y and angle within FURNITURE_TOLERANCE; room (the robot fills it) and slots 12-15 aside."""
    return a[:2] == b[:2] and all(abs(a[k] - b[k]) <= FURNITURE_TOLERANCE for k in (3, 4, 6, 7, 9))


def _find(rows, row, taken, deleted):
    """Index of the first row not taken that is `_same` as row and is (deleted) or is not an editType-3 row."""
    i = next((i for i, r in enumerate(rows) if i not in taken and (r[13] == DELETED) == deleted and _same(r, row)),
             None)
    if i is not None:
        taken.add(i)
    return i


def furniture_undo_fits(rows, sent):
    """True when the robot's rows are what `sent` should have produced: the same rows, editType-3 rows left out on
    both sides (whether the robot drops a deleted row or keeps it as 3 is unknown), compared by _same."""
    live, want, taken = [r for r in rows if r[13] != DELETED], [r for r in sent if r[13] != DELETED], set()
    return len(live) == len(want) and all(_find(live, w, taken, False) is not None for w in want)


def furniture_undo(rows, record):
    """The mapfurniture_v2 list that undoes `record` (set_furniture's) on the robot's current rows: an added row
    becomes editType 3, a removed row comes back with editType 1 / 1 (in place when the robot kept it as 3, else
    appended), a moved row moves back by the move rule of _furniture_list. 409 when a row is not found."""
    _need(isinstance(record, dict) and {"added", "removed", "moved"} <= set(record), "this edit has no inverse", 409)
    lost = "the robot's furniture list does not match this edit: restore from the vault instead"
    taken, moved, gone, back = set(), {}, set(), []
    for a in record["added"]:
        i = _find(rows, a, taken, False)
        _need(i is not None, lost, 409)
        gone.add(i)
    for old, new in record["moved"]:
        i = _find(rows, new, taken, False)
        _need(i is not None, lost, 409)
        moved[i] = _moved(rows[i], old[6], old[7], old[3], old[4], old[9])
    for d in record["removed"]:
        i = _find(rows, d, taken, True)
        if i is None:
            back.append(list(d[:13]))
        else:
            moved[i] = list(rows[i][:13])  # editType 3 -> 1 in place; no copy (the row read is not editType 0)
    return _furniture_list(rows, moved, gone, back)


def _span(s, vertical):
    """(position, low end, high end) of an axis-parallel Segment."""
    a, b = ("y0", "y1") if vertical else ("x0", "x1")
    return s["x0" if vertical else "y0"], min(s[a], s[b]), max(s[a], s[b])


def reset_walls(model):
    """The wall editor's reset: every moved wall and door back to where the robot drew it, as [stored 4, stored 4]
    (the app clears its edited coordinates and its save sends the changed items; walls FACTS.md, re-album Q3).
    Hidden rooms are left alone, as in a move. (payload, inverse); the inverse carries the coords before."""
    plan, hidden = model["floor_plan"], set(model["hidden"] or ())
    _need(plan is not None, "this map has no readable floor plan (walls_info)", 409)

    def at(s):
        return [s["x0"], s["y0"], s["x1"], s["y1"]]
    rooms = [(x["id"], [w for w in x["walls"] if at(w) != w["orig"]]) for x in plan["rooms"] if x["id"] not in hidden]
    doors = [d for d in plan["doors"] if at(d) != d["orig"]]
    _need(any(ws for _, ws in rooms) or doors, "no wall or door is moved", 409)

    def info(coords):
        return {"wallInfoV3": [{"i": i, "w": [w["orig"] + coords(w) for w in ws]} for i, ws in rooms if ws],
                "doorInfoV3": [d["orig"] + coords(d) for d in doors]}
    return info(lambda s: s["orig"]), info(at)


def move_wall(model, room, wall, position):
    """WallEditPage's wall move (walls FACTS.md): (payload, inverse). Both list [stored 4, coords 4] items of the
    changed walls and doors only; the inverse carries the coords before the edit."""
    plan, hidden = model["floor_plan"], set(model["hidden"] or ())
    _need(plan is not None, "this map has no readable floor plan (walls_info)", 409)
    r = next((r for r in plan["rooms"] if _int(room, 1, 255) and r["id"] == room and room not in hidden), None)
    _need(r is not None, "room is not on the floor plan, or is hidden")
    _need(isinstance(wall, list) and len(wall) == 4 and all(_int(v) for v in wall), "wall: its 4 stored coordinates")
    s = next((w for w in r["walls"] if w["orig"] == wall), None)
    _need(s is not None, "wall is not in this room")
    vertical = wall[0] == wall[2]  # the app's test, on the stored coords
    xy = (s["x0"], s["y0"], s["x1"], s["y1"])
    _need((vertical or wall[1] == wall[3]) and (s["x0"] == s["x1"]) == vertical and xy[:2] != xy[2:],
          "only a straight horizontal or vertical wall can move")
    pos, lo, hi = _span(s, vertical)

    def same(w):
        return (w["x0"], w["y0"], w["x1"], w["y1"]) in (xy, xy[2:] + xy[:2])
    visible = [x for x in plan["rooms"] if x["id"] not in hidden]
    stops = sorted({_span(w, vertical)[0] for x in visible for w in x["walls"] if not same(w)
                    and (w["orig"][0] == w["orig"][2]) == vertical and _span(w, vertical)[1] < hi
                    and lo < _span(w, vertical)[2]})
    low = high = None  # the app's range: the nearest stop on each side (it may reach a stop, not pass it)
    if stops and pos <= stops[0]:
        high = stops[0]
    elif stops and pos >= stops[-1]:
        low = stops[-1]
    elif stops:
        i = next(i for i, c in enumerate(stops) if pos < c)
        low, high = stops[i - 1], stops[i]
    stored = wall[0] if vertical else wall[1]
    low = stored - WALL_REACH if low is None else low
    high = stored + WALL_REACH if high is None else high
    _need(type(position) is int and low <= position <= high, f"position must be an int from {low} to {high}")
    _need(position != pos, "the wall is already there")
    _need(position in (stored, low, high) or (position - pos) % WALL_STEP == 0 or (position - stored) % WALL_STEP == 0,
          f"the app moves a wall in {WALL_STEP} mm steps from where it is or where it was stored")

    axis = 0 if vertical else 1
    now = {(n, i): [w["x0"], w["y0"], w["x1"], w["y1"]] for n, x in enumerate(plan["rooms"])
           for i, w in enumerate(x["walls"])}
    new = {k: list(v) for k, v in now.items()}
    for n, x in enumerate(plan["rooms"]):
        if x["id"] in hidden:
            continue
        for i, w in enumerate(x["walls"]):
            if same(w):  # this wall's both ends, the previous wall's end, the next wall's begin
                for j, ends in ((i, (0, 2)), (i - 1, (2,)), (i + 1, (0,))):
                    for e in ends:
                        new[n, j % len(x["walls"])][e + axis] = position
    doors = [d for d in plan["doors"] if (d["x0"] == d["x1"]) == vertical and _span(d, vertical)[0] == pos
             and lo <= _span(d, vertical)[1] and _span(d, vertical)[2] <= hi]

    def walls_info(coords):
        rooms = [{"i": x["id"], "w": [w["orig"] + coords[n, i] for i, w in enumerate(x["walls"])
                                      if new[n, i] != now[n, i]]} for n, x in enumerate(plan["rooms"])]
        return [x for x in rooms if x["w"]]
    door = doors[-1] if doors else None  # the app keeps the last door it finds on the wall
    old = [door["x0"], door["y0"], door["x1"], door["y1"]] if door else None
    moved = [position if k % 2 == axis else v for k, v in enumerate(old)] if door else None
    return ({"wallInfoV3": walls_info(new), "doorInfoV3": [door["orig"] + moved] if door else []},
            {"wallInfoV3": walls_info(now), "doorInfoV3": [door["orig"] + old] if door else []})


def set_router(model, x, y):
    _need(_int(x) and _int(y), "x and y must be ints")
    return {"wrp": [x, y]}, mapdata.inverse(model, "wrp")


def rename_map(saved, map_id, name):
    return {"nrism": {str(map_id): {"name": _text(name)}}}, mapdata.inverse_map_list(saved, "nrism", map_id)


def rotate_map(saved, map_id, rotation):
    _need(type(rotation) is int and rotation in ROTATIONS, "rotation must be 0, 90, 180 or 270")
    return {"smra": {str(map_id): {"ra": rotation}}}, mapdata.inverse_map_list(saved, "smra", map_id)


def select_map(saved, map_id):
    return {"sm": {}, "mapid": map_id}, mapdata.inverse_map_list(saved, "sm", map_id)


# ---- provider ---------------------------------------------------------------------------------------------------

def _route(fn):
    async def handler(ctx, req, body):
        try:
            return 200, {"ok": True, **await fn(ctx, body if body is not None else {})}, {}
        except Refused as e:
            return e.status, {"ok": False, "error": e.error}, {}
    return handler


class MapEdit:
    name = "mapedit"
    poll = ()
    commands = {}

    def __init__(self, guard, store, vault, saved_file, live_frame, advertise_host, upload_port,
                 destructive_enabled=False, clock=time.monotonic, sleep=asyncio.sleep):
        """saved_file(): path of upload /9 or None. live_frame(): newest live frames.Frame or None."""
        self.guard, self.store, self.vault = guard, store, vault
        self._saved_file, self._live_frame, self._sleep, self._clock = saved_file, live_frame, sleep, clock
        self._vault_url = f"http://{advertise_host}:{upload_port}/mapvault/"
        self.destructive_enabled = destructive_enabled
        self._last = None  # (/9 stat key, clock) when the last class R edit or undo went out
        r, x = "/api/mapedit/", "/api/mapedit/x/"
        self.routes = {
            ("POST", r + "room/rename"): (_route(self._rename_room), "ha"),
            ("POST", r + "room/type"): (_route(self._room_type), "ha"),
            ("POST", r + "room/hidden"): (_route(self._room_hidden), "ha"),
            ("POST", r + "zones"): (_route(self._zones), "ha"),
            ("POST", r + "thresholds"): (_route(self._thresholds), "ha"),
            ("POST", r + "curtains"): (_route(self._curtains), "ha"),
            ("POST", r + "low_lying"): (_route(self._low_lying), "ha"),
            ("POST", r + "carpets"): (_route(self._carpets), "ha"),
            ("POST", r + "carpets/masks"): (_route(self._carpet_masks), "ha"),
            ("POST", r + "carpets/cleanset"): (_route(self._carpet_cleanset), "ha"),
            ("GET", r + "multi_floor"): (_route(self._multi_floor_state), "ha"),
            ("POST", r + "furniture"): (_route(self._furniture), "ha"),
            ("POST", r + "floor_plan/wall"): (_route(self._move_wall), "ha"),
            ("POST", r + "floor_plan/reset"): (_route(self._reset_walls), "ha"),
            ("POST", r + "select"): (_route(self._select), "ha"),
            ("POST", r + "router"): (_route(self._router), "ha"),
            ("POST", r + "map/rename"): (_route(self._map_rename), "ha"),
            ("POST", r + "map/rotate"): (_route(self._map_rotate), "ha"),
            ("POST", r + "map/select"): (_route(self._map_select), "ha"),
            ("GET", r + "edits"): (_route(self._edits_route), "ha"),
            ("POST", r + "undo"): (_route(self._undo), "ha"),
            ("POST", "/api/mapvault/backup"): (_route(self._backup), "ha"),
            ("GET", "/api/mapvault"): (_route(self._vault_list), "ha"),
            ("POST", x + "merge"): (_route(self._x_merge), "ingress"),
            ("POST", x + "split"): (_route(self._x_split), "ingress"),
            ("POST", x + "delete"): (_route(self._x_delete), "ingress"),
            ("POST", x + "temp"): (_route(self._x_temp), "ingress"),
            ("POST", x + "restore"): (_route(self._x_restore), "ingress"),
            ("POST", x + "mapping"): (_route(self._x_mapping), "ingress"),
            ("POST", x + "multi_floor"): (_route(self._multi_floor), "ingress"),
        }
        self.send_commands = {"selected_map": self._command(self._map_select),
                              "map_rotation": self._command(self._map_rotate)}

    def configs(self, ctx):
        return ()

    def states(self, ctx):
        return {}

    @staticmethod
    def _command(fn):
        async def handler(ctx, params):
            try:
                await fn(ctx, params)
            except Refused as e:
                log.info("map edit command refused: %s", e.error)
        return handler

    # ---- reads ----

    def _saved(self):
        """(saved list, /9 bytes, stat key); Refused when there is no /9 yet."""
        path = self._saved_file()
        try:
            st = path.stat()
            data = path.read_bytes()
        except (AttributeError, OSError):
            raise Refused(409, "no saved map list yet (upload /9)") from None
        return mapdata.saved_maps(data), data, (st.st_mtime_ns, st.st_size)

    @staticmethod
    def _entry(saved, map_id, selected=False):
        entry = next((m for m in saved["maps"] if m["map_id"] == _map_id(map_id)), None)
        _need(entry is not None, "map is not in the saved list")
        _need(not selected or entry["selected"], "only the selected map can be edited this way: select it first", 409)
        return entry

    @staticmethod
    def _model(entry):
        _need(entry["frame"] is not None, "the saved map cannot be decoded", 409)
        return mapdata.from_frame(entry["frame"])

    def _temporary(self):
        """True/False from the newest live frame tail [T map.py:4403-4407]; None when there is none."""
        frame = self._live_frame()
        if frame is None:
            return None
        tail = mapimg.tail_json(frame)
        return tail.get("suw") in (5, 6) and tail.get("fsm") is None

    def _journal(self):
        f = self.store.root / JOURNAL
        out = []
        for raw in f.read_bytes().splitlines() if f.exists() else ():
            try:
                rec = json.loads(raw)
            except ValueError:
                continue  # torn line from a crash mid-append
            if isinstance(rec, dict):
                out.append(rec)
        # rooms.py (F6) writes id-less lines to the same journal: they are not ours to undo (audit 05/12)
        out = [r for r in out if "kind" not in r or type(r.get("id")) is int]
        self._next_id = 1 + max((r["id"] for r in out if "kind" in r), default=0)  # void edits keep their id
        void = {r["void"] for r in out if "void" in r}  # journaled, then not accepted by the robot
        edits = [r for r in out if "kind" in r and r.get("id") not in void]
        last = max((i for i, r in enumerate(out) if "barrier" in r), default=0)
        sealed = {r["id"] for r in out[:last] if "kind" in r}  # a class X op replaced the map after these
        return edits, {r["undo"] for r in out if "undo" in r}, sealed

    def _append(self, rec):
        store_mod._append_line(self.store.root / JOURNAL, _compact(rec).encode())

    # ---- class R ----

    async def _r_edit(self, ctx, kind, map_id, payload, inverse, base):
        _need(inverse is not None, "the current value is unknown, so this edit could not be undone", 409)
        _need(self._temporary() is not True, "a temporary map is open", 409)
        _need(self._last is None or self._last[0] != base or self._clock() - self._last[1] >= STALE_AFTER,
              "waiting for the robot to upload the edited map; try again in a moment", 409)
        self._journal()
        rid = self._next_id
        self._append({"id": rid, "t": int(time.time()), "kind": kind, "map_id": map_id, "sent": payload,
                      "inverse": inverse})  # before sending: the inverse is never lost
        try:
            result = _check(await ctx.call("action", edit_params(payload)), edit=True)
        except BaseException:
            self._append({"void": rid})
            raise
        self._last = (base, self._clock())
        log.info("map edit %d (%s) sent", rid, kind)
        return {"id": rid, "result": result}

    async def _tail_edit(self, ctx, body, keys, build, kind):
        _keys(body, ("map_id",) + keys)
        saved, _, base = self._saved()
        model = self._model(self._entry(saved, body["map_id"], selected=True))
        payload, inverse = build(model)
        out = await self._r_edit(ctx, kind, body["map_id"], payload, inverse, base)
        if kind in NO_UPLOAD_KINDS:
            await self._nudge(ctx, model)
        return out

    async def _nudge(self, ctx, model):
        """Unchanged vws write after an edit the robot keeps without uploading /9 again (live 06/12: asa stored, no
        /9 until the next map write; an unchanged vws write is followed by /9 within a second). Never fails the edit."""
        echo = mapdata.inverse(model, "vws") if isinstance((model.get("raw") or {}).get("vws"), dict) else None
        if echo is None:
            log.info("no vws on this map: /9 not refreshed after the edit")
            return
        try:
            # own limiter key: the edit just used 6/2's one-per-second slot
            _check(await ctx.call("action", edit_params(echo), key="map_refresh"), edit=True)
        except Exception as e:  # the edit itself went through; only the map refresh is lost
            log.warning("map refresh write failed: %s", type(e).__name__)

    async def _rename_room(self, ctx, body):
        return await self._tail_edit(ctx, body, ("room", "name"), lambda m: rename_room(
            m, body["map_id"], body["room"], body["name"]), "rename_room")

    async def _room_type(self, ctx, body):
        return await self._tail_edit(ctx, body, ("room", "type"), lambda m: set_room_type(
            m, body["map_id"], body["room"], body["type"]), "set_room_type")

    async def _room_hidden(self, ctx, body):
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)  # [T device.py:7633-7634]
        return await self._tail_edit(ctx, body, ("room", "hidden"), lambda m: set_room_hidden(
            m, body["map_id"], body["room"], body["hidden"]), "hide_room" if body.get("hidden") else "show_room")

    async def _named_lists(self, ctx, body, names, build, kind):
        _keys(body, ("map_id",), tuple(names))
        changes = {names[k]: v for k, v in body.items() if k in names}
        return await self._tail_edit(ctx, body, tuple(k for k in names if k in body),
                                     lambda m: build(m, changes), kind)

    async def _zones(self, ctx, body):
        return await self._named_lists(ctx, body, {"walls": "line", "no_go": "rect", "no_mop": "mop"}, set_zones,
                                       "zones")

    async def _thresholds(self, ctx, body):
        return await self._named_lists(ctx, body, {"passable": "vwsl", "impassable": "npthrsd", "ramps": "ramp"},
                                       set_thresholds, "thresholds")

    async def _curtains(self, ctx, body):
        return await self._tail_edit(ctx, body, ("lines",), lambda m: set_curtains(m, body["lines"]), "curtains")

    async def _low_lying(self, ctx, body):
        return await self._tail_edit(ctx, body, ("areas",), lambda m: set_low_lying(m, body["areas"]), "low_lying")

    async def _carpets(self, ctx, body):
        _keys(body, ("map_id",), ("add", "remove"))
        return await self._tail_edit(ctx, body, tuple(k for k in ("add", "remove") if k in body), lambda m: set_carpets(
            m, body.get("add", []), body.get("remove", [])), "carpets")

    async def _carpet_masks(self, ctx, body):
        return await self._tail_edit(ctx, body, ("masks",), lambda m: set_carpet_masks(m, body["masks"]),
                                     "carpet_masks")

    async def _carpet_cleanset(self, ctx, body):
        def build(model):
            current = model["carpet_cleanset"]
            live = self._live_frame() if current is None else None
            if live is not None:
                current = mapdata.live_carpet_cleanset(live, body["map_id"])
            return set_carpet_cleanset(current, body["carpets"])
        return await self._tail_edit(ctx, body, ("carpets",), build, "carpet_cleanset")

    async def _furniture(self, ctx, body):
        keys = ("add", "move", "remove", "read")
        _keys(body, ("map_id",), keys)
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)  # furniture.md §4 (stop dialog)
        return await self._tail_edit(ctx, body, tuple(k for k in keys if k in body),
                                     lambda m: set_furniture(m, body.get("add", []), body.get("move", []),
                                                             body.get("remove", []), body.get("read")), "furniture")

    async def _select(self, ctx, body):
        """Select one of the saved maps: 6/2 {"sm": {}, "mapid"} (PROTOCOL §9), the app's map list with multi-floor
        on. Live 06/12: the saved list showed the other map selected within seconds. Not while a task is open."""
        _keys(body, ("map_id",))
        maps = self._saved()[0]["maps"]
        _need(type(body["map_id"]) is int and any(m["map_id"] == body["map_id"] for m in maps),
              "no saved map with this id", 404)
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)
        reply = await ctx.call("action", edit_params({"sm": {}, "mapid": body["map_id"]}))
        result = _check(reply)
        self._remember_selection(body["map_id"])
        log.info("saved map %d selected", body["map_id"])
        return {"result": result}

    def _remember_selection(self, map_id):
        """After a switch the robot answers code 0 but a Dreame r2338a (fw 4.3.9) does not upload /9 again, so the
        stored list keeps the old curr_id: the page showed the old map selected and the camera, the current room and
        the room settings followed it. Put the choice into the stored copy; the next upload from the robot replaces
        the file. Never fails the switch."""
        try:
            path = self._saved_file()
            doc = json.loads(path.read_bytes())
            if not isinstance(doc, dict) or doc.get("curr_id") is None:
                return
            doc["curr_id"] = str(map_id) if isinstance(doc["curr_id"], str) else map_id
            self.store.write_atomic(str(path.relative_to(self.store.root.resolve())),
                                    json.dumps(doc, separators=(",", ":")).encode())
        except (AttributeError, OSError, ValueError) as e:
            log.warning("saved map list not updated after the switch: %s", type(e).__name__)

    async def _reset_walls(self, ctx, body):
        _keys(body, ("map_id",))
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)
        return await self._tail_edit(ctx, body, (), reset_walls, "reset_walls")

    async def _move_wall(self, ctx, body):
        _keys(body, ("map_id", "room", "wall", "position"))
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)  # the app's stop dialog
        return await self._tail_edit(ctx, body, ("room", "wall", "position"), lambda m: move_wall(
            m, body["room"], body["wall"], body["position"]), "move_wall")

    async def _router(self, ctx, body):
        _need(not entities.task_open(ctx.cache), "not while a task is open", 409)  # [T device.py:6455-6456]
        return await self._tail_edit(ctx, body, ("x", "y"), lambda m: set_router(m, body["x"], body["y"]), "router")

    async def _list_edit(self, ctx, body, keys, build, kind, optional=()):
        _keys(body, keys, optional)
        saved, _, base = self._saved()
        map_id = body.get("map_id")
        if map_id is None:
            map_id = next((m["map_id"] for m in saved["maps"] if m["selected"]), None)
            _need(map_id is not None, "no map is selected")
        self._entry(saved, map_id)
        payload, inverse = build(saved, map_id)
        return await self._r_edit(ctx, kind, map_id, payload, inverse, base)

    async def _map_rename(self, ctx, body):
        return await self._list_edit(ctx, body, ("map_id", "name"), lambda s, i: rename_map(s, i, body["name"]),
                                     "rename_map")

    async def _map_rotate(self, ctx, body):
        return await self._list_edit(ctx, body, ("rotation",), lambda s, i: rotate_map(s, i, body["rotation"]),
                                     "rotate_map", optional=("map_id",))

    async def _map_select(self, ctx, body):
        return await self._list_edit(ctx, body, ("map_id",), select_map, "select_map")

    async def _edits_route(self, ctx, body):
        edits, undone, sealed = self._journal()
        return {"edits": [{**e, "undone": e.get("id") in undone, "sealed": e.get("id") in sealed}
                          for e in reversed(edits)]}

    async def _undo(self, ctx, body):
        _keys(body, (), ("id",))
        edits, undone, sealed = self._journal()
        todo = [e for e in edits if e.get("id") not in undone | sealed]
        _need(todo, "nothing to undo", 409)
        last = todo[-1]
        _need(body.get("id", last["id"]) == last["id"], "only the newest edit can be undone", 409)
        _need(isinstance(last.get("inverse"), dict), "this edit has no inverse", 409)
        _need(self._temporary() is not True, "a temporary map is open", 409)
        payload = last["inverse"]
        if last["kind"] == "furniture":  # built from the robot's rows now, never the journaled list
            saved, _, _ = self._saved()
            rows = _furniture_rows(self._model(self._entry(saved, last["map_id"], selected=True)))
            sent = (last.get("sent") or {}).get(FURNITURE_KEY)
            _need(isinstance(sent, list) and furniture_undo_fits(rows, sent), "the robot's furniture list does not "
                  "match this edit (not uploaded yet, or changed since): wait for /9, or restore from the vault", 409)
            payload = {FURNITURE_KEY: furniture_undo(rows, last["inverse"])}
        result = _check(await ctx.call("action", edit_params(payload)), edit=True)
        self._append({"undo": last["id"], "t": int(time.time())})
        path = self._saved_file()
        try:
            st = path.stat()
            self._last = ((st.st_mtime_ns, st.st_size), self._clock())
        except (AttributeError, OSError):
            pass
        log.info("map edit %s undone", last["id"])
        if last["kind"] in NO_UPLOAD_KINDS:
            saved, _, _ = self._saved()
            await self._nudge(ctx, self._model(self._entry(saved, last["map_id"], selected=True)))
        return {"id": last["id"], "result": result}

    # ---- vault ----

    async def _backup(self, ctx, body):
        _keys(body, ("map_id",))
        saved, data, _ = self._saved()
        self._entry(saved, body["map_id"], selected=True)
        try:
            return {"name": await self.vault.backup(ctx, body["map_id"], data, sleep=self._sleep)}
        except BackupFailed as e:
            raise Refused(409, f"backup failed: {e}") from None

    async def _vault_list(self, ctx, body):
        return {"entries": self.vault.entries()}

    # ---- class X ----

    @staticmethod
    def _confirm(body, expected):
        _need(body["confirm"] == expected, "confirm does not match the name")

    def _enabled(self):
        _need(self.destructive_enabled, NOT_PROVEN, 409)

    async def _preflight(self, ctx, temporary=False, multi_floor=None):
        """B3 step 5 from a fresh read; every needed value must be there (the predicates are false on unknowns).
        multi_floor: the refusal text when 6.7 must read 1, None when it need not."""
        needed = NEEDED + ((MULTI_FLOOR,) if multi_floor else ())
        items = await ctx.call("get_properties", [{"siid": s, "piid": p} for s, p in needed + OPTIONAL])
        c = {(i["siid"], i["piid"]): (i["value"], 0) for i in items or ()
             if isinstance(i, dict) and i.get("code") == 0 and "value" in i and "siid" in i and "piid" in i}
        missing = [f"{s}.{p}" for s, p in needed if (s, p) not in c]
        _need(not missing, f"could not read {', '.join(missing)}", 409)
        _need(entities.on_dock(c), "the robot must be on the dock", 409)
        _need(not entities.task_open(c), "a task is open", 409)
        _need(c[(6, 11)][0] != RUNNING, "a map restore is running", 409)
        _need(c[(6, 14)][0] != RUNNING, "a map backup is running", 409)
        _need(not multi_floor or c[MULTI_FLOOR][0] in (1, True), multi_floor, 409)
        state = self._temporary()
        _need(state is not None, NO_LIVE_FRAME, 409)
        _need(state == temporary, "this needs a temporary map" if temporary else "a temporary map is open", 409)

    async def _x_send(self, ctx, op, method, params, backup=None, snapshot=None, temporary=False,
                      multi_floor=None, archive=None, forgive=False):
        """Preflight, backup of map `backup` (None: none; forgive: go on when it fails), preflight again (the wait
        can last a minute), then one ticketed call. Restore: params for the vault `archive` of map `backup`."""
        served = None
        if op == "restore":  # issued first: the backup's pruning keeps an issued archive
            try:
                served = self.vault.issue(backup, archive)
            except ValueError:
                raise Refused(400, "no such archive in the vault for this map") from None
            params = restore_params(backup, self._vault_url + served)
        await self._preflight(ctx, temporary, multi_floor)
        kept = None
        if backup is not None:
            try:
                kept = await self.vault.backup(ctx, backup, snapshot, sleep=self._sleep)
            except BackupFailed as e:
                _need(forgive, f"backup failed: {e}", 409)
            await self._preflight(ctx, temporary, multi_floor)
        ticket = (X_KINDS[op], guard_mod.digest(method, params))
        self.guard.issue_edit(*ticket, name=served)
        try:
            reply = await ctx.call(method, params)
        finally:
            self.guard.revoke(*ticket)  # used or not, it never outlives this one call
        result = _check(reply, edit=method == "action" and (params.get("siid"), params.get("aiid")) == (6, 2))
        self._append({"barrier": op, "t": int(time.time())})  # older inverses no longer match the map
        log.info("class X map edit %s sent", op)
        return {"backup": kept, "result": result}

    def _map_x(self, body, keys, optional=()):
        """Enabled, body keys, the selected map entry, its /9 bytes."""
        self._enabled()
        _keys(body, keys + ("confirm",), optional)
        saved, data, _ = self._saved()
        return self._entry(saved, body["map_id"], selected=True), data

    @staticmethod
    def _no_backup(body):
        skip = body.get("no_backup", False)
        _need(type(skip) is bool, "no_backup must be true or false")
        return skip

    async def _x_merge(self, ctx, body):
        entry, data = self._map_x(body, ("map_id", "rooms"), ("no_backup",))
        model, rooms = self._model(entry), body["rooms"]
        _need(isinstance(rooms, list) and 2 <= len(rooms) <= MAX_MERGE and all(_int(r) for r in rooms)
              and len(set(rooms)) == len(rooms), f"rooms must be 2 to {MAX_MERGE} distinct room ids")
        first = [_room(model, r) for r in rooms][0]
        forgive = self._no_backup(body)
        self._confirm(body, first["name"])
        return await self._x_send(ctx, "merge", "action", edit_params(merge(entry["map_id"], *rooms)),
                                  entry["map_id"], data, forgive=forgive)

    async def _x_split(self, ctx, body):
        entry, data = self._map_x(body, ("map_id", "room", "line"), ("no_backup",))
        room, line = _room(self._model(entry), body["room"]), body["line"]
        _need(isinstance(line, list) and len(line) == 4 and all(_int(v) for v in line), "line must be 4 ints")
        forgive = self._no_backup(body)
        self._confirm(body, room["name"])
        return await self._x_send(ctx, "split", "action", edit_params(split(entry["map_id"], room["id"], line)),
                                  entry["map_id"], data, forgive=forgive)

    async def _x_delete(self, ctx, body):
        entry, data = self._map_x(body, ("map_id",))
        self._confirm(body, entry["name"] or f"Map {entry['map_id']}")
        return await self._x_send(ctx, "delete", "action", edit_params(delete(entry["map_id"])), entry["map_id"],
                                  data, multi_floor=DELETE_NEEDS)

    async def _x_restore(self, ctx, body):
        entry, data = self._map_x(body, ("map_id", "name"))
        self._confirm(body, entry["name"] or f"Map {entry['map_id']}")
        return await self._x_send(ctx, "restore", "set_properties", None, entry["map_id"], data, archive=body["name"])

    def _selected(self):
        """(selected map entry or None, /9 bytes or None); no /9 is not an error here."""
        try:
            saved, data, _ = self._saved()
        except Refused:
            return None, None
        return next((m for m in saved["maps"] if m["selected"]), None), data

    async def _x_temp(self, ctx, body):
        self._enabled()
        _keys(body, ("action", "confirm"), ("map_id",))
        action = body["action"]
        _need(action in CW and ("map_id" in body) == (action == "replace"), "action must be save, discard or "
              "replace (replace takes map_id)")
        if action == "replace":
            saved, data, _ = self._saved()
            entry = self._entry(saved, body["map_id"], selected=True)
            self._confirm(body, entry["name"] or f"Map {entry['map_id']}")
            backup = entry["map_id"]
        else:
            self._confirm(body, TEMP_NAME)
            entry, data = self._selected() if action == "save" else (None, None)
            backup = entry["map_id"] if entry else None
        return await self._x_send(ctx, "temp", "action", edit_params(temp(action, body.get("map_id"))), backup, data,
                                  temporary=True)

    async def _x_mapping(self, ctx, body):
        self._enabled()
        _keys(body, ("mode", "confirm"))
        _need(body["mode"] in MAPPING, "mode must be fast or clean")
        entry, data = self._selected()
        self._confirm(body, (entry["name"] or f"Map {entry['map_id']}") if entry else NEW_MAP)
        try:
            exists = bool(self._saved()[0]["maps"])
        except Refused:
            exists = True  # no /9 yet does not mean no map (PLAN3 §2)
        return await self._x_send(ctx, "mapping", "action", mapping_params(body["mode"]),
                                  entry["map_id"] if entry else None, data, multi_floor=MAPPING_NEEDS if exists else None)

    # ---- multi-floor 6.7 (R18) ----

    async def _multi_floor_state(self, ctx, body):
        items = await ctx.call("get_properties", [{"siid": MULTI_FLOOR[0], "piid": MULTI_FLOOR[1]}])
        item = next((i for i in items or () if isinstance(i, dict) and i.get("code") == 0 and "value" in i), None)
        try:
            maps = len(self._saved()[0]["maps"])
        except Refused:
            maps = None
        return {"on": None if item is None else item["value"] in (1, True), "maps": maps}

    async def _multi_floor(self, ctx, body):
        """6.7 on, or off only while the saved list holds exactly one map (PLAN3 §2 R18; T9)."""
        _keys(body, ("on",))
        _need(type(body["on"]) is bool, "on must be true or false")
        if not body["on"]:
            _need(len(self._saved()[0]["maps"]) == 1, "multi-floor can be turned off only while the robot holds "
                  "exactly one saved map", 409)
        params = [{"siid": MULTI_FLOOR[0], "piid": MULTI_FLOOR[1], "value": int(body["on"])}]
        ticket = ("multi_floor", guard_mod.digest("set_properties", params))
        self.guard.issue_edit(*ticket)
        try:
            reply = await ctx.call("set_properties", params)
        finally:
            self.guard.revoke(*ticket)
        log.info("multi-floor maps set %s", "on" if body["on"] else "off")
        return {"result": _check(reply)}
