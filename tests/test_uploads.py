"""Slice 5: robot query replies, upload server, download URL, /files/ and props."""
import asyncio
import json
from urllib.parse import urlsplit

import pytest
from conftest import DID, MODEL, UID, http_request
from test_cloud_api import api, app_ctx, dumps, run

from mova_local import mqtt_codec as m
from mova_local.config import Config
from mova_local.queries import reply_for

NOW = 1_800_000_000.5
CFG = Config(advertise_host="192.0.2.10", tls_cert_file="unused", tls_key_file="unused")
QUERY = f"/query/{DID}/{UID}/{MODEL}/eu/"
RESULT = f"/result/{DID}/"


# pure builders


def test_tmp_presigned_urls_keep_index_order_and_double_slash():
    body = reply_for("_sync.gen_tmp_presigned_url", {"indexes": [8, 9]}, CFG, DID, NOW)
    urls = body["result"]["urls"]
    assert [u["index"] for u in urls] == [8, 9]
    u = urls[1]
    assert u["obj_name"] == f"ali_dreame//{DID}/9" and u["method"] == "PUT" and u["ok"] is True
    assert u["url"] == (f"http://192.0.2.10:19980/iot/tmp/000000/ali_dreame//{DID}/9"
                        f"?Expires={int(NOW) + 3600}&OSSAccessKeyId=local&Signature=local")
    assert u["expires_time"] == int(NOW) + 3600 and len(u["pwd"]) >= 16 and urls[0]["pwd"] != u["pwd"]


@pytest.mark.parametrize("params", [{}, {"indexes": []}, {"indexes": [True]}, {"indexes": ["9"]},
                                    {"indexes": [-1]}, {"indexes": [256]}, [8, 9]])
def test_bad_presigned_requests_get_no_reply(params):
    assert reply_for("_sync.gen_tmp_presigned_url", params, CFG, DID, NOW) is None


def test_log_pack_url():
    body = reply_for("_sync.gen_presigned_url", {"suffix": "tbz"}, CFG, DID, 0)
    e = body["result"]["tbz"]
    assert e["obj_name"] == f"ali_dreame/1970/01/01//{DID}_000000.tbz"
    assert e["url"].startswith(f"http://192.0.2.10:19980/device-log/pack/000000/ali_dreame/1970/01/01//{DID}_000000.tbz?")
    for bad in ("../x", "a/b", "", "x" * 33, 5, ".bin", "bin.", "a..b", "4676/.bin"):
        assert reply_for("_sync.gen_presigned_url", {"suffix": bad}, CFG, DID, 0) is None


def test_log_pack_suffix_with_dots():
    # observed fw 4.3.9: {"suffix": "4676.bin", "use_https": true}; unanswered, the robot retries every 32 s
    body = reply_for("_sync.gen_presigned_url", {"suffix": "4676.bin", "use_https": True}, CFG, DID, 0)
    e = body["result"]["4676.bin"]
    assert e["obj_name"].endswith(f"{DID}_000000.4676.bin") and e["url"].startswith("http://")


def test_oss_upload_url_shape():
    body = reply_for("oss_upload_url", {"filename": "/data/record/ai_image/aiimg_7.jpg", "key": "k"}, CFG, DID, NOW)
    r = body["result"]
    assert r["obj_name"] == "aiimg_7.jpg" and r["ossId"] == 1 and r["key"] == "k"
    assert r["url"].startswith("http://192.0.2.10:19980/upload/camera/aiimg_7.jpg?Expires=")
    assert r["urlMsg"] == {k: r[k] for k in ("filename", "expires_time", "url", "obj_name", "key", "ossId")}
    assert reply_for("oss_upload_url", {"filename": "x.jpg"}, CFG, DID, NOW)["result"]["key"] == ""
    for bad in ("/data/..", "/data/.hidden", "a/", "a b.jpg", None, "x" * 300):
        assert reply_for("oss_upload_url", {"filename": bad}, CFG, DID, NOW) is None


def test_configured_uid_in_object_names():
    import dataclasses
    cfg = dataclasses.replace(CFG, device_uid="u1")
    u = reply_for("_sync.gen_tmp_presigned_url", {"indexes": [9]}, cfg, DID, NOW)["result"]["urls"][0]
    assert u["obj_name"] == f"ali_dreame/u1/{DID}/9"


def test_other_queries_get_no_reply():
    for method in ("ai_file_upload", "something", "_sync.update_vacuum_mapinfo"):
        assert reply_for(method, {}, CFG, DID, NOW) is None
    assert reply_for("_sync.gen_tmp_presigned_url", {"indexes": [9]}, CFG, None, NOW) is None


def test_dev_auth():
    assert reply_for("dev_auth", {}, CFG, DID, NOW) == {"method": "dev_auth", "params": {"code": 200}}


# end to end: robot asks, PUTs, integration downloads


def local_url(url, port):
    """The URL the robot got, pointed at the test listener."""
    return urlsplit(url)._replace(netloc=f"127.0.0.1:{port}").geturl()


def uport(app):
    return app.uploads.sockets[0].getsockname()[1]


async def put(port, path, body, method="PUT", headers=None):
    return await http_request(port, method, path, body, headers, tls=False)


def test_map_upload_then_integration_download(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            await c.publish(QUERY, dumps({"id": 5, "data": {"method": "_sync.gen_tmp_presigned_url",
                                                            "params": {"indexes": [9]}}}))
            pkt = await c.recv()
            assert pkt.topic == RESULT
            msg = json.loads(pkt.payload)
            assert msg["id"] == 5
            url = urlsplit(msg["result"]["urls"][0]["url"])
            blob = json.dumps({"curr_id": 1, "mapstr": []}).encode()
            status, _, body = await put(uport(app), f"{url.path}?{url.query}", blob)
            assert (status, body) == (200, b"ok")
            assert (tmp_path / "uploads" / "ali_dreame" / DID / "9").read_bytes() == blob
            assert not list((tmp_path / "uploads").rglob("*.part"))
            for path, name in (("getDownloadUrl", f"ali_dreame//{DID}/9"),
                               ("getOss1dDownloadUrl", f"/ali_dreame//{DID}/9")):
                _, res = await api(aport, f"/dreame-user-iot/iotfile/{path}",
                                   {"did": DID, "model": MODEL, "filename": name, "region": "eu"})
                link = urlsplit(res["data"])
                assert link.scheme == "https" and link.netloc == "eu.iot.example.test:13267"
                assert link.path == f"/files/ali_dreame//{DID}/9" and "Expires=" in link.query
                # the integration reuses the URL with &current=<ts> appended
                status, _, got = await http_request(aport, "GET", f"{link.path}?{link.query}&current=1")
                assert (status, got) == (200, blob)
            status, _, got = await http_request(aport, "GET", f"/files/iot/tmp/000000/ali_dreame//{DID}/9&current=1")
            assert (status, got) == (200, blob)
    run(go())


def test_unknown_object_gives_empty_data_and_404(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            (tmp_path / "uploads" / "ali_dreame" / DID).mkdir(parents=True)
            (tmp_path / "uploads" / "ali_dreame" / DID / "8").write_bytes(b"[]")  # newest upload, wrong name
            (tmp_path / "uploads" / "ali_dreame" / DID / "9.part").write_bytes(b"half")
            (tmp_path / "secret.txt").write_text("x")
            for name in (f"ali_dreame//{DID}/9", f"ali_dreame//{DID}/9.part", "../secret.txt",
                         f"ali_dreame//{DID}/../../../secret.txt", None, ""):
                _, res = await api(aport, "/dreame-user-iot/iotfile/getDownloadUrl", {"filename": name})
                assert res["code"] == 0 and res["data"] == ""  # R9: no fallback to another file
            for path in (f"/files/ali_dreame//{DID}/9", f"/files/ali_dreame//{DID}/9.part", "/files/../secret.txt",
                         "/files/ali_dreame%2F..%2F..%2Fsecret.txt", "/files/"):
                assert (await http_request(aport, "GET", path))[0] == 404
            assert (await http_request(aport, "GET", f"/files/ali_dreame//{DID}/8"))[0] == 200  # positive control
    run(go())


def test_upload_server_rules(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            port = uport(app)
            for method in ("GET", "HEAD", "OPTIONS", "DELETE"):
                status, headers, body = await put(port, "/upload/camera/x.jpg", b"", method=method)
                assert status == 200 and headers["allow"] == "PUT, POST, GET, HEAD, OPTIONS"
                assert body == (b"" if method == "HEAD" else b"ok")
            for path in ("/upload/../x", "/upload/camera/../../x", "/iot/tmp/000000/a%2F..%2Fb", "/upload//abs",
                         "/upload/camera/x.part"):
                assert (await put(port, path, b"data"))[0] == 400, path
            assert (await put(port, "/elsewhere/x", b"data"))[0] == 404
            assert not (tmp_path / "x").exists() and not (tmp_path / "uploads" / "x").exists()
            # POST, a camera file and a log pack
            assert (await put(port, "/upload/camera/aiimg_1.jpg", b"\xff\xd8\xff", method="POST"))[0] == 200
            assert (tmp_path / "uploads" / "camera" / "aiimg_1.jpg").read_bytes() == b"\xff\xd8\xff"
            assert (await put(port, f"/device-log/pack/000000/ali_dreame/2026/01/01//{DID}_1.tbz", b"z"))[0] == 200
            assert (tmp_path / "uploads" / "ali_dreame" / "2026" / "01" / "01" / f"{DID}_1.tbz").read_bytes() == b"z"
    run(go())


def test_upload_chunked_and_expect_continue(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            r, w = await asyncio.open_connection("127.0.0.1", uport(app))
            w.write(b"PUT /upload/camera/c.h264 HTTP/1.1\r\nTransfer-Encoding: chunked\r\nExpect: 100-continue\r\n\r\n")
            assert await r.readuntil(b"\r\n\r\n") == b"HTTP/1.1 100 Continue\r\n\r\n"
            part = tmp_path / "uploads" / "camera" / "c.h264.part"
            w.write(b"5\r\nhello\r\n")
            await w.drain()
            for _ in range(50):  # a slow upload is visible as a growing .part
                if part.exists() and part.stat().st_size:
                    break
                await asyncio.sleep(0.01)
            assert not (tmp_path / "uploads" / "camera" / "c.h264").exists()
            w.write(b"6\r\n world\r\n0\r\n\r\n")
            head = await r.readuntil(b"\r\n\r\n")
            assert head.startswith(b"HTTP/1.1 200")
            assert (tmp_path / "uploads" / "camera" / "c.h264").read_bytes() == b"hello world" and not part.exists()
            w.close()
    run(go())


def test_upload_cut_short_leaves_no_file(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            r, w = await asyncio.open_connection("127.0.0.1", uport(app))
            w.write(b"PUT /upload/camera/d.jpg HTTP/1.1\r\nContent-Length: 100\r\n\r\nonly-some")
            await w.drain()
            w.close()
            await asyncio.sleep(0.2)
            assert not list((tmp_path / "uploads").rglob("d.jpg*"))
    run(go())


def test_oss_upload_url_answered_on_any_topic(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path) as (app, c, aport, _):
            req = {"id": 9, "data": {"method": "oss_upload_url", "params": {"filename": "aiimg_3.jpg", "key": ""}}}
            await c.publish(f"/status/{DID}/{UID}/{MODEL}/eu/", dumps(req))
            while True:
                pkt = await c.recv()
                if isinstance(pkt, m.Publish) and pkt.topic == RESULT:
                    break
            r = json.loads(pkt.payload)
            assert r["id"] == 9 and r["result"]["urlMsg"]["obj_name"] == "aiimg_3.jpg"
            await c.publish(QUERY, dumps({"id": 10, "data": {"method": "ai_file_upload", "params": {}}}))
            await c.nothing()  # vendor telemetry: no reply on purpose
    run(go())


def test_props_returns_cached_values(tls_files, tmp_path):
    async def go():
        async with app_ctx(tls_files, tmp_path, robot=False) as (app, c, aport, _):
            app.robot.cache[(6, 3)] = (["obj-a", "k"], 1234)
            app.robot.cache[(6, 2)] = ("x", 1)
            _, res = await api(aport, "/dreame-user-iot/iotstatus/props", {"did": DID, "keys": "6.3"})
            assert res["data"] == [{"siid": 6, "piid": 3, "did": DID, "value": ["obj-a", "k"], "code": 0, "updateDate": 1234}]
            _, res = await api(aport, "/dreame-user-iot/iotstatus/props", {"keys": ["6.2", "6.1", "3.1", "bad", 5]})
            assert [(i["siid"], i["piid"], i["code"], i["value"]) for i in res["data"]] == \
                [(6, 2, -1, None), (6, 1, -1, None), (3, 1, -1, None)]
    run(go())


# who may upload (device_ip)


class _Put:
    def __init__(self, peer, method="PUT"):
        self.method, self.path, self.peer = method, "/upload/camera/x.jpg", peer

    async def chunks(self, limit):
        yield b"data"


def test_uploads_only_from_device_ip(tmp_path):
    from mova_local.store import Store
    from mova_local.uploads import Uploads
    target = tmp_path / "uploads/camera/x.jpg"

    async def go():
        u = Uploads(Store(tmp_path), "192.0.2.7")
        for peer in ("192.0.2.8", "::ffff:192.0.2.8", None):
            assert (await u.handle(_Put(peer)))[0] == 403
            assert (await u.handle(_Put(peer, "POST")))[0] == 403
        assert not target.exists()
        assert (await u.handle(_Put("192.0.2.8", "GET")))[0] == 200  # probes stay open (PROTOCOL §6)
        assert (await u.handle(_Put("::ffff:192.0.2.7")))[0] == 200  # dual-stack listener
        assert target.read_bytes() == b"data"
        target.unlink()
        assert (await u.handle(_Put("192.0.2.7")))[0] == 200 and target.exists()
        bad = Uploads(Store(tmp_path), "not-an-ip")  # fails closed, as the broker does
        assert (await bad.handle(_Put("192.0.2.7")))[0] == 403 and (await bad.handle(_Put(None)))[0] == 403
    run(go())


def test_uploads_from_anyone_without_device_ip_warn_once(tmp_path, caplog):
    from mova_local import httpd
    from mova_local.store import Store
    from mova_local.uploads import Uploads, serve

    async def go():
        u = Uploads(Store(tmp_path))
        for peer in ("192.0.2.8", "192.0.2.9"):
            assert (await u.handle(_Put(peer)))[0] == 200
        for device_ip, want in (("127.0.0.1", 200), ("192.0.2.7", 403)):  # the real listener's peer address
            server = await serve("127.0.0.1", 0, Uploads(Store(tmp_path), device_ip))
            try:
                port = server.sockets[0].getsockname()[1]
                assert (await put(port, "/upload/camera/y.jpg", b"y"))[0] == want
            finally:
                await httpd.stop(server)
    with caplog.at_level("WARNING", logger="mova_local.uploads"):
        run(go())
    assert sum("device_ip not set" in r.getMessage() for r in caplog.records) == 1


def test_router_sends_each_robot_to_its_own_handler():
    import asyncio
    from types import SimpleNamespace
    from mova_local.uploads import Router

    class H:
        def __init__(self, name, ip):
            self.name, self.device_ip = name, ip

        async def handle(self, req):
            return self.name

    r = Router(H("down", "192.0.2.10"))
    r.add(H("up", "192.0.2.11"))
    ask = lambda peer: asyncio.run(r.handle(SimpleNamespace(peer=peer)))  # noqa: E731
    assert (ask("192.0.2.11"), ask("::ffff:192.0.2.11"), ask("192.0.2.10"), ask("192.0.2.99"), ask(None)) == \
        ("up", "up", "down", "down", "down")
