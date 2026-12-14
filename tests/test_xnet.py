"""xnet client: crypto, wire formats, the xntp receiver and sender, and loopback runs of
the CLI against a fake device (with packet loss). All addresses are RFC 5737 / loopback, all data synthetic."""
import asyncio
import io
import ipaddress
import os
import pathlib
import signal
import struct
import sys
import time

import pytest

from mova_local.hub import stun
from mova_local.hub.xnet import __main__ as cli, client, info, wire, xntp

sys.path.insert(0, str(pathlib.Path(__file__).parent))
from xnet_device import Device  # noqa: E402

PK, DN = "TESTPK0001", "dev"
AGENT, OUTER = ("192.0.2.10", 20002), ("198.51.100.7", 40000)


# --- info ---
def test_aes_fips197_vector():
    rk = info._round_keys(bytes(range(16)))
    assert info.aes128_block(rk, bytes.fromhex("00112233445566778899aabbccddeeff")).hex() == \
        "69c4e0d86a7b0430d8cdb78070b4c55a"


def test_peer_name_round_trip():
    peer = info.peer_name(AGENT, OUTER)
    assert all(c in info.B62 for c in peer)
    assert info.peer_addrs(peer) == (AGENT, OUTER)


def test_info_round_trip_and_wrong_ids():
    peer = info.peer_name(AGENT, OUTER)
    xi = info.encrypt_info(peer, PK, DN)
    assert xi.startswith("XP2P") and xi.endswith("%2.4.50")
    assert info.decrypt_info(xi, PK, DN) == peer
    with pytest.raises(ValueError):
        info.decrypt_info(xi, PK, "other")
    with pytest.raises(ValueError):
        info.decrypt_info("nonsense", PK, DN)


def test_client_name_and_sig():
    peer = info.peer_name(AGENT, OUTER)
    name = info.client_name(peer)
    assert len(name) == 16 and name[:8] == peer[:8]
    assert len(info.sig(PK, DN)) == 32


# --- wire ---
def test_client_shows_the_agent_from_its_stun_source_address():
    """A hub behind a port forward: the peer is told the agent's address as STUN reports it, not the one we use."""
    async def go():
        s = client.Session(info.peer_name(AGENT, OUTER), ("192.168.50.2", 20002))
        assert s.shown_agent == ("192.168.50.2", 20002)
        reply = stun.reply(wire.stun_request(), ("192.0.2.5", 5000), ("192.0.2.5", 20002))
        s.datagram_received(reply, ("192.168.50.2", 20002))
        assert s.shown_agent == ("192.0.2.5", 20002) and await s.stun == ("192.0.2.5", 5000)
    asyncio.run(go())


def test_frames_split_across_feeds():
    data = wire.frame(5, wire.HEAD, b"head") + wire.frame(5, wire.BODY, b"x" * 300) + wire.frame(5, wire.END)
    f, got = wire.Frames(), []
    for i in range(0, len(data), 7):
        got += f.feed(data[i:i + 7])
    assert got == [(5, wire.HEAD, b"head"), (5, wire.BODY, b"x" * 300), (5, wire.END, b"")]


def test_dechunk_byte_by_byte():
    body = b"5\r\nhello\r\n10\r\n" + b"y" * 16 + b"\r\n0\r\n\r\n"
    d, out = wire.Dechunk(), b""
    for i in range(len(body)):
        out += d.feed(body[i:i + 1])
    assert out == b"hello" + b"y" * 16 and d.done


def test_handshake_offer_parses():
    msg = wire.offer(0x0431, b"\1\2\3\4", AGENT, OUTER, OUTER)
    pkt = wire.direct(OUTER, AGENT, OUTER, msg)
    kind, items, src_agent, src_outer = wire.parse_handshake(pkt)
    assert (kind, items[0x0451], src_agent, src_outer) == (0x0431, b"\1\2\3\4", AGENT, OUTER)
    assert items[0x0400] == b"\x04\x04" and items[0x0443] == b"\x3f"


# --- xntp ---
def data_pkt(pid, cid, payload=b"x", rnd=1, rtt=100000, flags=0, confirm=0):
    return wire.HDR.pack(wire.DATA, wire.HDR.size + len(payload), pid, cid, confirm, rnd, 0, 1, 2, rtt, flags) + payload


def ack_pkt(rnd, start, end, runs):
    return (wire.ACK_A.pack(wire.ACK, wire.ACK_LEN + len(runs), 0, 0) + struct.pack("<ddd", 0.015, 0, 0)
            + wire.ACK_B.pack(rnd, 0, 0, start, end, len(runs)) + bytes(runs))


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_receiver_hold_back_timeout_and_loss_map():
    clock, acks, out = Clock(), [], bytearray()
    r = xntp.Receiver(acks.append, out.extend, clock)
    for pid in range(10):
        if pid != 4:
            clock.t += 0.001
            r.receive(data_pkt(pid, pid, bytes([pid])))
    assert bytes(out) == bytes(range(4))  # content 4 missing: the rest waits, in order
    clock.t = r.deadline
    r.timer()
    a = xntp.parse_ack(acks[-1])
    assert (a["start"], a["end"]) == (0, 7)  # the newest 3 slots are held back while they are recent
    assert xntp.ack_slots(a)[1] == [True] * 4 + [False] + [True] * 2
    clock.t += 1
    r.timer()
    a = xntp.parse_ack(acks[-1])
    assert a["end"] == 10  # quiet for longer than the interval: everything is reported
    clock.t += 0.001
    r.receive(data_pkt(10, 4, b"\4", confirm=10))
    assert bytes(out) == bytes(range(10))


def test_receiver_long_runs_split_at_255():
    clock, acks = Clock(), []
    r = xntp.Receiver(acks.append, lambda b: None, clock)
    for pid in range(600):
        r.receive(data_pkt(pid, 0, b"", flags=wire.PROBE))  # probes: slots without content
    clock.t += 1
    r.timer()
    assert xntp.parse_ack(acks[-1])["map"] == b"\xff\x00\xff\x00\x5a"  # 255 + 255 + 90 received


def test_sender_resends_reported_and_forgotten_losses():
    sent, clock = [], Clock()
    s = xntp.Sender(sent.append, clock, lambda: 1000.0)
    s.write(b"a" * (wire.MSS * 6))
    assert len(sent) == 6
    s.on_ack(ack_pkt(1, 0, 5, [2, 1, 2]))  # pids 0, 1, 3, 4 arrived, 2 missing, 5 not covered yet
    assert s.confirm == 5 and set(s.inflight) == {5, 6}  # content 2 resent as pid 6
    assert xntp.parse_data(sent[-1])[0][3] == 2
    s.on_ack(ack_pkt(2, 6, 7, [1]))  # starts above pid 5, still in flight: reported missing before
    assert 6 not in s.inflight and s.retransmits == 2 and xntp.parse_data(sent[-1])[0][3] == 5


# --- loopback: CLI against a fake device through the in-repo agent ---
@pytest.fixture
def lan_loopback(monkeypatch):
    monkeypatch.setattr(stun, "LAN", stun.LAN + (ipaddress.ip_network("127.0.0.0/8"),))


async def with_device(fn, **kw):
    _, ts = await stun.start(["127.0.0.1"], 0)
    agent = ts[0].get_extra_info("sockname")[:2]
    d = await Device.start(agent, PK, DN, **kw)
    try:
        return await fn(d, f"{agent[0]}:{agent[1]}")
    finally:
        d.close()
        ts[0].close()


def fake_flv(n_audio=0, body=0):
    tags = b""
    for i in range(n_audio):
        data = bytes([0xAF, 1]) + os.urandom(20)
        tag = bytes([8]) + len(data).to_bytes(3, "big") + (i * 20).to_bytes(3, "big") + b"\0\0\0\0" + data
        tags += tag + len(tag).to_bytes(4, "big")
    return b"FLV\x01\x05\0\0\0\x09\0\0\0\0" + tags + os.urandom(body)


@pytest.mark.parametrize("drop", [0.0, 0.1])
def test_pull_loopback(lan_loopback, drop):
    flv = fake_flv(body=200_000)

    async def run(d, agent):
        out = io.BytesIO()
        rc = await cli.pull(d.info, agent, PK, DN, out=out)
        await asyncio.sleep(0.1)
        return rc, out.getvalue(), d

    rc, got, d = asyncio.run(with_device(run, flv=flv, drop=drop))
    assert rc == 0 and got == flv
    assert d.closed.done()  # we sent the close
    req = d.requests[-1]
    assert req.startswith("GET /ipc.p2p.com/ipc.flv?action=live&channel=0&quality=standard&_crypto=off&_peername=")
    assert f"_sig={info.sig(PK, DN)}" in req and f"Host: {d.peer}.xnet" in req
    if drop:
        assert d.dropped and d.tx.retransmits >= d.dropped


@pytest.mark.parametrize("drop", [False, True])
def test_talk_loopback(lan_loopback, monkeypatch, tmp_path, capsys, drop):
    monkeypatch.setattr(cli, "TAIL", 0.2)
    flv = fake_flv(n_audio=15)
    path = tmp_path / "talk.flv"
    path.write_bytes(flv)
    count = [0]
    real = cli.client.Session._send

    def lossy(self, data, addr=None):  # our outgoing data, one in 7 dropped
        if drop and data[:2] == b"\x05\x01":
            count[0] += 1
            if count[0] % 7 == 3:
                return
        real(self, data, addr)
    monkeypatch.setattr(cli.client.Session, "_send", lossy)

    async def run(d, agent):
        rc = await cli.talk(d.info, agent, str(path), PK, DN)
        await asyncio.sleep(0.1)
        return rc, d

    rc, d = asyncio.run(with_device(run))
    assert rc == 0 and "sent=15 fails=0" in capsys.readouterr().err
    assert bytes(d.voice) == b"".join(tag for kind, _, tag in cli.tags(flv))
    assert any(r.startswith("POST /ipc.p2p.com/voice?channel=0&_crypto=off&_peername=") for r in d.requests)


def test_cli_usage():
    assert cli.main([]) == 2


# --- the CLI as the hub runs it: a subprocess, stopped with SIGTERM ---
ROOT = str(pathlib.Path(__file__).parent.parent)


async def spawn(*args, stdin=None):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "mova_local.hub.xnet", *args, PK, DN, stdin=stdin,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={"PATH": os.defpath, "PYTHONPATH": ROOT})


def test_pull_stops_on_sigterm_and_closes(lan_loopback):
    async def run(d, agent):
        p = await spawn("pull", d.info, agent)
        got = await asyncio.wait_for(p.stdout.readexactly(20000), 10)
        await asyncio.sleep(1)  # the viewer stops reading: the pipe fills up
        p.send_signal(signal.SIGTERM)
        # Not p.wait(): it also waits for stdout's EOF, which a paused stdout transport never delivers.
        for _ in range(50):
            if p.returncode is not None:
                break
            await asyncio.sleep(0.1)
        assert p.returncode is not None, "pull did not exit within 5 s of SIGTERM"
        await p.stdout.read()
        await asyncio.wait_for(p.wait(), 5)
        await asyncio.wait_for(d.closed, 2)  # the close reached the device
        return p.returncode, got, (await p.stderr.read()).decode()

    rc, got, errs = asyncio.run(with_device(run, flv=fake_flv(body=1000), endless=True))
    assert rc == 0 and got.startswith(b"FLV") and "reason=signal" in errs


def test_talk_from_stdin_stops_on_sigterm_while_idle(lan_loopback):
    flv = fake_flv(n_audio=5)

    async def run(d, agent):
        p = await spawn("talk", d.info, agent, "-", stdin=asyncio.subprocess.PIPE)
        p.stdin.write(flv)  # then stdin stays open and idle, like a paused microphone
        await p.stdin.drain()
        for _ in range(500):
            if len(d.voice) == len(flv) - 13:
                break
            await asyncio.sleep(0.01)
        p.send_signal(signal.SIGTERM)
        await asyncio.wait_for(p.wait(), 5)  # stdin still open: the signal alone ends it
        errs = await p.stderr.read()
        p.stdin.close()
        await asyncio.wait_for(d.closed, 2)
        return p.returncode, errs.decode(), bytes(d.voice)

    rc, errs, voice = asyncio.run(with_device(run))
    assert rc == 0 and "sent=5 fails=0" in errs
    assert voice == flv[13:]


def test_live_carries_talk_jobs_on_the_pulls_connection(lan_loopback):
    """`live`: video and talk in one session, as Tencent's client does it (seen 08/12: a voice request per talk on
    the next stream id, +2 each, ended by a stream close frame, while the FLV stream goes on)."""
    flv = fake_flv(n_audio=6)

    async def run(d, agent):
        p = await spawn("live", d.info, agent, stdin=asyncio.subprocess.PIPE)
        await asyncio.wait_for(p.stdout.readexactly(20000), 10)  # video flows
        seen = [0]

        async def video():
            while piece := await p.stdout.read(65536):
                seen[0] += len(piece)
        reader = asyncio.ensure_future(video())
        results = []
        for _ in range(2):
            p.stdin.write(len(flv).to_bytes(4, "big") + flv)
            await p.stdin.drain()
            while not (line := await asyncio.wait_for(p.stderr.readline(), 15)).startswith(b"talk "):
                assert line, "the client ended"
            results.append(line.decode().strip())
        before = seen[0]
        await asyncio.sleep(0.3)
        after = seen[0]
        p.send_signal(signal.SIGTERM)
        await asyncio.wait_for(p.wait(), 5)
        await asyncio.wait_for(d.closed, 2)
        await reader
        return p.returncode, results, after - before, d

    rc, results, video_after, d = asyncio.run(with_device(run, flv=fake_flv(body=1000), endless=True))
    assert rc == 0 and results == ["talk sent=6 fails=0 status=200"] * 2
    assert d.heads == [(3, "POST /ipc.p2p.com/keepalive"), (5, "GET /ipc.p2p.com/ipc.flv"),
                       (7, "POST /ipc.p2p.com/voice"), (9, "POST /ipc.p2p.com/voice")]
    assert d.closes == [7, 9] and bytes(d.voice) == flv[13:] * 2
    assert video_after > 0  # the video went on after the talks


def test_live_without_stdin_is_a_plain_pull(lan_loopback):
    async def run(d, agent):
        p = await spawn("live", d.info, agent)
        got = await asyncio.wait_for(p.stdout.readexactly(20000), 10)
        p.send_signal(signal.SIGTERM)
        await asyncio.wait_for(p.wait(), 5)
        return p.returncode, got, (await p.stderr.read()).decode()

    rc, got, errs = asyncio.run(with_device(run, flv=fake_flv(body=1000), endless=True))
    assert rc == 0 and got.startswith(b"FLV") and "reason=signal" in errs and "talk " not in errs


# --- the robot does not answer a video request made before its video service is ready ---
def test_pull_stops_soon_when_the_robot_never_answers(lan_loopback, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ANSWER_WAIT", 0.5)
    monkeypatch.setattr(Device, "_deliver", lambda self, data: None)  # handshake done, request ignored

    async def run(d, agent):
        out, t0 = io.BytesIO(), time.monotonic()
        rc = await cli.pull(d.info, agent, PK, DN, out=out)
        took = time.monotonic() - t0
        await asyncio.sleep(0.1)
        return rc, out.getvalue(), took, d

    rc, got, took, d = asyncio.run(with_device(run))
    errs = capsys.readouterr().err
    assert rc == 0 and got == b""
    assert took < 3, took  # not STALL (15 s)
    assert "reason=no answer" in errs and "status=none" in errs
    assert d.closed.done()  # the robot is told the connection is over


def test_pull_exits_not_ready_when_no_session_opens(monkeypatch):
    """The hub tells an unreachable video service (504) from an unanswered pull (502) by this exit code."""
    async def no_session(*_):
        return None
    monkeypatch.setattr(cli, "open_session", no_session)
    assert asyncio.run(cli.pull("x", "127.0.0.1", PK, DN, out=io.BytesIO())) == client.NOT_READY != 1


def test_pull_exits_1_on_bad_arguments(monkeypatch):
    """A wrong product id or device name is a config error, not a video service that is reconnecting."""
    async def bad(*_):
        raise ValueError("bad info")
    monkeypatch.setattr(cli.client, "connect", bad)
    assert asyncio.run(cli.pull("x", "127.0.0.1", PK, DN, out=io.BytesIO())) == 1


def test_pull_waits_for_data_once_the_robot_has_answered(lan_loopback, monkeypatch, capsys):
    """ANSWER_WAIT is a deadline for the answer: a robot that answers in time and sends its first video later is
    not cut off (review of #19)."""
    monkeypatch.setattr(cli, "ANSWER_WAIT", 0.3)
    flv = b"FLV\x01\x05\0\0\0\x09\0\0\0\0" + bytes(5000)

    async def run(d, agent):
        out = io.BytesIO()
        rc = await cli.pull(d.info, agent, PK, DN, out=out)
        return rc, out.getvalue()

    rc, got = asyncio.run(with_device(run, flv=flv, first_delay=1.0))
    errs = capsys.readouterr().err
    assert rc == 0 and got == flv, errs
    assert "status=200" in errs and "reason=stream end" in errs


def test_pull_stops_soon_when_the_robot_answers_and_sends_nothing(lan_loopback, monkeypatch, capsys):
    """An answer without data ends after FIRST_DATA_WAIT, not STALL (15 s), so the camera can still retry."""
    monkeypatch.setattr(cli, "ANSWER_WAIT", 0.3)
    monkeypatch.setattr(cli, "FIRST_DATA_WAIT", 0.5)

    async def run(d, agent):
        out, t0 = io.BytesIO(), time.monotonic()
        rc = await cli.pull(d.info, agent, PK, DN, out=out)
        return rc, out.getvalue(), time.monotonic() - t0

    rc, got, took = asyncio.run(with_device(run, flv=b"FLV" + bytes(100), first_delay=30))
    errs = capsys.readouterr().err
    assert rc == 0 and got == b"" and took < 3, (took, errs)
    assert "reason=stalled" in errs and "status=200" in errs


def test_pull_reports_the_answer_and_first_data(lan_loopback, capsys):
    flv = b"FLV\x01\x05\0\0\0\x09\0\0\0\0" + bytes(5000)

    async def run(d, agent):
        out = io.BytesIO()
        rc = await cli.pull(d.info, agent, PK, DN, out=out)
        return rc, out.getvalue()

    rc, got = asyncio.run(with_device(run, flv=flv))
    errs = capsys.readouterr().err
    assert rc == 0 and got == flv
    assert "status=200" in errs and "first_data=" in errs and "first_data=none" not in errs
