"""Offline acceptance tests for the saved-map model and image (ENTITIES §6, §11 slice 7).

Fixtures are built by code: a synthetic two-room map, encoded in each pixel layout of §6.3.
"""
import base64
import json
import struct
import zlib
from collections import Counter

import pytest

from mova_local import mapimg
from mova_local.forward import _SAVED_TO_FRAME
from mova_local.frames import Frame

W, H, GRID, LEFT, TOP = 9, 6, 50, -1000, -500
A_ID, B_ID = 4, 9  # room ids; ascending order decides colours

# Logical map, row y=0 first (robot y grows downwards in this list; the image flips it).
# "." outside, "#" wall, "a"/"b" room A/B, "A"/"B" a border pixel of that room, "h" a hidden pixel (C only).
ROWS = [
    "....#....",
    ".Aaa#bbb.",
    ".Aaa#bbb.",
    ".Aaa#....",
    ".Aa.#....",
    "....#....",
]


def encode_cell(ch, layout, carpet=False):
    rid = {"a": A_ID, "A": A_ID, "b": B_ID, "B": B_ID}.get(ch)
    border = ch in "AB"
    if layout == "A":
        if ch == ".":
            return 0
        if ch == "#":
            return 0x80
        return rid | (0x80 if border else 0) | (0x40 if carpet else 0)
    if layout == "B":  # no border code: a border pixel is plain room there
        if ch == ".":
            return 0
        if ch == "#":
            return 63 << 2
        return (rid << 2) | (3 if carpet else 0)
    if ch == ".":  # C
        return 0
    if ch == "#":
        return 31 | (1 << 5)
    return rid | ((2 << 5) if border else 0) | (0x80 if carpet else 0)


def pixels(layout, rows=ROWS):
    out = bytearray()
    for y, row in enumerate(rows):
        for x, ch in enumerate(row):
            out.append(encode_cell(ch, layout, carpet=(x + y) % 3 == 0))
    return bytes(out)


def seg_inf_default():
    return {
        str(A_ID): {"type": 4, "index": 1, "nei_id": [B_ID]},
        str(B_ID): {"type": 1, "index": 0, "name": base64.b64encode("Zz Ünicode ✓".encode()).decode(),
                    "nei_id": [A_ID]},
        "12": {"type": 2, "index": 0},  # no pixel: skipped
    }


def make_frame(layout="A", tail=None, rows=ROWS, left=LEFT, top=TOP, width=W, height=H, px=None,
               robot=(-900, -400, 90), charger=(-600, -400, 180), map_id=3, frame_type="I"):
    if tail is None:
        tail = {"seg_inf": seg_inf_default()}
        if layout == "B":
            tail["fsm"] = 1
        elif layout == "C":
            tail["saveMapId"] = 1
    return Frame(map_id, 11, ord(frame_type), *robot, *charger, GRID, width, height, left, top,
                 pixels(layout, rows) if px is None else px, json.dumps(tail).encode())


# ---------- test-only PNG reader ----------

def read_png(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, []
    while pos < len(data):
        (n,) = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        (crc,) = struct.unpack(">I", data[pos + 8 + n:pos + 12 + n])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, kind
        chunks.append((kind, body))
        pos += 12 + n
    kinds = [k for k, _ in chunks]
    assert kinds == [b"IHDR", b"PLTE", b"tRNS", b"IDAT", b"IEND"]
    w, h, depth, ctype, comp, filt, inter = struct.unpack(">IIBBBBB", chunks[0][1])
    assert (depth, ctype, comp, filt, inter) == (8, 3, 0, 0, 0)
    plte = chunks[1][1]
    palette = [tuple(plte[i:i + 3]) for i in range(0, len(plte), 3)]
    alpha = list(chunks[2][1]) + [255] * (len(palette) - len(chunks[2][1]))
    raw = zlib.decompress(chunks[3][1])
    assert len(raw) == h * (w + 1)
    rows = []
    for r in range(h):
        line = raw[r * (w + 1):(r + 1) * (w + 1)]
        assert line[0] == 0  # filter 0 on every row
        rows.append(line[1:])
    return w, h, palette, alpha, rows


def cell_index(ch, colour):
    if ch == ".":
        return 0
    if ch in "#AB":
        return 1  # a border pixel is wall in the image
    return 3 + colour[{"a": A_ID, "b": B_ID}[ch]]


# ---------- decoder and rooms ----------

@pytest.mark.parametrize("layout", mapimg.LAYOUTS)
def test_room_boxes_every_layout(layout):
    m = mapimg.build(make_frame(layout), layout)
    assert sorted(m.rooms) == [str(A_ID), str(B_ID)]
    a, b = m.rooms[str(A_ID)], m.rooms[str(B_ID)]
    assert (a["x0"], a["y0"], a["x1"], a["y1"]) == (-950, -450, -800, -250)
    assert (b["x0"], b["y0"], b["x1"], b["y1"]) == (-750, -450, -600, -350)
    assert (a["x"], a["y"]) == (-875, -375)  # middle of the longest run on box row 2
    assert all(type(v) is int for r in m.rooms.values() for k, v in r.items() if k not in ("name", "custom_name"))


def test_layout_from_tail():
    assert mapimg.layout_for({}) == "A"
    assert mapimg.layout_for({"fsm": 1}) == "B"
    for key in ("saveMapId", "cover", "diff", "curtain"):
        assert mapimg.layout_for({key: 0}) == "C"
    m = mapimg.build(make_frame("C"))  # layout picked from the tail when not given
    assert m.layout == "C" and len(m.rooms) == 2


def test_wrong_layout_gives_other_boxes():
    """The probe relies on layouts disagreeing on the same pixels."""
    f = make_frame("A")
    assert mapimg.build(f, "B").rooms != mapimg.build(f, "A").rooms


def test_layout_a_matches_existing_saved_to_frame_table():
    """Room-only pixels: layout A ids equal layout B ids after forward.py's own A -> B table."""
    px = bytes(p for p in pixels("A") if p & 0x80 == 0)  # forward's table drops wall bits
    ra, _ = mapimg.decode_cells(px, "A")
    rb, _ = mapimg.decode_cells(px.translate(_SAVED_TO_FRAME), "B")
    assert ra == rb


def test_cell_codes_per_layout():
    room, image = mapimg.decode_cells(bytes([0, 0x80, 0x85, 0x45, 5]), "A")
    assert list(room) == [0, 255, 5, 5, 5] and list(image) == [0, 255, 255, 5, 5]
    room, image = mapimg.decode_cells(bytes([0, 63 << 2, 62 << 2, 61 << 2, (7 << 2) | 3, 2, 1, 3]), "B")
    assert list(room) == [0, 255, 254, 0, 7, 255, 254, 254] == list(image)
    hidden, border, wall31, floor31 = 7 | (3 << 5), 7 | (1 << 5), 31 | (2 << 5), 31
    room, image = mapimg.decode_cells(bytes([0, 0x60, 0x87, hidden, border, wall31, floor31]), "C")
    assert list(room) == [0, 0, 7, 255, 7, 255, 254]
    assert list(image) == [0, 0, 7, 255, 255, 255, 254]


def test_origin_in_tail_overrides_left_top():
    tail = {"origin": [-2000, 100]}
    m = mapimg.build(make_frame("A", tail=tail), "A")
    a = m.rooms[str(A_ID)]
    assert (a["x0"], a["y0"]) == (-2000 + 50, 100 + 50)


def test_names_custom_typed_fallback():
    m = mapimg.build(make_frame("A"), "A")
    a, b = m.rooms[str(A_ID)], m.rooms[str(B_ID)]
    assert a["name"] == "Kitchen 2" and "custom_name" not in a and (a["type"], a["index"]) == (4, 1)
    assert b["name"] == b["custom_name"] == "Zz Ünicode ✓" and (b["type"], b["index"]) == (1, 0)
    assert a["room_id"] == A_ID and b["room_id"] == B_ID
    m = mapimg.build(make_frame("A", tail={}), "A")
    assert m.rooms[str(A_ID)]["name"] == f"Room {A_ID}" and m.rooms[str(A_ID)]["type"] == 0
    bad = {str(A_ID): {"type": 1, "index": 0, "name": "%%%not base64"}}
    m = mapimg.build(make_frame("A", tail={"seg_inf": bad}), "A")
    assert m.rooms[str(A_ID)]["name"] == "Living Room" and "custom_name" not in m.rooms[str(A_ID)]
    odd = {str(A_ID): {"type": "x", "index": None, "nei_id": "junk"}}  # bad types never raise
    m = mapimg.build(make_frame("A", tail={"seg_inf": odd}), "A")
    assert m.rooms[str(A_ID)]["name"] == f"Room {A_ID}"


@pytest.mark.parametrize("tail", [{"seg_inf": seg_inf_default()}, {}])
def test_neighbours_get_different_colours(tail):
    """With nei_id, and without it from pixels across a one-cell wall."""
    m = mapimg.build(make_frame("A", tail=tail), "A")
    assert m.rooms[str(A_ID)]["color_index"] == 0
    assert m.rooms[str(B_ID)]["color_index"] == 1


def test_far_rooms_share_a_colour():
    rows = ["aa......bb"]
    m = mapimg.build(make_frame("A", tail={}, rows=rows, width=10, height=1), "A")
    assert m.rooms[str(A_ID)]["color_index"] == m.rooms[str(B_ID)]["color_index"] == 0


def test_five_mutual_neighbours_never_raise():
    px = bytes([1, 2, 3, 4, 5])
    seg = {str(i): {"nei_id": [j for j in range(1, 6) if j != i]} for i in range(1, 6)}
    m = mapimg.build(make_frame("A", tail={"seg_inf": seg}, width=5, height=1, px=px), "A")
    colours = [m.rooms[str(i)]["color_index"] for i in range(1, 6)]
    assert colours[:4] == [0, 1, 2, 3] and 0 <= colours[4] <= 3


def test_empty_map_gives_nothing():
    assert mapimg.build(make_frame("A", tail={}, width=0, height=0, px=b""), "A") is None


# ---------- PNG ----------

@pytest.mark.parametrize("layout", mapimg.LAYOUTS)
def test_png_pixels_flipped_and_scaled(layout):
    m = mapimg.build(make_frame(layout), layout)
    w, h, palette, alpha, rows = read_png(m.png)
    s = m.scale
    assert (s, w, h) == (4, W * 4, H * 4)
    colour = {A_ID: m.rooms[str(A_ID)]["color_index"], B_ID: m.rooms[str(B_ID)]["color_index"]}
    for y, row in enumerate(ROWS):
        for x, ch in enumerate(row):
            if layout == "B" and ch in "AB":
                ch = ch.lower()  # B has no border code
            want = cell_index(ch, colour)
            for dy in range(s):
                for dx in range(s):
                    assert rows[(H - 1 - y) * s + dy][x * s + dx] == want, (x, y)
    assert alpha[0] == 0 and all(a == 255 for a in alpha[1:])


def test_palette_meets_page_contract():
    _, _, palette, alpha, _ = read_png(mapimg.build(make_frame("A"), "A").png)
    assert len(palette) == 7
    spread = [max(c) - min(c) for c in palette]
    assert alpha[0] < 200
    assert spread[1] < 25 and spread[2] < 25  # wall and floor greys
    fills = palette[3:]
    assert all(s >= 60 for s in spread[3:])
    for i in range(4):
        for j in range(i + 1, 4):
            assert sum((p - q) ** 2 for p, q in zip(fills[i], fills[j])) ** 0.5 >= 40


def test_floor_without_room_is_floor_grey():
    m = mapimg.build(make_frame("B", tail={"fsm": 1}, width=2, height=1, px=bytes([62 << 2, 7 << 2])), "B")
    _, _, _, _, rows = read_png(m.png)
    assert rows[0][0] == 2 and rows[0][4] == 3


@pytest.mark.parametrize("size,scale", [((9, 6), 4), ((1000, 1000), 2), ((1001, 1000), 1)])
def test_scale_fallback(size, scale):
    assert mapimg.scale_for(*size) == scale


def test_scale_fallback_in_image():
    w, h = 1001, 1000
    m = mapimg.build(make_frame("A", tail={}, width=w, height=h, px=bytes([3]) + bytes(w * h - 1)), "A")
    pw, ph, _, _, rows = read_png(m.png)
    assert (m.scale, pw, ph) == (1, w, h)
    assert rows[h - 1][0] == 3 and rows[0][0] == 0  # cell (0, 0) is the bottom row


# ---------- calibration ----------

def page_affine(cp):
    """Python port of the page's affine() (Cramer on three points)."""
    v = [p["vacuum"] for p in cp]
    m = [p["map"] for p in cp]
    det = v[0]["x"] * (v[1]["y"] - v[2]["y"]) - v[0]["y"] * (v[1]["x"] - v[2]["x"]) + (
        v[1]["x"] * v[2]["y"] - v[2]["x"] * v[1]["y"])

    def solve(k):
        b = [o[k] for o in m]
        A = (b[0] * (v[1]["y"] - v[2]["y"]) - v[0]["y"] * (b[1] - b[2]) + (b[1] * v[2]["y"] - b[2] * v[1]["y"])) / det
        B = (v[0]["x"] * (b[1] - b[2]) - b[0] * (v[1]["x"] - v[2]["x"]) + (v[1]["x"] * b[2] - v[2]["x"] * b[1])) / det
        C = (v[0]["x"] * (v[1]["y"] * b[2] - v[2]["y"] * b[1]) - v[0]["y"] * (v[1]["x"] * b[2] - v[2]["x"] * b[1])
             + b[0] * (v[1]["x"] * v[2]["y"] - v[2]["x"] * v[1]["y"])) / det
        return A, B, C

    a, b, e = solve("x")
    c, d, f = solve("y")
    return lambda x, y: (a * x + b * y + e, c * x + d * y + f)


def page_room_colour(m, room, palette, alpha, rows, w, h):
    """The page's roomShapes() palette step: most frequent saturated opaque colour in the room's box."""
    to, C = page_affine(m.calibration), 4
    p, q = to(room["x0"], room["y0"]), to(room["x1"], room["y1"])
    x0, y0 = int(min(p[0], q[0]) // C), int(min(p[1], q[1]) // C)
    x1, y1 = int(max(p[0], q[0]) // C), int(max(p[1], q[1]) // C)
    cnt = Counter()
    for y in range(max(0, y0 * C), min(h, (y1 + 1) * C), 3):
        for x in range(max(0, x0 * C), min(w, (x1 + 1) * C), 3):
            i = rows[y][x]
            rgb = palette[i]
            if alpha[i] < 200 or max(rgb) - min(rgb) < 25:
                continue
            cnt[rgb] += 1
    return cnt.most_common(1)[0][0]


def test_calibration_points_exact():
    m = mapimg.build(make_frame("A"), "A")
    assert m.calibration == [
        {"vacuum": {"x": 0, "y": 0}, "map": {"x": 80, "y": -16}},
        {"vacuum": {"x": 1000, "y": 0}, "map": {"x": 160, "y": -16}},
        {"vacuum": {"x": 0, "y": 1000}, "map": {"x": 80, "y": -96}},
    ]


@pytest.mark.parametrize("left,top", [(LEFT, TOP), (-1013, -487), (130, 260)])
def test_calibration_round_trip_lands_on_room_colour(left, top):
    m = mapimg.build(make_frame("A", left=left, top=top), "A")
    w, h, palette, alpha, rows = read_png(m.png)
    to = page_affine(m.calibration)
    for rid, ch in ((A_ID, "a"), (B_ID, "b")):
        room = m.rooms[str(rid)]
        want = palette[3 + room["color_index"]]
        assert page_room_colour(m, room, palette, alpha, rows, w, h) == want
        px, py = to(room["x"], room["y"])  # the label point lands on the room's colour
        assert palette[rows[int(py)][int(px)]] == want
    # one cell centre maps into that cell's pixels (sub-pixel error only from int() in the points)
    gx, gy = 2, 3
    px, py = to(left + gx * GRID + GRID / 2, top + gy * GRID + GRID / 2)
    assert abs(px - (gx * 4 + 2)) <= 1 and abs(py - ((H - 1 - gy) * 4 + 2)) <= 1


# ---------- live values ----------

def live(robot=(-860, -380, 45), tail=None):
    return make_frame("A", tail=tail or {}, robot=robot, frame_type="P", px=bytes(W * H))


def test_vacuum_position_from_live_header():
    m = mapimg.build(make_frame("A"), "A")
    assert mapimg.vacuum_position(m, live(), on_dock=False) == {"x": -860, "y": -380, "a": 45}
    assert mapimg.vacuum_position(m, live(), on_dock=True) == {"x": -600, "y": -400, "a": 180}
    assert mapimg.vacuum_position(m, None, on_dock=False) is None
    assert mapimg.vacuum_position(m, live(robot=(1, 2, 32767)), on_dock=False) is None
    assert mapimg.vacuum_position(m, live(robot=(32767, 32767, 0)), on_dock=False) is None
    assert mapimg.vacuum_position(m, live(robot=(32767, 5, 0)), on_dock=False) == {"x": 32767, "y": 5, "a": 0}
    assert mapimg.vacuum_position(m, live(tail={"nr": 1}), on_dock=False) is None


def test_charger_position_null_on_32767():
    m = mapimg.build(make_frame("A", charger=(32767, 32767, 0)), "A")
    assert mapimg.camera_attributes(m, None, on_dock=False, task_open=False)["charger_position"] is None


def test_segments_from_tail():
    tail = {"combinecleanedarea": [[A_ID], [1, 2, 3, 4], "x"], "combinenotcleanedarea": [[B_ID]]}
    assert mapimg.segments(live(tail=tail), task_open=True) == ([A_ID], [B_ID])
    assert mapimg.segments(live(tail=tail), task_open=False) == (None, None)
    assert mapimg.segments(live(tail={}), task_open=True) == (None, None)
    assert mapimg.segments(None, task_open=True) == (None, None)


def test_ha_segments_carry_the_map_id():
    m = mapimg.build(make_frame("A", map_id=12), "A")
    segments = mapimg.ha_segments(m)
    assert list(segments) == [f"12_{A_ID}", f"12_{B_ID}"]
    assert all(segments[f"12_{rid}"] is m.rooms[str(rid)] for rid in (A_ID, B_ID))


def test_current_room():
    m = mapimg.build(make_frame("A"), "A")
    in_a = (LEFT + 2 * GRID + 10, TOP + 2 * GRID + 10)
    assert mapimg.current_room(m, {"x": in_a[0], "y": in_a[1], "a": 0}) == A_ID
    # cell (3, 4) is outside but inside A's box -> smallest box containing it
    assert mapimg.current_room(m, {"x": LEFT + 3 * GRID + 1, "y": TOP + 4 * GRID + 1, "a": 0}) == A_ID
    assert mapimg.current_room(m, {"x": LEFT + 8 * GRID + 1, "y": TOP + 5 * GRID + 1, "a": 0}) is None
    assert mapimg.current_room(m, {"x": LEFT - 500, "y": TOP, "a": 0}) is None
    assert mapimg.current_room(m, None) is None


def test_camera_vacuum_and_sensor_attributes():
    m = mapimg.build(make_frame("A"), "A", updated_at="2026-01-01T00:00:00+00:00")
    tail = {"combinecleanedarea": [[A_ID]], "combinenotcleanedarea": [[B_ID]]}
    f1 = live(robot=(LEFT + 2 * GRID + 10, TOP + 2 * GRID + 10, 0), tail=tail)
    a1 = mapimg.camera_attributes(m, f1, on_dock=False, task_open=True)
    assert set(a1) == {"rooms", "calibration_points", "vacuum_position", "charger_position",
                       "completed_segments", "pending_segments", "updated_at", "map_id"}
    assert a1["completed_segments"] == [A_ID] and a1["pending_segments"] == [B_ID] and a1["map_id"] == 3
    json.dumps(a1)  # publishable as is
    f2 = live(robot=(LEFT + 6 * GRID, TOP + GRID + 5, 90), tail=tail)
    a2 = mapimg.camera_attributes(m, f2, on_dock=False, task_open=True)
    assert a2["vacuum_position"] != a1["vacuum_position"]
    assert a2["updated_at"] == a1["updated_at"] == "2026-01-01T00:00:00+00:00"  # pose never touches it
    assert mapimg.vacuum_attributes(m, f1, on_dock=False, task_open=True) == {
        "completed_segments": [A_ID], "current_segment": A_ID}
    assert mapimg.vacuum_attributes(m, f2, on_dock=False, task_open=False) == {
        "completed_segments": None, "current_segment": B_ID}
    state, attrs = mapimg.current_room_sensor(m, f1, on_dock=False)
    assert state == "Kitchen 2"
    assert attrs == {"room_id": A_ID, "room_name": "Kitchen 2", "room_icon": "mdi:home-outline"}
    assert mapimg.current_room_sensor(m, None, on_dock=False) == (None, None)
