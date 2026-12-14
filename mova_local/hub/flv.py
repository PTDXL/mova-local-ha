"""Hub HTTP (VIDEO §5.6): GET /live.flv streams a puller's stdout, one puller for all viewers
(flv_fanout.py); GET /status; POST /talk and POST /talk_live go to hub/talk.py when given.

Puller contract: <puller> <xp2p_info> <agent ip:port> <PK> <DN>, FLV on stdout, stops on SIGTERM; talk jobs on
stdin and their result lines on stderr (talk.LiveTalk). The puller is our own client
(`python -m mova_local.hub.xnet live`). Always an argument list, never a shell (R5).
inferred: the source-IP allowlist covers /status as well as /live.flv.
"""
import asyncio
import contextlib
import logging
import os
import sys

from .xnet import info as xinfo
from .. import httpd
from ..broker import _peer_ip
from .flv_fanout import Feed
from .talk import ROOT, LiveTalk, end
from .xnet.client import NOT_READY

log = logging.getLogger(__name__)

FIRST_CHUNK = 18.0  # inferred: the puller gives up after 15 s; ends a hung one that later viewers keep waiting for
READ_TIMEOUT = 20.0  # inferred: the puller stops itself after 15 s without data
# observed 12/12 (V50, fw 4.3.9): the robot sometimes streams its microphone only (AAC tags, no video tag; Home
# Assistant: "Stream has no video"). The first video tag comes within a second of the first bytes; without one by
# then, this is not the video: 502, and the add-on pulls again.
VIDEO_WAIT = 4.0
HEAD_MAX = 4 * 1024 * 1024


def has_video(buf):
    """True once buf (the stream from its first byte) holds a video tag, False if not yet, None if it is not FLV."""
    if len(buf) < 13:
        return False
    if buf[:3] != b"FLV":
        return None
    off = 13
    while off + 11 <= len(buf):
        if buf[off] & 0x1F == 9:
            return True
        off += 11 + int.from_bytes(buf[off + 1:off + 4], "big") + 4
    return False


def puller(cfg, info, agent_port):
    agent = f"{cfg.bind_ip or cfg.stun_ips[0]}:{agent_port}"
    return [sys.executable, "-m", "mova_local.hub.xnet", "live", info, agent, cfg.product_key, cfg.device_name]


async def stop(proc):
    """end(proc), finished even when the caller is cancelled meanwhile: the next puller starts once it returns."""
    ending = asyncio.ensure_future(end(proc))
    try:
        await asyncio.shield(ending)
    except asyncio.CancelledError:
        await ending  # the shield alone would let the caller go before the puller is gone
        raise


class Flv:
    stun = None  # set with xp2p_from_stun

    def __init__(self, cfg, broker, agent_port=None, talk=None):
        self.cfg, self.broker, self.talk = cfg, broker, talk
        self.agent_port = agent_port or cfg.stun_port
        self.allow = {_peer_ip(ip) for ip in cfg.flv_allow}
        self._feed = None  # the one running puller and its viewers

    async def handle(self, req):
        if _peer_ip(req.peer or "") not in self.allow:
            return 403, {"error": "forbidden"}, {}
        if req.path in ("/talk", "/talk_live") and self.talk is not None:
            if req.method != "POST":
                return 405, {"error": "method not allowed"}, {"Allow": "POST"}
            return await self.talk.handle(req)
        if req.method != "GET":
            return 405, {"error": "method not allowed"}, {"Allow": "GET"}
        if req.path == "/status":
            age = self.broker.age()
            return 200, {"xp2p_info": self.broker.xp2p_info is not None,
                         "age_s": None if age is None else round(age, 1)}, {}
        if req.path == "/live.flv":
            return await self._live()
        return 404, {"error": "not found"}, {}

    def _info_from_stun(self):
        addr = self.stun.robot_addr if self.stun is not None else None
        if addr is None:
            return None
        peer = xinfo.peer_name((self.cfg.stun_ips[0], self.agent_port), addr)
        log.info("using the robot's STUN address, port %s", addr[1])
        return xinfo.encrypt_info(peer, self.cfg.product_key, self.cfg.device_name)

    async def _live(self):
        """Join the running puller or start it: the robot serves one pull at a time."""
        while self._feed is not None:
            feed = self._feed
            if feed.task.done():
                break
            if feed.readers and feed.status is None:
                return await feed.join()
            await asyncio.wait({feed.task})  # the previous puller still holds the robot's one connection
        self._feed = Feed(self._pull)
        return await self._feed.join()

    async def _pull(self):
        info = self.broker.xp2p_info if self.stun is None else self._info_from_stun()
        if info is None:
            return 503, {"error": "no xp2p info from the robot yet"}, {}
        proc = await asyncio.create_subprocess_exec(*puller(self.cfg, info, self.agent_port),
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE,
                                                    env={"PATH": os.defpath, "PYTHONPATH": ROOT})
        live = LiveTalk(proc)  # also passes the puller's log lines on
        eof = False
        try:
            first = await asyncio.wait_for(proc.stdout.read(httpd.CHUNK), FIRST_CHUNK)
            eof = not first
            if eof:  # the puller ended by itself: let its exit code arrive before stop() could signal it
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 2)
        except asyncio.CancelledError:
            await stop(proc)
            raise
        except TimeoutError:
            first = b""
        if not first:
            await stop(proc)
            if proc.returncode == NOT_READY:
                # live 13/12 (V50): after its Wi-Fi reconnects (an add-on restart is enough) the robot's video service
                # answers at no address until it reports a new one, a minute or two later
                log.info("the robot's video service does not answer at the address it reported")
                return 504, {"error": "the robot's video service is unreachable"}, {}
            log.debug("the puller gave no data (exit %s)", proc.returncode)  # expected while the robot starts up
            return 502, {"error": "no video from the robot"}, {}
        head, deadline = bytearray(first), asyncio.get_running_loop().time() + VIDEO_WAIT
        while has_video(head) is False and len(head) < HEAD_MAX:
            left = deadline - asyncio.get_running_loop().time()
            try:
                piece = await asyncio.wait_for(proc.stdout.read(httpd.CHUNK), left) if left > 0 else b""
            except asyncio.CancelledError:
                await stop(proc)
                raise
            except TimeoutError:
                piece = b""
            if not piece:
                await stop(proc)
                log.warning("the robot sent no video in its first %.0f s (audio only, %d bytes)", VIDEO_WAIT, len(head))
                return 502, {"error": "no video from the robot (audio only)"}, {}
            head += piece
        first = bytes(head)
        if self.talk is not None:
            self.talk.live = live  # video flows: talk now rides this connection

        async def close():
            if self.talk is not None and self.talk.live is live:
                self.talk.live = None  # before the puller is told to stop: a later talk opens its own connection
            await stop(proc)

        async def read():
            try:
                return await asyncio.wait_for(proc.stdout.read(httpd.CHUNK), READ_TIMEOUT)
            except TimeoutError:
                return b""
        return 200, httpd.Stream(read, close, first, live=True), \
            {"Content-Type": "video/x-flv", "Cache-Control": "no-cache"}
