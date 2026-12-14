"""POST /talk and POST /talk_live: audio to the robot speaker through `python -m mova_local.hub.xnet talk`.

Contract (EXTRAS §6.4, PHASE2 §C5, as the private hub serves it):
- POST /talk: body = one whole FLV (AAC 16 kHz mono), 14 bytes to 4 MiB by Content-Length (none 411, out of
  range 413, not FLV 400). No xp2p info 503. One speaker at a time: wait up to 60 s, then 409. Answers when
  played: 200 {"ok": true, "result": "sent=N fails=M"}, or 502 with ok false; 504 after 180 s.
- POST /talk_live: chunked body (else 411) piped to `talk -` as it arrives; lock wait 5 s; same answer.
The client is always a subprocess: it installs its own signal handlers, which must not touch this process.

While /live.flv streams, POST /talk goes to that puller instead (LiveTalk): the robot seems to answer one
connection at a time [inferred from 08/12: a second client's talk ended with sent=0 after 10 s], so talk rides the
video's connection, as the vendor SDK does. Same answers; /talk_live is not routed there and gets 409 while video runs.
"""
import asyncio
import contextlib
import os
import re
import sys
import tempfile

from .. import httpd

TALK_MIN = 14  # inferred (reference): more than the 13-byte FLV header
TALK_MAX = 4 * 1024 * 1024
LIVE_MAX = 64 * 1024 * 1024  # reference
TALK_WAIT = 60.0  # reference: wait for the speaker
LIVE_WAIT = 5.0  # reference
TALK_TIMEOUT = 180.0  # reference; the add-on's client waits 200 s
LIVE_END = 10.0  # reference: after the upload ends, the client gets this long to finish
RESULT = ("sent=", "not ready", "bad flv")
LIVE_RESULT = re.compile(r"sent=(\d+) fails=(\d+) status=(\d+)")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # holds mova_local/
KILL_AFTER = 5.0  # VIDEO §5.6: terminate, kill after 5 s


async def end(proc):
    if proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), KILL_AFTER)
        except TimeoutError:
            proc.kill()
            await proc.wait()


class LiveTalk:
    """Talk through a running `xnet live` puller: a job is a u32 length and one whole FLV on its stdin, the answer
    one `talk sent=N fails=M status=C` line on its stderr. Every other stderr line goes on to our stderr."""

    def __init__(self, proc):
        self.proc, self.reply = proc, None
        self.reader = asyncio.ensure_future(self._lines())

    async def _lines(self):
        try:
            async for line in self.proc.stderr:
                if line.startswith(b"talk ") and self.reply is not None and not self.reply.done():
                    self.reply.set_result(line[5:].decode(errors="replace").strip())
                else:
                    sys.stderr.buffer.write(line)
                    sys.stderr.buffer.flush()
        except (OSError, ValueError):  # ValueError: a line over the reader's limit
            pass
        finally:
            if self.reply is not None and not self.reply.done():
                self.reply.set_result("")  # the puller ended

    @property
    def running(self):
        return self.proc.returncode is None and not self.reader.done()

    async def send(self, data):
        """The result line of one job ("" when the puller ended first). The caller holds the speaker lock."""
        # shortcut: a line arriving after its caller gave up would answer the next job; jobs end long before
        # TALK_TIMEOUT today. Number the jobs if that changes.
        self.reply = asyncio.get_running_loop().create_future()
        try:
            self.proc.stdin.write(len(data).to_bytes(4, "big") + data)
            await self.proc.stdin.drain()
        except (OSError, RuntimeError):
            return ""
        return await self.reply


def talker(cfg, info, agent_port, source):
    agent = f"{cfg.bind_ip or cfg.stun_ips[0]}:{agent_port}"
    return [sys.executable, "-m", "mova_local.hub.xnet", "talk", info, agent, source, cfg.product_key, cfg.device_name]


def result(stderr):
    lines = stderr.decode(errors="replace").strip().splitlines()
    return next((line for line in lines if line.startswith(RESULT)), lines[-1] if lines else "")


async def spawn(cmd, stdin):
    return await asyncio.create_subprocess_exec(*cmd, stdin=stdin, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.PIPE,
                                                env={"PATH": os.defpath, "PYTHONPATH": ROOT})


class Talk:
    def __init__(self, cfg, broker, agent_port):
        self.cfg, self.broker, self.agent_port = cfg, broker, agent_port
        self.speaker = asyncio.Lock()  # one speaker at a time
        self.live = None  # the LiveTalk of the puller behind /live.flv while it streams (set by flv.Flv)

    async def _take(self, wait):
        try:
            await asyncio.wait_for(self.speaker.acquire(), wait)
            return True
        except TimeoutError:
            return False

    def _answer(self, rc, stderr):
        return (200 if rc == 0 else 502), {"ok": rc == 0, "result": result(stderr)}, {}

    async def handle(self, req):
        chunked = "chunked" in req.headers.get("transfer-encoding", "").lower()
        if req.path == "/talk_live":
            if self.live is not None and self.live.running:
                return 409, {"error": "video is running: use /talk"}, {}
            return await self._live(req) if chunked else (411, {"error": "chunked body expected"}, {})
        length = req.headers.get("content-length", "")
        n = int(length) if length.isdigit() and not chunked else 0
        if not TALK_MIN <= n <= TALK_MAX:
            return (413, {"error": "body too large or too small"}, {}) if n else (411, {"error": "length needed"}, {})
        data = await req.body(TALK_MAX)
        if data[:3] != b"FLV":
            return 400, {"error": "not FLV"}, {}
        info = self.broker.xp2p_info
        if info is None:
            return 503, {"error": "no xp2p info from the robot yet"}, {}
        if not await self._take(TALK_WAIT):
            return 409, {"error": "speaker busy"}, {}
        try:
            live = self.live
            if live is not None and live.running:
                try:
                    line = await asyncio.wait_for(live.send(data), TALK_TIMEOUT)
                except TimeoutError:
                    return 504, {"error": "talk timeout"}, {}
                m = LIVE_RESULT.fullmatch(line)
                ok = bool(m) and int(m[1]) > 0 and m[2] == "0" and m[3] == "200"
                return (200 if ok else 502), {"ok": ok, "result": line or "the video connection ended"}, {}
            # a file, not stdin: the client paces a file by its tag timestamps. 0600, deleted after playing.
            with tempfile.NamedTemporaryFile(suffix=".flv") as f:
                f.write(data)
                f.flush()
                proc = await spawn(talker(self.cfg, info, self.agent_port, f.name), asyncio.subprocess.DEVNULL)
                try:
                    _, err = await asyncio.wait_for(proc.communicate(), TALK_TIMEOUT)
                except TimeoutError:
                    return 504, {"error": "talk timeout"}, {}
                finally:
                    await end(proc)
            return self._answer(proc.returncode, err)
        finally:
            self.speaker.release()

    async def _live(self, req):
        info = self.broker.xp2p_info
        if info is None:
            return 503, {"error": "no xp2p info from the robot yet"}, {}
        if not await self._take(LIVE_WAIT):
            return 409, {"error": "speaker busy"}, {}
        try:
            proc = await spawn(talker(self.cfg, info, self.agent_port, "-"), asyncio.subprocess.PIPE)
            errs = asyncio.ensure_future(proc.stderr.read())
            try:
                async for piece in req.chunks(LIVE_MAX):
                    proc.stdin.write(piece)
                    await proc.stdin.drain()
            except (httpd.BadRequest, ConnectionError, TimeoutError, asyncio.IncompleteReadError):
                pass  # the uploader left or sent too much: end the talk with what arrived
            finally:
                with contextlib.suppress(OSError):
                    proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), LIVE_END)
                except TimeoutError:
                    pass
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
            return self._answer(proc.returncode, await errs)
        finally:
            self.speaker.release()
