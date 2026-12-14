"""CLI with the same contract as our C wrappers, so the hub can swap them:

  python -m mova_local.hub.xnet pull <xp2p_info> <agent_ip> [<PK> <DN>]          FLV on stdout, logs on stderr
  python -m mova_local.hub.xnet talk <xp2p_info> <agent_ip> <file.flv|-> [<PK> <DN>]   prints sent=N fails=M
  python -m mova_local.hub.xnet live <xp2p_info> <agent_ip> [<PK> <DN>]          pull, plus talk jobs on stdin

<PK> <DN> default to $XNET_PRODUCT_ID / $XNET_DEVICE_NAME (the C wrappers had them compiled in).
pull stops when stdout closes, on SIGTERM/SIGINT, when the robot ends the stream, or after 15 s without data.
talk paces a file by its tag timestamps; "-" sends each audio tag from stdin as it arrives.
live: the robot seems to answer one connection at a time [inferred from 08/12: a talk client next to a running pull
ended with sent=0 after 10 s, and second pulls stalled], so talk during video rides the pull's connection, as the vendor SDK does: each job on stdin is a u32 length and
one whole FLV, sent on a stream of its own (ids go up by 2) and ended with a stream close frame; one line
`talk sent=N fails=M status=C` per job on stderr.
"""
import asyncio
import os
import signal
import sys
import threading
import time

from . import client, wire

STALL = 15.0  # inferred: give up after 15 s without data
# observed 12/12 (V50, fw 4.3.9): a robot that will answer the video request answers it at once ("200 OK" 8 ms after
# the request, first FLV bytes within 0.1 s). One asked before its video service is ready is never answered on that
# connection. Without an answer by then, stop, so that the caller opens a fresh connection (camera.RT_ATTEMPTS).
# An L40s Pro Ultra (fw 4.3.9_3909) answered in 66 to 93 ms, and its unanswered pulls stayed silent for 2 s [observed
# by a tester, PR #19].
ANSWER_WAIT = 1.0
FIRST_DATA_WAIT = 3.0  # after the answer: the V50 sends its first bytes within 0.1 s; a later start is not cut at 1 s
STATUS_TIMEOUT = 10.0  # inferred
TAIL = 1.5  # let the tail play before closing
JOB_MAX = 4 * 1024 * 1024  # a talk job on stdin; the hub's /talk takes no more
USAGE = __doc__.split("\n\n")[1]


def err(*a):
    print(*a, file=sys.stderr, flush=True)


def ids(args):
    pk = args[0] if args else os.environ.get("XNET_PRODUCT_ID", "")
    dn = args[1] if len(args) > 1 else os.environ.get("XNET_DEVICE_NAME", "")
    if not pk or not dn:
        raise SystemExit("product id and device name needed (arguments or XNET_PRODUCT_ID / XNET_DEVICE_NAME)")
    return pk, dn


def stop_on_signals():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return stop


async def open_session(info, agent, pk, dn):
    """The session, None when the robot did not answer (handshake), False on bad arguments (info, ids, port)."""
    ip, _, port = agent.partition(":")  # "ip" or "ip:port" (tests and harness use another port)
    try:
        return await client.connect(info, ip, pk, dn, int(port or client.AGENT_PORT))
    except client.XnetError as e:
        err(f"not ready ({e})")
        return None
    except (ValueError, OverflowError) as e:  # a config error: not "try again in a minute"
        err(f"not ready ({e})")
        return False


async def pipe_writer():
    """stdout as a non-blocking stream when it is a pipe (the hub's case), else None."""
    loop = asyncio.get_running_loop()
    try:
        transport, proto = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, sys.stdout.buffer)
    except (ValueError, OSError):  # a regular file or a terminal: plain writes
        return None
    return asyncio.StreamWriter(transport, proto, None, loop)


async def voice(s, sid, data):
    """One talk job inside an open session: the voice request on stream sid, each audio tag of the FLV paced by
    its timestamp, the tail, then the stream close. Always prints its result line."""
    sent = fails = code = 0
    try:
        resp = client.voice_request(s, sid=sid)
        try:
            code = await asyncio.wait_for(resp.status, STATUS_TIMEOUT)
        except TimeoutError:
            pass
        if code == 200:
            t0 = time.monotonic()
            for kind, ts, tag in tags(data):
                if kind != 8:  # audio tags only
                    continue
                wait = ts / 1000 - (time.monotonic() - t0)
                if wait > 0:
                    await asyncio.sleep(wait)
                if s.closed.done():
                    fails += 1
                    continue
                s.write_frame(sid, wire.BODY, client.chunk(tag))
                sent += 1
            await asyncio.sleep(TAIL)
    finally:
        s.handlers.pop(sid, None)
        if not s.closed.done():
            s.write_frame(sid, wire.STREAM_CLOSE)
        err(f"talk sent={sent} fails={fails} status={code}")


async def talk_jobs(s, loop):
    q, buf, sid = stdin_chunks(loop), bytearray(), client.REQUEST_SID
    while True:
        while len(buf) < 4 or len(buf) < 4 + int.from_bytes(buf[:4], "big"):
            if len(buf) >= 4 and int.from_bytes(buf[:4], "big") > JOB_MAX:
                err("talk job too large; no more jobs")
                return
            b = await q.get()
            if not b:
                return
            buf += b
        n = int.from_bytes(buf[:4], "big")
        data = bytes(buf[4:4 + n])
        del buf[:4 + n]
        sid += 2
        await voice(s, sid, data)


async def pull(info, agent_ip, pk, dn, out=None, talk=False):
    stop = stop_on_signals()
    s = await open_session(info, agent_ip, pk, dn)
    if not s:
        return client.NOT_READY if s is None else 1
    err("[event] ready")
    pipe = await pipe_writer() if out is None else None
    out = out if out is not None else sys.stdout.buffer
    last, reason, jobs, resp, first = time.monotonic(), "stalled", None, None, None
    asked = last
    try:
        resp = client.live_request(s)
        err("recv started")
        if talk:
            jobs = asyncio.ensure_future(talk_jobs(s, asyncio.get_running_loop()))
        stopper = asyncio.ensure_future(stop.wait())
        while True:
            get = asyncio.ensure_future(resp.body.get())
            now = time.monotonic()
            wait = STALL - (now - last)
            waiting = {get, stopper, s.closed}
            if not resp.status.done():  # ANSWER_WAIT bounds the answer; once it is in, only STALL applies
                wait = min(wait, ANSWER_WAIT - (now - asked))
                waiting.add(resp.status)
            elif first is None:  # answered, no data yet: not STALL, the caller's retries need the time
                wait = min(wait, ANSWER_WAIT + FIRST_DATA_WAIT - (now - asked))
            done, _ = await asyncio.wait(waiting, timeout=max(0.0, wait), return_when=asyncio.FIRST_COMPLETED)
            if get not in done:
                get.cancel()
                if done == {resp.status}:  # answered in time, no data yet: keep waiting
                    continue
                reason = "signal" if stopper in done else "peer closed" if s.closed in done else \
                    "stalled" if resp.status.done() else "no answer"
                break
            if first is None:
                first = time.monotonic() - asked
            piece = get.result()
            if piece is None:
                reason = "stream end"
                break
            try:
                if pipe is None:
                    out.write(piece)
                    out.flush()
                else:  # a slow reader must not keep us from seeing a stop signal
                    pipe.write(piece)
                    drain = asyncio.ensure_future(pipe.drain())
                    await asyncio.wait({drain, stopper}, return_when=asyncio.FIRST_COMPLETED)
                    if not drain.done():
                        drain.cancel()
                        reason = "signal"
                        break
                    drain.result()
            except (BrokenPipeError, ConnectionResetError, ValueError, OSError):
                reason = "reader closed"
                break
            last = time.monotonic()
        stopper.cancel()
    finally:
        if jobs is not None:
            jobs.cancel()
            await asyncio.wait([jobs])  # a job in flight closes its stream and prints its line first
        s.close()
        status = resp.status.result() if resp is not None and resp.status.done() else "none"
        data = "none" if first is None else f"{int(first * 1000)}ms"
        err(f"end stop={int(reason not in ('stalled', 'no answer'))} reason={reason} idle={int(time.monotonic() - last)}s "
            f"status={status} first_data={data}")
    return 0


def tags(buf, off=13):
    """(type, timestamp ms, tag bytes incl. PreviousTagSize) from FLV bytes after the 13-byte header."""
    while off + 11 <= len(buf):
        size = int.from_bytes(buf[off + 1:off + 4], "big")
        ts = int.from_bytes(buf[off + 4:off + 7], "big") | buf[off + 7] << 24
        end = off + 11 + size + 4
        if end > len(buf):
            return
        yield buf[off], ts, bytes(buf[off:end])
        off = end


def stdin_chunks(loop):
    """Queue of stdin reads, filled by a daemon thread: a blocked read never holds up exit."""
    q = asyncio.Queue()

    def run():
        while True:
            try:
                b = os.read(0, 65536)  # raw fd: a buffered reader's lock would abort exit while a read is pending
            except OSError:
                b = b""
            try:
                loop.call_soon_threadsafe(q.put_nowait, b)
            except RuntimeError:  # the loop is gone: we are exiting
                return
            if not b:
                return
    threading.Thread(target=run, daemon=True).start()
    return q


async def stdin_tags(loop):
    q, buf, off = stdin_chunks(loop), bytearray(), 13
    while len(buf) < 13:
        b = await q.get()
        if not b:
            break
        buf += b
    if len(buf) < 13 or buf[:3] != b"FLV":
        err("bad flv on stdin")
        return
    while True:
        for kind, ts, tag in tags(buf, off):
            off += len(tag)
            yield kind, ts, tag
        del buf[:off]
        off = 0
        b = await q.get()
        if not b:
            return
        buf += b


async def talk(info, agent_ip, source, pk, dn):
    loop = asyncio.get_running_loop()
    data = None
    if source != "-":
        try:
            with open(source, "rb") as f:
                data = f.read()
        except OSError as e:
            err(f"open flv: {e}")
            return 2
        if len(data) < 13 or data[:3] != b"FLV":
            err("bad flv")
            return 2
    stop = stop_on_signals()
    s = await open_session(info, agent_ip, pk, dn)
    if not s:
        return 1
    count = {"sent": 0, "fails": 0}
    try:
        resp = client.voice_request(s)
        try:
            code = await asyncio.wait_for(resp.status, STATUS_TIMEOUT)
        except TimeoutError:
            code = 0
        err(f"send service status={code}")
        if code != 200:
            return 1

        async def each():
            if data is not None:
                t0 = time.monotonic()
                for kind, ts, tag in tags(data):
                    wait = ts / 1000 - (time.monotonic() - t0)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    yield kind, tag
            else:
                async for kind, _, tag in stdin_tags(loop):
                    yield kind, tag

        async def send_all():
            async for kind, tag in each():
                if kind != 8:  # audio tags only
                    continue
                if s.closed.done():
                    count["fails"] += 1
                    continue
                s.write_frame(client.REQUEST_SID, wire.BODY, client.chunk(tag))
                count["sent"] += 1
        sender, stopper = asyncio.ensure_future(send_all()), asyncio.ensure_future(stop.wait())
        await asyncio.wait({sender, stopper}, return_when=asyncio.FIRST_COMPLETED)
        sender.cancel()
        stopper.cancel()
        if not stop.is_set():
            await asyncio.sleep(TAIL)
        for _ in range(int(5 / 0.05)):  # inferred: wait (bounded) for the last retransmits
            if s.tx.idle() or s.closed.done() or stop.is_set():
                break
            await asyncio.sleep(0.05)
    finally:
        s.close()
        err(f"sent={count['sent']} fails={count['fails']}")
    return 1 if count["fails"] else 0


def main(argv):
    if len(argv) >= 3 and argv[0] in ("pull", "live") and len(argv) in (3, 5):
        return asyncio.run(pull(argv[1], argv[2], *ids(argv[3:]), talk=argv[0] == "live"))
    if len(argv) >= 4 and argv[0] == "talk" and len(argv) in (4, 6):
        return asyncio.run(talk(argv[1], argv[2], argv[3], *ids(argv[4:])))
    err(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
