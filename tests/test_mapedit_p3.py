"""PLAN3 slice A: map edits added in phase 3 (vw echo, vws, curtains, low-lying areas, carpets, carpetcleanset,
room-type list form, merge to 20, multi-floor 6.7, mapping precondition).

Every map, room and coordinate is built here by code; the real guard checks every call (test_mapedit.Ctx).
"""
import json

import pytest

from mova_local import frames, mapdata, mapedit
from test_mapedit import TAIL, Env, b64, edit_value, frame

P3 = {**TAIL,
      "vw": {"line": [[0, 0, 100, 0]], "rect": [[1, 2, 3, 4, 30]], "mop": [[5, 5, 9, 9]],
             "addcpt": [[9, 9, 19, 19, 4, 0, 5, 0, 0, 0, 0, 0, 0]], "nocpt": [[50, 50, 60, 60]],
             "cliff": [[7, 7, 8, 8]], "future": {"k": 1}},
      "vws": {"vwsl": [[0, 0, 0, 100, 1]], "npthrsd": [], "ramp": [], "pthrsd": [[3, 3, 4, 4]]},
      "ct": {"line": [[1, 1, 2, 2]]},
      "sneak_areas": [{"id": 1, "roi": [0, 0, 10, 0, 10, 10, 0, 10], "type": 0, "hide": 2},
                      {"id": 2, "roi": [20, 20, 30, 20, 30, 30, 20, 30], "type": 1},
                      {"id": 3, "roi": [40, 40, 50, 40, 50, 50, 40, 50], "type": 0, "hide": 1}],
      "carpetcleanset": [[1, 4, 2, 0], [0, 6, 1, 3]]}
QUAD = [60, 60, 70, 60, 70, 70, 60, 70]


def doc(tail=P3, maps=2, curr=7):
    entries = [{"map": frames.encode(frame(7, tail)), "name": "Ground", "angle": 0, "mapobj": "o1"},
               {"map": frames.encode(frame(8, {"seg_inf": {"1": {"type": 1}}})), "name": "Upstairs", "angle": 90}]
    return json.dumps({"curr_id": curr, "mapstr": entries[:maps]})


def env(tmp_path, tail=P3, maps=2, **kw):
    e = Env(tmp_path, **kw)
    e.file.write_text(doc(tail, maps))
    return e


def sent(e):
    return edit_value(e.ctx.robot_calls()[-1])


# ---- vw ----------------------------------------------------------------------------------------------------------

def test_zones_echo_every_vw_key_and_new_rects_get_an_angle(tmp_path):
    e = env(tmp_path)
    # the angled rect comes back as its first four values: its raw item (angle 30) is kept
    status, body, _ = e.post("/api/mapedit/zones", {"map_id": 7, "no_go": [[1, 2, 3, 4], [10, 20, 30, 40]],
                                                    "walls": [[0, 0, 100, 0], [5, 5, 6, 6]]})
    assert status == 200, body
    assert sent(e) == {"vw": {**P3["vw"], "rect": [[1, 2, 3, 4, 30], [10, 20, 30, 40, 0]],
                              "line": [[0, 0, 100, 0], [5, 5, 6, 6]]}}
    assert e.edits()[-1]["inverse"] == {"vw": P3["vw"]}


def test_zones_accept_five_values_on_rect_and_mop_only(tmp_path):
    e = env(tmp_path)
    assert e.post("/api/mapedit/zones", {"map_id": 7, "no_mop": [[1, 1, 2, 2, 45]]})[0] == 200
    assert sent(e)["vw"]["mop"] == [[1, 1, 2, 2, 45]]
    e.file.write_text(doc() + " ")
    assert e.post("/api/mapedit/zones", {"map_id": 7, "walls": [[1, 1, 2, 2, 45]]})[0] == 400


# ---- vws ---------------------------------------------------------------------------------------------------------

def test_thresholds_echo_unknown_keys_and_raw_items(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/thresholds", {"map_id": 7, "passable": [[0, 0, 0, 100]],
                                                         "impassable": [[2, 2, 3, 3]], "ramps": [[1, 1, 5, 5]]})
    assert status == 200, body
    assert sent(e) == {"vws": {"vwsl": [[0, 0, 0, 100, 1]], "npthrsd": [[2, 2, 3, 3]], "ramp": [[1, 1, 5, 5, 0]],
                               "pthrsd": [[3, 3, 4, 4]]}}
    assert e.edits()[-1]["kind"] == "thresholds" and e.edits()[-1]["inverse"] == {"vws": P3["vws"]}


@pytest.mark.parametrize("body", [
    {"map_id": 7}, {"map_id": 7, "ramps": [[1, 1, 2, 2]] * 21}, {"map_id": 7, "passable": [[1, 1, 2]]},
    {"map_id": 7, "passable": [[1, 1, 2, 2, 9]]}, {"map_id": 7, "vwsl": []}, {"map_id": 7, "ramps": [[1, 1, 2, "2"]]}])
def test_thresholds_bad_bodies_send_nothing(tmp_path, body):
    e = env(tmp_path)
    assert e.post("/api/mapedit/thresholds", body)[0] == 400 and e.ctx.robot_calls() == []


# ---- curtains ----------------------------------------------------------------------------------------------------

def test_curtains_full_list_from_the_ct_key(tmp_path):
    e = env(tmp_path)
    assert e.post("/api/mapedit/curtains", {"map_id": 7, "lines": [[1, 1, 2, 2], [3, 3, 4, 4]]})[0] == 200
    assert sent(e) == {"curtain": {"line": [[1, 1, 2, 2], [3, 3, 4, 4]]}}
    assert e.edits()[-1]["inverse"] == {"curtain": {"line": [[1, 1, 2, 2]]}}
    e.file.write_text(doc() + " ")
    assert e.post("/api/mapedit/curtains", {"map_id": 7, "lines": [[1, 1, 2, 2]] * 11})[0] == 400


def test_curtains_refused_when_ct_holds_something_unknown(tmp_path):
    e = env(tmp_path, tail={**P3, "ct": {"other": [1]}})
    assert e.post("/api/mapedit/curtains", {"map_id": 7, "lines": []})[0] == 409 and e.ctx.robot_calls() == []


# ---- low-lying areas ---------------------------------------------------------------------------------------------

def test_low_lying_areas_send_asa_and_hide_sneak_as_read(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": [P3["sneak_areas"][1]["roi"], QUAD]})
    assert status == 200, body
    calls = e.ctx.robot_calls()
    assert edit_value(calls[-2]) == {"asa": [P3["sneak_areas"][1]["roi"], QUAD], "hide_sneak": [1]}
    assert sent(e) == {"vws": P3["vws"]}  # unchanged vws: makes the robot upload /9 again
    assert e.edits()[-1]["inverse"] == {"asa": [P3["sneak_areas"][1]["roi"]], "hide_sneak": [1]}
    e.file.write_text(doc() + " ")
    assert e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": []})[0] == 200
    assert edit_value(e.ctx.robot_calls()[-2]) == {"asa": [], "hide_sneak": [1]}


def test_low_lying_undo_also_refreshes_the_map(tmp_path):
    e = env(tmp_path)
    assert e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": [QUAD]})[0] == 200
    e.file.write_text(doc() + " ")
    n = len(e.ctx.robot_calls())
    assert e.post("/api/mapedit/undo", {})[0] == 200
    calls = e.ctx.robot_calls()[n:]
    assert [edit_value(c) for c in calls] == [{"asa": [P3["sneak_areas"][1]["roi"]], "hide_sneak": [1]},
                                              {"vws": P3["vws"]}]


def test_low_lying_without_vws_sends_no_refresh(tmp_path):
    e = env(tmp_path, tail={k: v for k, v in P3.items() if k != "vws"})
    assert e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": [QUAD]})[0] == 200
    assert len(e.ctx.robot_calls()) == 1 and "asa" in sent(e)


@pytest.mark.parametrize("body", [{"map_id": 7, "areas": [QUAD[:4]]}, {"map_id": 7, "areas": [QUAD] * 21},
                                  {"map_id": 7, "areas": [QUAD], "hide_sneak": []}])
def test_low_lying_bad_bodies(tmp_path, body):
    e = env(tmp_path)
    assert e.post("/api/mapedit/low_lying", body)[0] == 400 and e.ctx.robot_calls() == []


def test_low_lying_refused_when_an_area_cannot_be_classified(tmp_path):
    odd = [*P3["sneak_areas"], {"id": 4, "roi": QUAD, "type": 1, "hide": 2}]
    e = env(tmp_path, tail={**P3, "sneak_areas": odd})
    assert e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": []})[0] == 409 and e.ctx.robot_calls() == []


# ---- carpets -----------------------------------------------------------------------------------------------------

def test_add_and_remove_own_carpets(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/carpets", {"map_id": 7, "add": [
        {"shape": "rect", "coords": [100, 100, 300, 200], "type": 6},
        {"shape": "ellipse", "coords": [500, 500, 50, 80], "type": 7, "tassels": [1, 0, 1, 0], "tassel_length": 2}]})
    assert status == 200, body
    assert sent(e) == {"cpt": {"addcpt": [P3["vw"]["addcpt"][0],
                                          [100, 100, 300, 200, -1, 0, 6],
                                          [500, 500, 50, 80, -1, 1, 7, None, 1, 0, 1, 0, 2]],
                               "nocpt": [[50, 50, 60, 60]]}}
    assert e.edits()[-1]["inverse"] == {"cpt": {"addcpt": P3["vw"]["addcpt"], "nocpt": [[50, 50, 60, 60]]}}
    e.file.write_text(doc() + " ")
    assert e.post("/api/mapedit/carpets", {"map_id": 7, "remove": [4]})[0] == 200
    assert sent(e) == {"cpt": {"addcpt": [], "nocpt": [[50, 50, 60, 60]]}}


@pytest.mark.parametrize("body", [
    {"map_id": 7}, {"map_id": 7, "remove": [99]}, {"map_id": 7, "remove": [-1]},
    {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 4}]},
    {"map_id": 7, "add": [{"shape": "star", "coords": [0, 0, 1, 1], "type": 5}]},
    {"map_id": 7, "add": [{"shape": "ellipse", "coords": [0, 0, 0, 1], "type": 5}]},
    {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 5, "tassels": [2, 0, 0, 0]}]},
    {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 5, "tassel_length": 3}]},
    {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 5, "id": 3}]},
    {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 5}] * 20}])
def test_carpet_bad_bodies_send_nothing(tmp_path, body):
    e = env(tmp_path)
    assert e.post("/api/mapedit/carpets", body)[0] == 400 and e.ctx.robot_calls() == []


def test_carpet_masks_full_nocpt_list(tmp_path):
    e = env(tmp_path)
    assert e.post("/api/mapedit/carpets/masks", {"map_id": 7, "masks": [[50, 50, 60, 60], [0, 0, 9, 9]]})[0] == 200
    assert sent(e) == {"cpt": {"addcpt": P3["vw"]["addcpt"], "nocpt": [[50, 50, 60, 60], [0, 0, 9, 9]]}}
    assert e.edits()[-1]["kind"] == "carpet_masks"
    e.file.write_text(doc() + " ")
    assert e.post("/api/mapedit/carpets/masks", {"map_id": 7, "masks": [[0, 0, 1, 1]] * 51})[0] == 400


def test_carpet_cleanset_sends_the_changed_carpets_and_keeps_their_old_entries(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[1, 4, 3, 17]]})
    assert status == 200, body
    assert sent(e) == {"carpetcleanset": [[1, 4, 3, 17]]}
    assert e.edits()[-1]["inverse"] == {"carpetcleanset": [[1, 4, 2, 0]]}


@pytest.mark.parametrize("item", [[1, 99, 3, 0], [3, 4, 3, 0], [1, 4, 4, 0], [1, 4, 3, 32], [1, 4, 3], [1, 4, 3, True]])
def test_carpet_cleanset_bad_items(tmp_path, item):
    e = env(tmp_path)
    assert e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [item]})[0] == 400


def test_carpet_cleanset_taken_from_the_live_frame_when_the_saved_map_lacks_it(tmp_path):
    tail = {k: v for k, v in P3.items() if k != "carpetcleanset"}
    e = env(tmp_path, tail=tail)
    assert e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[0, 6, 2, 0]]})[0] == 409
    e.live = frame(2, {"fsm": 1, "curid": 7, "carpetcleanset": P3["carpetcleanset"]})  # header id: a session counter
    assert e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[0, 6, 2, 0]]})[0] == 200
    assert e.edits()[-1]["inverse"] == {"carpetcleanset": [[0, 6, 1, 3]]}
    e.file.write_text(doc(tail) + " ")
    e.live = frame(2, {"fsm": 1, "curid": "7", "carpetcleanset": P3["carpetcleanset"]})  # a docked frame: curid as text
    assert e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[0, 6, 3, 0]]})[0] == 200
    e.file.write_text(doc(tail) + "  ")
    e.live = frame(7, {"fsm": 1, "curid": 8, "carpetcleanset": P3["carpetcleanset"]})  # another map's frame never counts
    assert e.post("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[0, 6, 2, 0]]})[0] == 409


# ---- room type list form, merge ---------------------------------------------------------------------------------

def test_room_type_sends_every_typed_or_named_room(tmp_path):
    e = env(tmp_path)
    assert e.post("/api/mapedit/room/type", {"map_id": 7, "room": 3, "type": 1})[0] == 200
    assert sent(e) == {"nsr": {"1": {"name": b64("Atelier"), "type": 0, "index": 0, "roomID": 11},
                               "2": {"type": 4, "index": 0}, "3": {"type": 1, "index": 0}}, "mapid": 7}
    assert e.edits()[-1]["inverse"] == {"nsr": {"1": {"name": b64("Atelier"), "type": 0, "index": 0, "roomID": 11},
                                                "2": {"type": 4, "index": 0}, "3": {"type": 4, "index": 1}},
                                        "mapid": 7}


def test_merge_up_to_twenty_rooms(tmp_path):
    assert mapedit.merge(7, 1, 2, 3) == {"msr": [1, 2, 3], "mapid": 7}
    e = env(tmp_path, destructive=True)
    status, body, _ = e.post("/api/mapedit/x/merge", {"map_id": 7, "rooms": [2, 3, 1], "confirm": "Kitchen"})
    assert status == 200, body
    assert sent(e) == {"msr": [2, 3, 1], "mapid": 7}
    for rooms in ([2], [2, 2], list(range(1, 22)), [2, "3"]):
        assert e.post("/api/mapedit/x/merge", {"map_id": 7, "rooms": rooms, "confirm": "Kitchen"})[0] == 400


# ---- multi-floor 6.7 and the mapping precondition ----------------------------------------------------------------

def test_select_sends_sm_for_a_saved_map_only(tmp_path):
    e = env(tmp_path)
    saved = [7, 8]  # doc(): the two saved maps
    status, body, _ = e.post("/api/mapedit/select", {"map_id": saved[-1]})
    assert status == 200, body
    (call,) = e.ctx.robot_calls()
    assert call[0] == "action" and (call[1]["siid"], call[1]["aiid"]) == (6, 2)
    assert json.loads(call[1]["in"][0]["value"]) == {"sm": {}, "mapid": saved[-1]}
    assert e.post("/api/mapedit/select", {"map_id": 250})[0] == 404
    assert e.post("/api/mapedit/select", {"map_id": "7"})[0] == 404
    assert e.post("/api/mapedit/select", {"map_id": saved[0], "x": 1})[0] == 400
    assert len(e.ctx.robot_calls()) == 1


def test_select_is_remembered_in_the_stored_list(tmp_path):
    """A Dreame robot answers code 0 but does not upload /9 again: the stored list must follow the choice."""
    e = env(tmp_path)

    def selected():
        return [m["map_id"] for m in mapdata.saved_maps(e.file.read_bytes())["maps"] if m["selected"]]

    assert selected() == [7]
    e.ctx.code = -3  # a refused switch changes nothing
    assert e.post("/api/mapedit/select", {"map_id": 8})[0] == 502
    assert selected() == [7]
    e.ctx.code = 0
    assert e.post("/api/mapedit/select", {"map_id": 8})[0] == 200
    assert selected() == [8]
    assert e.post("/api/mapedit/select", {"map_id": 7})[0] == 200
    assert selected() == [7]
    assert not list(e.file.parent.glob(".nine.*"))  # no temporary file is left behind


def test_select_keeps_the_type_of_curr_id_and_ignores_a_list_without_one(tmp_path):
    e = env(tmp_path)
    e.file.write_text(json.dumps({**json.loads(e.file.read_text()), "curr_id": "7"}))
    assert e.post("/api/mapedit/select", {"map_id": 8})[0] == 200
    assert json.loads(e.file.read_text())["curr_id"] == "8"
    bare = json.loads(e.file.read_text())
    del bare["curr_id"]
    e.file.write_text(json.dumps(bare))
    assert e.post("/api/mapedit/select", {"map_id": 7})[0] == 200
    assert "curr_id" not in json.loads(e.file.read_text())


def test_multi_floor_on_is_a_ticketed_write(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/x/multi_floor", {"on": True})
    assert status == 200, body
    assert e.ctx.robot_calls() == [("set_properties", [{"siid": 6, "piid": 7, "value": 1}])]
    assert e.guard._tickets == {}
    assert e.post("/api/mapedit/x/multi_floor", {"on": 1})[0] == 400


def test_multi_floor_off_only_with_exactly_one_saved_map(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.post("/api/mapedit/x/multi_floor", {"on": False})
    assert status == 409 and "one" in body["error"] and e.ctx.robot_calls() == []
    e.file.unlink()
    assert e.post("/api/mapedit/x/multi_floor", {"on": False})[0] == 409
    e.file.write_text(doc(maps=1))
    assert e.post("/api/mapedit/x/multi_floor", {"on": False})[0] == 200
    assert e.ctx.robot_calls() == [("set_properties", [{"siid": 6, "piid": 7, "value": 0}])]


def test_multi_floor_state(tmp_path):
    e = env(tmp_path)
    status, body, _ = e.get("/api/mapedit/multi_floor")
    assert status == 200 and body["on"] is True and body["maps"] == 2
    e.ctx.props.pop((6, 7))
    assert e.get("/api/mapedit/multi_floor")[1]["on"] is None


def test_multi_floor_routes_are_ingress_for_the_write(tmp_path):
    e = env(tmp_path)
    assert e.p.routes[("POST", "/api/mapedit/x/multi_floor")][1] == "ingress"
    assert "multi_floor" not in e.p.send_commands


def test_mapping_needs_multi_floor_when_a_saved_map_may_exist(tmp_path):
    for case in ("saved map", "no /9"):
        e = env(tmp_path / case.replace("/", ""), destructive=True)
        e.ctx.props[(6, 7)] = 0
        if case == "no /9":
            e.file.unlink()
        status, body, _ = e.post("/api/mapedit/x/mapping", {"mode": "fast", "confirm": "Ground" if case ==
                                                            "saved map" else "new map"})
        assert status == 409 and "multi-floor" in body["error"], case
        assert e.ctx.robot_calls() == [] and e.guard._tickets == {}
    e = env(tmp_path / "none", destructive=True, maps=0)
    e.ctx.props[(6, 7)] = 0
    status, body, _ = e.post("/api/mapedit/x/mapping", {"mode": "fast", "confirm": "new map"})
    assert status == 200, body


@pytest.mark.parametrize("path, body", [
    ("/api/mapedit/zones", {"map_id": 7, "walls": []}), ("/api/mapedit/thresholds", {"map_id": 7, "ramps": []}),
    ("/api/mapedit/curtains", {"map_id": 7, "lines": []}), ("/api/mapedit/low_lying", {"map_id": 7, "areas": []}),
    ("/api/mapedit/carpets", {"map_id": 7, "add": [{"shape": "rect", "coords": [0, 0, 1, 1], "type": 5}]}),
    ("/api/mapedit/carpets/masks", {"map_id": 7, "masks": []}),
    ("/api/mapedit/carpets/cleanset", {"map_id": 7, "carpets": [[1, 4, 3, 0]]}),
    ("/api/mapedit/room/type", {"map_id": 7, "room": 1, "type": 1})])
def test_new_edits_refused_when_the_tail_is_not_an_object(tmp_path, path, body):
    e = env(tmp_path, tail=[1])
    status, reply, _ = e.post(path, body)
    assert status in (400, 409), reply
    assert e.ctx.robot_calls() == [] and e.edits() == []


def test_a_sorted_box_from_the_model_keeps_its_raw_item(tmp_path):
    # mapdata sorts rect corners and the map page sends those values back: the raw item (angle 30) must survive
    tail = {**P3, "vw": {**P3["vw"], "rect": [[200, 300, 100, 50, 30]]}, "vws": {**P3["vws"], "ramp": [[9, 9, 1, 1, 15]]}}
    e = env(tmp_path, tail=tail)
    assert e.post("/api/mapedit/zones", {"map_id": 7, "no_go": [[100, 50, 200, 300]]})[0] == 200
    assert sent(e)["vw"]["rect"] == [[200, 300, 100, 50, 30]]
    e.file.write_text(doc(tail) + " ")
    assert e.post("/api/mapedit/thresholds", {"map_id": 7, "ramps": [[1, 1, 9, 9]]})[0] == 200
    assert sent(e)["vws"]["ramp"] == [[9, 9, 1, 1, 15]]
    e.file.write_text(doc(tail) + " ")
    assert e.post("/api/mapedit/zones", {"map_id": 7, "walls": [[100, 0, 0, 0]]})[0] == 200  # lines are not boxes
    assert sent(e)["vw"]["line"] == [[100, 0, 0, 0]]


def test_a_short_item_never_matches_a_saved_one(tmp_path):
    e = env(tmp_path)
    for body in ({"map_id": 7, "no_go": [[1]]}, {"map_id": 7, "walls": [[0, 0, 100]]}):
        assert e.post("/api/mapedit/zones", body)[0] == 400
    assert e.post("/api/mapedit/low_lying", {"map_id": 7, "areas": [[20, 20, 30, 20]]})[0] == 400
    assert e.ctx.robot_calls() == []
