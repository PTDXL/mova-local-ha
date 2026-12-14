"""Photo export (option `photo_export`): every new obstacle or pet photo of the live map, copied to a folder under
/media with a JSON sidecar, plus the "Last photo" image and "Photo" event entities (discovery.py).

A pass runs once after start-up and once after every task, when the robot is back on the dock and idle there
(finished_on_dock) for SETTLE seconds. It never runs while cleaning, returning, washing or remote controlled.
Photos come through gallery's photos.Photos, so the guard, the ledger and "one 4/6 per path ever" (RULES R2, R3)
apply unchanged; this module never touches the ledger except to read it. A path already ledgered but not cached
can never be fetched again: it is skipped without a robot call. With `obstacle_photos` off only cached photos
are exported.

A fresh request that brings no JPEG ends the pass and holds fresh requests for BACKOFF seconds (cached photos and
late arrivals are still exported; the late arrival of that photo lifts the hold), so a robot that does not upload
cannot spend its one-time paths. The trigger reads only robot state cached after the last robot (re)connect.

Files: <photo_export_dir>/<YYYY-MM-DD>/<HHMMSS>_<type>_<n>.jpg and .json, local time of the export (the map
carries no capture time per obstacle). Written to a temp file in the same folder, then renamed; a taken name gets
the next n. Exported robot paths are kept in /data/photo_export.json so nothing is exported twice.
"""
import asyncio
import collections
import json
import logging
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

from . import entities as ent
from . import gallery, mapimg
from .commands import RateLimited
from .photos import FILENAME, Photos
from .tables import ObstacleType

log = logging.getLogger(__name__)

STATE = "photo_export.json"
STATE_MAX = 5000  # inferred: newest exported robot paths kept; far more than one map holds
TICK = 10.0  # inferred: seconds between state checks
SETTLE = 60.0  # inferred: the robot must stay finished on the dock this long, so the last map frame is in
CAP = 30  # photos fetched per pass at most
PAUSE = 1.0  # s between two fresh requests, so a pass stays far below the global command cap (20 per 10 s)
BACKOFF = 6 * 3600.0  # s without a fresh request after one that brought no photo (unless it arrives late)
EVENTS_MAX = CAP  # pending HA events kept while HA's broker is away
MEDIA = "/media"  # the add-on's media:rw map
DONE = ("charging", "charging_completed", "drying", "dust_bag_drying")  # ent.state keys of a robot back on the dock


# (siid, piid) the trigger reads: these must be in the cache and fresh; the others only fresh when present
REQUIRED = ((2, 1), (3, 2), (4, 7))  # state, charging status, task status: CORE, read at every connect
OPTIONAL = ((2, 2), (4, 1), (4, 17), (4, 25))  # error, status, paused, station status


def stale(c, since):
    """The first value finished_on_dock waits for, as "siid.piid", or None when all are fresh."""
    after = int(since * 1000)  # cache update times are ms (robot.Robot._cache_items)
    for k in REQUIRED + OPTIONAL:
        if (k in c or k in REQUIRED) and (k not in c or not isinstance(c[k][1], int) or c[k][1] < after):
            return f"{k[0]}.{k[1]}"
    return None


def finished_on_dock(c, since):
    """Fail closed: a known docked state (2.1 through ent.state), no open task, no mop washing, and every value read
    here updated at or after `since` (epoch s of the last robot connect; None = unknown, never finished)."""
    if since is None or stale(c, since) is not None:
        return False
    return ent.state(c)[0] in DONE and ent.on_dock(c) and not ent.task_open(c) and not ent.washing(c) \
        and not ent.washing_paused(c)


def check_dir(folder):
    """Raise OSError unless folder can be written. Creates folders below the first one under /media only: that one
    is HA's media folder or a network share's mount point, and a missing share must not fill the local disk."""
    media, parts = Path(MEDIA).parts, Path(os.path.normpath(folder)).parts
    if parts[:len(media)] == media and len(parts) > len(media) and not Path(MEDIA, parts[len(media)]).is_dir():
        raise FileNotFoundError("the first folder under /media is missing (a network share not mounted?)")
    folder.mkdir(parents=True, exist_ok=True)
    if not os.access(folder, os.W_OK):
        raise PermissionError("no write access")


def type_name(kind):
    """`pet` for 158, the lower-case ObstacleType name for a known type, else `type<id>`."""
    try:
        return ObstacleType(kind).name.lower()
    except ValueError:
        return f"type{int(kind)}"


def _room(saved, x, y):
    """(room id, name) of the saved map's room under x, y (mapimg.current_room), else (None, None)."""
    try:
        # ints: current_room indexes the room grid with (x - left) // grid
        rid = mapimg.current_room(saved, {"x": round(x), "y": round(y)}) if saved is not None else None
        return (rid, saved.rooms[str(rid)]["name"]) if rid is not None else (None, None)
    except Exception:  # robot data: no room rather than no photo
        return None, None


def _write_new(folder, stem, jpeg, sidecar):
    """Write <stem>_<n>.jpg and .json under folder, n from the stem's own n upward until free. Returns the jpg."""
    folder.mkdir(parents=True, exist_ok=True)
    base, _, n = stem.rpartition("_")
    n = int(n)
    while (folder / f"{base}_{n}.jpg").exists() or (folder / f"{base}_{n}.json").exists():
        n += 1  # never overwrite; one writer (this add-on), so a check then rename is enough
    jpg = folder / f"{base}_{n}.jpg"
    for target, data in ((jpg, jpeg), (jpg.with_suffix(".json"), json.dumps({**sidecar, "file": jpg.name},
                                                                             indent=1).encode())):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{target.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return jpg


class PhotoExport:
    def __init__(self, store, gallery_, export_dir, online=lambda: True, saved=lambda: None, request_map=None,
                 connected_at=lambda: None, clock=time.time, monotonic=time.monotonic):
        """gallery_: the Gallery provider (its Photos is shared). saved(): the saved map's Frame or None (rooms).
        request_map: async () -> Frame or None, used once at start-up when no live map is known yet.
        connected_at(): epoch s of the last robot (re)connect, or None (robot.Robot.connected_at)."""
        self.store, self.gallery, self.dir = store, gallery_, Path(export_dir)
        self.online, self.saved, self.request_map, self.connected_at = online, saved, request_map, connected_at
        self._clock, self._mono = clock, monotonic
        self._cached = Photos(None, store, request=False)  # cache and late arrivals only, never a robot call
        self._pending, self._startup, self._since = True, True, None
        self._logged = set()  # paths already logged as skipped
        self._hold_until, self._failed = 0.0, None  # fresh-request backoff and the path that brought nothing
        self._dirty = False  # the state file is behind self.exported
        self.waiting_for = None  # diagnostic: the value not updated since the robot connected, as "siid.piid" (#21)
        self.error = None  # diagnostic: why the last pass could not write
        self.last_upload_failed = None  # {"at", "path"} of the last fresh request that brought no JPEG
        self.last = None  # (jpeg bytes, sidecar) of the newest export: the image entity
        self.events = collections.deque(maxlen=EVENTS_MAX)  # sidecars for the event entity, drained by discovery
        state = store.read_json(STATE)
        paths = state.get("exported") if isinstance(state, dict) else None
        self.exported = [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []
        self._done = set(self.exported)

    def status(self):
        return {"exported": len(self.exported), "error": self.error, "waiting_for": self.waiting_for, "last_upload_failed": self.last_upload_failed,
                "requests_held_until": datetime.fromtimestamp(self._hold_until).astimezone().isoformat(
                    timespec="seconds") if self._hold_until > self._clock() else None}

    def _ready(self, ctx):
        if not self.online():
            return False
        since = self.connected_at()
        waiting = stale(ctx.cache, since) if since is not None else None
        if waiting != self.waiting_for and waiting is not None:
            log.info("photo export: waiting for property %s, not updated since the robot connected", waiting)
        self.waiting_for = waiting
        return finished_on_dock(ctx.cache, since)

    def due(self, ctx, now):
        """True when a pass should run now. Any state but finished on the dock arms the next pass."""
        if not self._ready(ctx):
            self._since = None
            if self.online():
                self._pending = True
            return False
        if self._since is None:
            self._since = now
        return self._pending and now - self._since >= SETTLE

    async def run(self, ctx):
        while True:
            await asyncio.sleep(TICK)
            try:
                if self.due(ctx, self._mono()):
                    self._pending = False
                    await self.export_pass(ctx)
            except Exception as e:  # robot data or a mount problem must never end the loop
                log.warning("photo export pass failed: %s", type(e).__name__)

    def _fail(self, what, e):
        reason = f"{what}: {type(e).__name__}"
        if self.error != reason:
            log.warning("photo export: %s is not writable (%s); nothing exported", self.dir, reason)
        self.error = reason
        self._pending = True  # nothing more was asked of the robot: try again next tick

    def _once(self, path, message, *args):
        if path not in self._logged:
            self._logged.add(path)
            log.info("photo export: " + message, *args)

    def _write_state(self):
        try:
            self.store.write_atomic(STATE, json.dumps({"exported": self.exported}).encode())
        except OSError as e:
            self._fail("state", e)
            return False
        self._dirty = False
        return True

    async def export_pass(self, ctx):
        """Export the live map's new photos, CAP fresh requests at most. Returns the number exported."""
        if self._dirty and not self._write_state():
            return 0
        if self._startup and ctx.map is None and self.request_map is not None:
            try:
                await self.request_map()
            except Exception as e:  # RateLimited, offline, timeout, robot error: the pass goes on without a map
                log.info("photo export: map request failed: %s", type(e).__name__)
        self._startup = False
        obs = ctx.map.get("obstacles") if isinstance(ctx.map, dict) else None
        if obs is None:
            self._pending = True  # no map yet (a docked robot may not answer the request): try again next tick
            return 0
        todo = []
        for o in obs:
            file = gallery._photo_file(o)
            path = file.removeprefix("/") if file else None  # the same prefix rule as photos.Photos.get
            if path is None or path in self._done:
                continue
            if not FILENAME.fullmatch(path):
                self._once(path, "obstacle %d has a photo name the add-on does not request; skipped", o["n"])
                continue
            todo.append((o, file, path))
        if not todo:
            return 0
        try:
            await asyncio.to_thread(check_dir, self.dir)
        except OSError as e:
            self._fail("folder", e)
            return 0
        photos, done, tried, held, saved = self.gallery.photos(ctx), 0, 0, False, ()
        for o, file, path in todo:
            if tried >= CAP or not self._ready(ctx):
                break
            fresh, data = False, await self._cached.get(file)
            if data is None:
                if self.store.ledger_has(path):
                    self._once(path, "obstacle %d was asked for once already and never arrived; it cannot be asked "
                                     "again (R3)", o["n"])
                    continue
                if not photos.request:
                    continue  # obstacle_photos off: only what is already on disk
                if self._clock() < self._hold_until:
                    held = True  # an earlier request brought nothing: wait for its late arrival or the backoff
                    continue
                if tried:
                    await asyncio.sleep(PAUSE)
                tried, fresh = tried + 1, True
                try:
                    data = await photos.get(file)
                except RateLimited:
                    log.info("photo export: command cap reached; the rest waits for the next pass")
                    self._pending = True
                    break
            if data is None or not data.startswith(b"\xff\xd8\xff"):
                if not fresh:
                    self._once(path, "obstacle %d: the stored photo is not a JPEG; skipped", o["n"])
                    continue
                # the robot is not uploading (or sent no JPEG): stop before more one-time paths are spent
                self.last_upload_failed = {"at": datetime.fromtimestamp(self._clock()).astimezone().isoformat(
                    timespec="seconds"), "path": "/" + path}
                self._hold_until, self._failed = self._clock() + BACKOFF, path
                log.warning("photo export: obstacle %d brought no photo; no new request for %.0f h", o["n"],
                            BACKOFF / 3600)
                held = True
                break
            if saved == ():  # built once per pass, only when a photo is saved
                frame = self.saved()
                try:
                    saved = await asyncio.to_thread(mapimg.build, frame) if frame is not None else None
                except Exception:  # robot data: no rooms rather than no photos
                    saved = None
            if not await self._save(o, path, data, saved):
                break
            if path == self._failed:  # its late arrival: the robot uploads after all
                self._hold_until, self._failed = 0.0, None
            done += 1
            if self._dirty:
                break  # the state file could not be written: stop until it can
        if held:
            self._pending = True  # late arrivals are picked up on the next ticks; requests wait for the backoff
        return done

    async def _save(self, o, path, data, saved):
        now = datetime.fromtimestamp(self._clock()).astimezone()
        kind = type_name(o["type"])
        rid, rname = _room(saved, o["x"], o["y"])
        sidecar = {"event_type": "pet" if o["type"] == ObstacleType.PET else "obstacle", "type": o["type"],
                   "type_name": kind, "room_id": rid, "room_name": rname, "x": o["x"], "y": o["y"],
                   "possibility": o["possibility"], "object_id": o.get("object_id"), "robot_path": "/" + path,
                   "exported_at": now.isoformat(timespec="seconds"), "time_source": "export"}
        folder = self.dir / now.strftime("%Y-%m-%d")
        try:
            jpg = await asyncio.to_thread(_write_new, folder, f"{now:%H%M%S}_{kind}_{o['n']}", data, sidecar)
        except OSError as e:
            self._fail("write", e)  # the photo stays in the cache: the next try needs no robot call
            return False
        self.error = None
        sidecar["file"] = str(jpg.relative_to(self.dir))
        self.exported = (self.exported + [path])[-STATE_MAX:]
        self._done.add(path)  # in memory first: the files exist, so never again in this run even if the state fails
        self._dirty = True
        self.last = (data, sidecar)
        self.events.append(sidecar)
        log.info("photo export: %s saved", sidecar["file"])
        self._write_state()
        return True
