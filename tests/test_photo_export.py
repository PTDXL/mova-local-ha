"""Photo export (photo_export.py): option parsing, the export pass, the trigger, and the HA image and event entities."""
import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from conftest import DID
from test_config import REQUIRED, write
from test_discovery import BASE, ha_ctx
import test_gallery
from test_gallery import JPEG, PHOTO, Ctx, obstacle, put

from mova_local import discovery, gallery, photo_export, photos
from mova_local.config import ConfigError, load
from mova_local.discovery import Discovery
from mova_local.provider import Context
from mova_local.store import Store

T0 = 1_765_100_000.0  # fixed export clock


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(photo_export, "PAUSE", 0.0)
DOCKED = {(2, 1): (13, 0), (3, 2): (1, 0), (4, 7): (0, 0)}  # charging completed, on the charger, no task
PET = "/data/record/ai_image/77.jpg"


def ob(file, kind="142", status="2"):
    o = obstacle(file, status)
    o[2] = kind
    return o


def make(tmp_path, items=(), request=True, cache=None, upload=True, export_dir=None, clock=None):
    store = Store(tmp_path / "data")
    g = gallery.Gallery(store, lambda: None, request)
    ctx = Ctx(store, tail={"ai_obstacle": list(items)}, cache=dict(DOCKED if cache is None else cache), upload=upload)
    ex = photo_export.PhotoExport(store, g, export_dir or tmp_path / "media", connected_at=lambda: 0.0,
                                  clock=clock or (lambda: T0))
    return ex, ctx, store


def run_pass(ex, ctx):
    return asyncio.run(ex.export_pass(ctx))


def files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def requests(ctx):
    return [c for c in ctx.calls if c[1]["aiid"] == 6]


# ---- options ----

def test_options_default_and_validation(tmp_path):
    cfg = load(write(tmp_path, REQUIRED))
    assert cfg.photo_export is False and cfg.photo_export_dir == "/media/mova/photos"
    cfg = load(write(tmp_path, {**REQUIRED, "photo_export": True, "photo_export_dir": "/media/nas/robot"}))
    assert cfg.photo_export is True and cfg.photo_export_dir == "/media/nas/robot"
    assert load(write(tmp_path, {**REQUIRED, "photo_export_dir": "/media"})).photo_export_dir == "/media"
    for bad in ({"photo_export": "true"}, {"photo_export_dir": "media/x"}, {"photo_export_dir": ""},
                {"photo_export_dir": "/media/../data"}, {"photo_export_dir": "/media/a/../b"},
                {"photo_export_dir": "/data/photos"}, {"photo_export_dir": "/mediax/photos"}):
        with pytest.raises(ConfigError):
            load(write(tmp_path, {**REQUIRED, **bad}))


# ---- the pass ----

def test_pass_saves_photo_and_sidecar_atomically_then_never_again(tmp_path):
    ex, ctx, store = make(tmp_path, [ob(PHOTO), ob(PET, kind="158")])
    assert run_pass(ex, ctx) == 2
    day = photo_export.datetime.fromtimestamp(T0).strftime("%Y-%m-%d")
    hms = photo_export.datetime.fromtimestamp(T0).strftime("%H%M%S")
    media = tmp_path / "media"
    assert files(media) == sorted([f"{day}/{hms}_obstacle_0.jpg", f"{day}/{hms}_obstacle_0.json",
                                   f"{day}/{hms}_pet_1.jpg", f"{day}/{hms}_pet_1.json"])  # no temp file left
    assert (media / day / f"{hms}_pet_1.jpg").read_bytes() == JPEG
    side = json.loads((media / day / f"{hms}_pet_1.json").read_text())
    assert side["type"] == 158 and side["type_name"] == "pet" and side["event_type"] == "pet"
    assert side["robot_path"] == PET and side["possibility"] == 87 and side["object_id"] == "1001"
    assert (side["x"], side["y"], side["room_id"], side["time_source"]) == (120.5, -80, None, "export")
    assert len(requests(ctx)) == 2
    assert [e["event_type"] for e in ex.events] == ["obstacle", "pet"] and ex.last[0] == JPEG
    assert ex.last[1]["file"] == f"{day}/{hms}_pet_1.jpg"
    # never twice: same instance, then a fresh one reading the state file
    assert run_pass(ex, ctx) == 0
    ex2, ctx2, _ = make(tmp_path, [ob(PHOTO), ob(PET, kind="158")])
    assert run_pass(ex2, ctx2) == 0 and ctx2.calls == []
    assert json.loads((tmp_path / "data" / photo_export.STATE).read_text())["exported"] == [PHOTO[1:], PET[1:]]


def test_a_taken_name_is_never_overwritten(tmp_path):
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)])
    now = photo_export.datetime.fromtimestamp(T0)
    taken = tmp_path / "media" / f"{now:%Y-%m-%d}" / f"{now:%H%M%S}_obstacle_0.jpg"
    taken.parent.mkdir(parents=True)
    taken.write_bytes(b"older")
    assert run_pass(ex, ctx) == 1
    assert taken.read_bytes() == b"older" and taken.with_name(f"{now:%H%M%S}_obstacle_1.jpg").read_bytes() == JPEG


def test_ledgered_but_not_cached_is_skipped_without_a_call_and_logged_once(tmp_path, caplog):
    ex, ctx, store = make(tmp_path, [ob(PHOTO), ob(PET, kind="158")])
    store.ledger_add(PHOTO)
    caplog.set_level(logging.INFO, logger="mova_local.photo_export")
    assert run_pass(ex, ctx) == 1
    assert [json.loads(c[1]["in"][0]["value"])["name"] for c in requests(ctx)] == [PET]
    ex._pending = True
    run_pass(ex, ctx)
    assert sum("asked for once already" in r.message for r in caplog.records) == 1


def test_late_arrival_of_a_ledgered_path_is_exported(tmp_path):
    ex, ctx, store = make(tmp_path, [ob(PHOTO)])
    store.ledger_add(PHOTO)
    put(store, "camera/aiimg_42.jpg", JPEG)  # the upload came after the request timed out
    assert run_pass(ex, ctx) == 1 and ctx.calls == []


def test_obstacle_photos_off_exports_only_cached(tmp_path):
    ex, ctx, store = make(tmp_path, [ob(PHOTO), ob(PET, kind="158")], request=False)
    put(store, "data/record/ai_image/77.jpg", JPEG)
    assert run_pass(ex, ctx) == 1 and ctx.calls == []
    assert ex.last[1]["robot_path"] == PET


def test_status_disabled_or_failed_pictures_are_skipped(tmp_path):
    ex, ctx, _ = make(tmp_path, [ob(PHOTO, status="0"), ob(PET, status="3"), ob("/data/record/ai_image/9.jpg", status="1")])
    assert run_pass(ex, ctx) == 0 and ctx.calls == []


def test_cap_per_pass(tmp_path):
    items = [ob(f"/data/record/ai_image/{i}.jpg") for i in range(photo_export.CAP + 5)]
    ex, ctx, _ = make(tmp_path, items)
    assert run_pass(ex, ctx) == photo_export.CAP and len(requests(ctx)) == photo_export.CAP
    assert run_pass(ex, ctx) == 5  # the next pass takes the rest


def test_no_upload_stops_the_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "ANSWER_WITHIN", 0.05)
    monkeypatch.setattr(photos, "POLL", 0.01)
    ex, ctx, _ = make(tmp_path, [ob(PHOTO), ob(PET)], upload=False)
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 1  # the second one-time path is not spent


def test_pass_stops_when_the_robot_leaves_the_dock(tmp_path):
    ex, ctx, _ = make(tmp_path, [ob(PHOTO), ob(PET)])
    real = ctx.call

    async def call(*a, **kw):
        result = await real(*a, **kw)
        ctx.cache[(2, 1)] = (1, 0)  # sweeping
        return result
    ctx.call = call
    assert run_pass(ex, ctx) == 1 and len(requests(ctx)) == 1


def test_unwritable_dir_marks_a_diagnostic_and_requests_nothing(tmp_path, caplog):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)], export_dir=blocker / "photos")
    caplog.set_level(logging.WARNING, logger="mova_local.photo_export")
    assert run_pass(ex, ctx) == 0 and ctx.calls == []
    assert ex.status()["error"].startswith("folder: ") and ex._pending is True
    run_pass(ex, ctx)
    assert sum("not writable" in r.message for r in caplog.records) == 1


def test_startup_pass_asks_for_a_map_once_and_stays_armed_until_one_comes(tmp_path):
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)])
    live, ctx.map, asked = ctx.map, None, []

    async def request_map():
        asked.append(1)  # a docked robot may not answer
    ex.request_map = request_map
    ex._pending = False
    assert run_pass(ex, ctx) == 0 and ex._pending is True
    ex._pending = False
    ctx.map = live
    assert run_pass(ex, ctx) == 1 and asked == [1] and ex._pending is False


def test_a_failed_write_rearms_and_the_retry_needs_no_robot_call(tmp_path, monkeypatch):
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)])
    real = photo_export._write_new

    def broken(*a):
        raise OSError("disk full")
    monkeypatch.setattr(photo_export, "_write_new", broken)
    ex._pending = False
    assert run_pass(ex, ctx) == 0 and ex._pending is True and ex.status()["error"] == "write: OSError"
    monkeypatch.setattr(photo_export, "_write_new", real)
    assert run_pass(ex, ctx) == 1 and len(requests(ctx)) == 1 and ex.status()["error"] is None


def test_room_from_the_saved_map_with_float_positions(tmp_path, monkeypatch):
    # 2 x 2 grid of 50 mm cells from (100, -100): room 3 on the left column, room 5 on the right
    saved = SimpleNamespace(left=100, top=-100, grid=50, width=2, height=2, room=bytes([3, 5, 3, 5]),
                            rooms={"3": {"name": "Kitchen"}, "5": {"name": "Hall"}})
    assert photo_export._room(saved, 120.5, -80.0) == (3, "Kitchen")
    assert photo_export._room(saved, 170.4, -60.2) == (5, "Hall")
    assert photo_export._room(saved, 9999.0, 0.0) == (None, None)
    monkeypatch.setattr(photo_export.mapimg, "build", lambda frame: saved)
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)])
    ex.saved = lambda: object()
    assert run_pass(ex, ctx) == 1 and (ex.last[1]["room_id"], ex.last[1]["room_name"]) == (3, "Kitchen")


# ---- the trigger ----

@pytest.mark.parametrize("cache, done", [
    (DOCKED, True),
    ({(2, 1): (6, 0), (3, 2): (1, 0)}, True),  # charging
    ({(2, 1): (8, 0), (3, 2): (2, 0), (4, 7): (0, 0), (4, 25): (2, 0)}, True),  # drying after the wash
    ({(2, 1): (35, 0), (3, 2): (3, 0), (4, 7): (0, 0)}, True),  # dust bag drying, charge complete (live 08/12: 3 h after a clean)
    ({(2, 1): (35, 0), (3, 2): (1, 0), (4, 7): (1, 0)}, False),  # dust bag drying in the middle of a task
    ({(2, 1): (6, 0), (3, 2): (1, 0), (4, 7): (1, 0)}, False),  # charging in the middle of a task
    ({(2, 1): (9, 0), (3, 2): (1, 0), (4, 25): (1, 0)}, False),  # washing
    ({(2, 1): (1, 0)}, False),  # sweeping
    ({(2, 1): (5, 0)}, False),  # returning
    ({(2, 1): (23, 0), (3, 2): (1, 0)}, False),  # remote control
    ({(2, 1): (4, 0), (2, 2): (1, 0), (3, 2): (1, 0)}, False),  # error
    ({}, False),
])
def test_finished_on_dock(cache, done):
    cache = {**({(4, 7): (0, 0)} if cache else {}), **cache}  # task status is read at every connect (CORE)
    assert photo_export.finished_on_dock(cache, 0.0) is done


def test_state_cached_before_the_last_connect_is_never_finished(tmp_path):
    later = {**DOCKED, (4, 7): (0, 5000)}
    assert photo_export.finished_on_dock(later, None) is False  # connect time unknown
    assert photo_export.finished_on_dock(later, 4.0) is False  # 2.1 and 3.2 are from before the reconnect
    fresh = {k: (v, 5000) for k, (v, _) in later.items()}
    assert photo_export.finished_on_dock(fresh, 4.0) is True
    assert photo_export.finished_on_dock({**fresh, (4, 1): (2, 3000)}, 4.0) is False  # a stale optional value
    assert photo_export.finished_on_dock({k: v for k, v in fresh.items() if k != (4, 7)}, 4.0) is False
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)])
    ex.connected_at = lambda: T0  # reconnected after the docked values were cached (time 0)
    assert ex.due(ctx, 0) is False and ex.due(ctx, 10 * photo_export.SETTLE) is False


def test_the_value_it_waits_for_is_named_and_logged_once(tmp_path, caplog):
    fresh = {k: (v, 5000) for k, (v, _) in DOCKED.items()}
    assert photo_export.stale(fresh, 4.0) is None
    blocked = {**fresh, (4, 17): (0, 3000)}  # an optional value from before the reconnect (#21)
    assert photo_export.stale(blocked, 4.0) == "4.17"
    assert photo_export.stale({k: v for k, v in fresh.items() if k != (3, 2)}, 4.0) == "3.2"  # required, absent
    ex, ctx, _ = make(tmp_path, cache=blocked)
    ex.connected_at = lambda: 4.0
    with caplog.at_level(logging.INFO, logger="mova_local.photo_export"):
        assert ex.due(ctx, 0) is False and ex.due(ctx, 10) is False
    assert ex.status()["waiting_for"] == "4.17"
    assert caplog.text.count("waiting for property 4.17") == 1
    ctx.cache[(4, 17)] = (0, 6000)
    assert ex.due(ctx, 20) is False and ex.status()["waiting_for"] is None
    assert ex.due(ctx, 20 + photo_export.SETTLE) is True


def test_due_once_at_start_and_after_each_task(tmp_path):
    ex, ctx, _ = make(tmp_path)
    online = [True]
    ex.online = lambda: online[0]
    assert ex.due(ctx, 0) is False and ex.due(ctx, photo_export.SETTLE - 1) is False
    assert ex.due(ctx, photo_export.SETTLE) is True  # start-up pass
    ex._pending = False
    assert ex.due(ctx, 1000) is False  # still docked: nothing new
    ctx.cache[(2, 1)] = (1, 0)
    assert ex.due(ctx, 1010) is False  # cleaning arms the next pass
    ctx.cache[(2, 1)] = (13, 0)
    assert ex.due(ctx, 1020) is False and ex.due(ctx, 1020 + photo_export.SETTLE) is True
    online[0] = False
    assert ex.due(ctx, 5000) is False


def test_type_names():
    assert photo_export.type_name(158) == "pet" and photo_export.type_name(132) == "toy"
    assert photo_export.type_name(999) == "type999"


# ---- HA entities ----

def _discovery(tmp_path, photos):
    robot = SimpleNamespace(cache={}, firmware=None, on_event=lambda cb: None, polled=True)
    broker = SimpleNamespace(did=DID, robot_online=True)
    cfg = SimpleNamespace(device_name="MOVA V50", discovery_set="all", discovery_shadow=False,
                          discovery_prefix="homeassistant", device_model="m", manufacturer="MOVA", map_layout="",
                          select_saved_map_before_room_clean=False)
    d = Discovery(cfg, broker, robot, Store(tmp_path), None, ctx=Context(robot), photos=photos)
    d._mode = "real"
    return d


def test_image_and_event_configs_and_image_state(tmp_path):
    photos = SimpleNamespace(last=(JPEG, {"file": "a.jpg", "event_type": "pet"}), events=[])
    d = _discovery(tmp_path, photos)
    configs = d.configs(DID)
    image = configs[f"homeassistant/image/mova_local_{DID}_last_photo/config"]
    assert image["name"] == "Last photo" and image["content_type"] == "image/jpeg"
    assert image["image_topic"] == f"{BASE}/image/last_photo/image"
    assert image["default_entity_id"] == "image.mova_v50_last_photo"
    event = configs[f"homeassistant/event/mova_local_{DID}_photo/config"]
    assert event["name"] == "Photo" and event["event_types"] == ["pet", "obstacle", "album"]
    assert event["state_topic"] == f"{BASE}/event/photo/event"
    states = d.states(DID)
    assert states[f"{BASE}/image/last_photo/image"] == JPEG
    assert json.loads(states[f"{BASE}/image/last_photo/attributes"])["file"] == "a.jpg"
    assert not any("/event/" in t for t in states)  # events never go through the retained states
    # without photo_export: neither entity
    assert not any("last_photo" in t or "_photo/" in t for t in _discovery(tmp_path, None).configs(DID))


def test_event_is_published_once_and_not_retained(tls_files, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery, "interlock", lambda *a: _true())

    async def go():
        async with ha_ctx(tls_files, tmp_path, device_name="MOVA V50", discovery_set="all", photo_export=True,
                          photo_export_dir=str(tmp_path / "media")) as (ha, (app, c, a, b)):
            topic = f"{BASE}/event/photo/event"
            await ha.until(lambda: f"homeassistant/event/mova_local_{DID}_photo/config" in ha.retained)
            app.photo_export.events.append({"event_type": "pet", "type": 158, "file": "x.jpg"})
            await ha.until(lambda: any(p.topic == topic for p in ha.pubs))
            await asyncio.sleep(0.2)
            sent = [p for p in ha.pubs if p.topic == topic]
            assert len(sent) == 1 and not sent[0].retain and topic not in ha.retained
            assert json.loads(sent[0].payload) == {"event_type": "pet", "type": 158, "file": "x.jpg"}
            assert app.photo_export.status() == {"exported": 0, "error": None, "waiting_for": None, "last_upload_failed": None,
                                                 "requests_held_until": None}
    asyncio.run(go())


async def _true():
    return True


# ---- audit fixes ----

def test_fresh_uploads_that_are_not_jpeg_cost_one_path_per_backoff(tmp_path, monkeypatch):
    monkeypatch.setattr(test_gallery, "JPEG", b"")  # every upload arrives empty
    now = [T0]
    ex, ctx, _ = make(tmp_path, [ob(f"/data/record/ai_image/{i}.jpg") for i in range(40)], clock=lambda: now[0])
    ex._pending = False
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 1 and ex._pending is True
    assert ex.status()["last_upload_failed"]["path"] == "/data/record/ai_image/0.jpg"
    assert ex.status()["requests_held_until"] is not None
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 1  # held: no new request
    now[0] += photo_export.BACKOFF + 1
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 2  # one more after the backoff, then held again


def test_no_upload_holds_requests_until_its_late_arrival(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "ANSWER_WITHIN", 0.05)
    monkeypatch.setattr(photos, "POLL", 0.01)
    ex, ctx, store = make(tmp_path, [ob(PHOTO), ob(PET, kind="158")], upload=False)
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 1
    assert ex.status()["last_upload_failed"]["path"] == PHOTO and ex._pending is True
    assert run_pass(ex, ctx) == 0 and len(requests(ctx)) == 1
    put(store, "camera/aiimg_42.jpg", JPEG)  # the late arrival
    ctx.upload = True
    assert run_pass(ex, ctx) == 2 and len(requests(ctx)) == 2  # the hold is lifted: the pet photo is asked for
    assert ex.status()["requests_held_until"] is None


def test_first_folder_under_media_is_never_created(tmp_path, monkeypatch):
    media = tmp_path / "m"
    media.mkdir()
    monkeypatch.setattr(photo_export, "MEDIA", str(media))
    ex, ctx, _ = make(tmp_path, [ob(PHOTO)], export_dir=media / "nas" / "mova")
    assert run_pass(ex, ctx) == 0 and ctx.calls == [] and not (media / "nas").exists()
    assert ex.status()["error"] == "folder: FileNotFoundError" and ex._pending is True
    (media / "nas").mkdir()  # the share is mounted
    assert run_pass(ex, ctx) == 1 and (media / "nas" / "mova").is_dir() and ex.status()["error"] is None


def test_photos_wait_starts_when_the_request_holds_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(photos, "POLL", 0.01)
    store, t = Store(tmp_path), [0.0]

    class Robot:
        async def call(self, *a):
            asyncio.get_running_loop().call_later(0.02, put, store, "camera/aiimg_42.jpg", JPEG)
            return {"code": 0}
    p = photos.Photos(Robot(), store, monotonic=lambda: t[0])

    async def go():
        await p._lock.acquire()  # the gallery's request in flight
        task = asyncio.create_task(p.get(PHOTO))
        await asyncio.sleep(0.01)
        t[0] += photos.ANSWER_WITHIN + 5  # longer than a whole wait, spent queueing
        p._lock.release()
        return await task
    assert asyncio.run(go()) == JPEG


def test_names_photos_rejects_are_skipped_and_logged_once(tmp_path, caplog):
    ex, ctx, _ = make(tmp_path, [ob("//data/record/ai_image/5.jpg"), ob("/data/record/ai_image/bad name.jpg"),
                                 ob(PHOTO)])
    caplog.set_level(logging.INFO, logger="mova_local.photo_export")
    assert run_pass(ex, ctx) == 1 and len(requests(ctx)) == 1
    ex._pending = True
    run_pass(ex, ctx)
    assert sum("does not request" in r.message for r in caplog.records) == 2


def test_state_file_failure_rearms_and_never_exports_twice(tmp_path, monkeypatch):
    ex, ctx, store = make(tmp_path, [ob(PHOTO), ob(PET)])
    real = store.write_atomic

    def broken(name, data):
        raise OSError("read-only")
    monkeypatch.setattr(store, "write_atomic", broken)
    ex._pending = False
    assert run_pass(ex, ctx) == 1 and ex.status()["error"] == "state: OSError" and ex._pending is True
    monkeypatch.setattr(store, "write_atomic", real)
    assert run_pass(ex, ctx) == 1 and len(files(tmp_path / "media")) == 4  # two photos, each once
    assert json.loads((tmp_path / "data" / photo_export.STATE).read_text())["exported"] == [PHOTO[1:], PET[1:]]


def test_pause_between_fresh_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(photo_export, "PAUSE", 0.05)
    ex, ctx, _ = make(tmp_path, [ob(f"/data/record/ai_image/{i}.jpg") for i in range(3)])
    loop_time = []

    async def go():
        start = asyncio.get_running_loop().time()
        n = await ex.export_pass(ctx)
        loop_time.append(asyncio.get_running_loop().time() - start)
        return n
    assert asyncio.run(go()) == 3 and loop_time[0] >= 0.1
