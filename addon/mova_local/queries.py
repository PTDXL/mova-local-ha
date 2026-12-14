"""Pure builders for replies to the robot's own requests (PROTOCOL §5). No I/O.

reply_for returns the reply body without its "id" (the caller adds it), or None for "no reply".
Robot-supplied values (indexes, suffix, file name) are checked before they enter a URL or object name (R5).
"""
import re
import secrets
import time

UPLOAD_TTL = 3600  # PROTOCOL §5: expires_time = now + 3600
MAP_PREFIX = "iot/tmp/000000"
LOG_PREFIX = "device-log/pack/000000"
MAX_INDEX = 255  # inferred: map file indexes seen are 0, 1, 8, 9; a sane cap
_SUFFIX = re.compile(r"[A-Za-z0-9]+(\.[A-Za-z0-9]+)*")  # observed fw 4.3.9: "4676.bin"; dots only between parts
_BASENAME = re.compile(r"(?!\.)[A-Za-z0-9_.-]{1,128}")  # inferred: same shape as the guard's upload object
MAX_TEXT = 256  # inferred: cap on robot strings echoed back to it
# PROTOCOL §5: imitates an object-store presigned URL; the upload server ignores it
_SIGNATURE = "OSSAccessKeyId=local&Signature=local"


def _url(cfg, path, t):
    return f"http://{cfg.advertise_host}:{cfg.upload_http_port}/{path}?Expires={t}&{_SIGNATURE}"


def _entry(cfg, prefix, obj, now, **extra):
    t = int(now) + UPLOAD_TTL
    return {"url": _url(cfg, f"{prefix}/{obj}", t), "method": "PUT", "ok": True, "obj_name": obj,
            "expires_time": t, "pwd": secrets.token_urlsafe(16), **extra}


def reply_for(method, params, cfg, did, now):
    if method == "local.query_time":
        return {"method": "local.time", "params": int(now)}
    if method == "dev_auth":  # observed (X50): needed before the robot starts its video SDK
        return {"method": "dev_auth", "params": {"code": 200}}
    if not isinstance(params, dict) or did is None:
        return None
    uid = cfg.device_uid  # object names carry the presented uid; empty gives the double slash (PROTOCOL §5)
    if method == "_sync.gen_tmp_presigned_url":
        idx = params.get("indexes")
        if not isinstance(idx, list) or not idx or not all(type(i) is int and 0 <= i <= MAX_INDEX for i in idx):
            return None
        return {"result": {"urls": [_entry(cfg, MAP_PREFIX, f"ali_dreame/{uid}/{did}/{i}", now, index=i) for i in idx]}}
    if method == "_sync.gen_presigned_url":
        suffix = params.get("suffix")
        if not isinstance(suffix, str) or len(suffix) > 32 or not _SUFFIX.fullmatch(suffix):
            return None
        t = time.gmtime(now)  # inferred: the date and time in the log object name are UTC
        obj = f"ali_dreame/{time.strftime('%Y/%m/%d', t)}/{uid}/{did}_{time.strftime('%H%M%S', t)}.{suffix}"
        return {"result": {suffix: _entry(cfg, LOG_PREFIX, obj, now)}}
    if method == "oss_upload_url":
        filename, key = params.get("filename"), params.get("key", "")
        if not isinstance(filename, str) or len(filename) > MAX_TEXT:
            return None
        base = filename.rsplit("/", 1)[-1]
        if not _BASENAME.fullmatch(base):
            return None
        t = int(now) + UPLOAD_TTL
        msg = {"filename": filename, "expires_time": t, "url": _url(cfg, f"upload/camera/{base}", t),
               "obj_name": base, "key": key if isinstance(key, str) and len(key) <= MAX_TEXT else "", "ossId": 1}
        return {"result": {**msg, "urlMsg": dict(msg)}}  # the firmware reads url, obj_name, ossId from urlMsg
    return None  # PROTOCOL §5: ai_file_upload and anything else get no reply; the caller logs it
