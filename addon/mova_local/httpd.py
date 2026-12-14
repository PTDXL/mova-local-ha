"""Stdlib HTTP/1.1 server core shared by the web port, the cloud API and the upload server.

A handler is `async handler(req) -> (status, body, headers)`. body: bytes (octet-stream unless the
headers set Content-Type), str (text/plain), a Stream, or anything JSON-able. Every other response
carries a Content-Length (HA-INTEGRATION §2.1); a Stream is sent until it ends, then the connection
closes. Connections are kept alive until the client closes them, asks for close, goes idle, or leaves
a request body unread.
"""
import asyncio
import contextlib
import json
import logging
from urllib.parse import parse_qsl

log = logging.getLogger(__name__)

MAX_HEAD = 16 * 1024  # inferred: a request head cap; the integration and robot send a few hundred bytes
READ_TIMEOUT = 10.0  # inferred: seconds a client may take to send its request head
IDLE_TIMEOUT = 60.0  # inferred: a kept-alive connection idle this long is closed
BODY_TIMEOUT = 120.0  # inferred: seconds without a body byte before an upload is abandoned (slow robot PUTs)
JSON_BODY_MAX = 1024 * 1024  # inferred: API bodies are small JSON or form text
CHUNK = 64 * 1024
REASONS = {100: "Continue", 200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
           405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large", 415: "Unsupported Media Type", 500: "Internal Server Error",
           502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"}


class BadRequest(Exception):
    pass


class Stream:
    """A streamed response body. close() runs exactly once when the response ends, even if no piece was read
    (an async generator's finally would not run then). live: a live source, which can go quiet; the response then
    ends as soon as its client leaves (_stream)."""

    def __init__(self, read, close, first=b"", live=False):
        self._read, self._close, self._first, self.live = read, close, first, live

    def __aiter__(self):
        return self

    async def __anext__(self):
        piece, self._first = self._first or await self._read(), b""
        if not piece:
            raise StopAsyncIteration
        return piece

    async def aclose(self):
        close, self._close = self._close, None
        if close is not None:
            await close()


class Request:
    def __init__(self, method, target, version, headers, reader, writer):
        self.method, self.target, self.version, self.headers = method, target, version, headers
        self.path, _, self.query = target.partition("?")
        peer = writer.get_extra_info("peername")
        self.peer = peer[0] if peer else None
        self._reader, self._writer = reader, writer
        self._chunked = "chunked" in headers.get("transfer-encoding", "").lower()
        try:
            self._left = 0 if self._chunked else int(headers.get("content-length", "0"))
        except ValueError:
            raise BadRequest("bad Content-Length") from None
        if self._left < 0:
            raise BadRequest("bad Content-Length")
        self._continue = headers.get("expect", "").lower() == "100-continue"
        self.body_done = not self._chunked and self._left == 0
        self._gone = None

    def gone(self):
        """A future done once the client ends its side of the connection, for a request without a body whose answer
        can take long (a live video start). Such a client sends nothing more, so any end of the read side (EOF,
        reset, or stray bytes) means it is done. httpd drops it once the answer is sent; a live stream reuses it."""
        if self._gone is None:
            if not self.body_done:
                raise RuntimeError("gone() is for requests without a body")
            self._gone = asyncio.ensure_future(self._reader.read(1))
        return self._gone

    async def chunks(self, limit):
        """Yield the body in pieces of at most CHUNK bytes. Raises BadRequest past limit bytes."""
        if self._continue:
            self._continue = False
            self._writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        total = 0
        read = self._read_chunked() if self._chunked else self._read_length()
        async for piece in read:
            total += len(piece)
            if total > limit:
                raise BadRequest("body too large")
            yield piece
        self.body_done = True

    async def _read_length(self):
        while self._left:
            piece = await asyncio.wait_for(self._reader.read(min(CHUNK, self._left)), BODY_TIMEOUT)
            if not piece:
                raise BadRequest("body ended early")
            self._left -= len(piece)
            yield piece

    async def _read_chunked(self):
        while True:
            line = await asyncio.wait_for(self._reader.readuntil(b"\r\n"), BODY_TIMEOUT)
            try:
                size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError:
                raise BadRequest("bad chunk size") from None
            if size < 0:
                raise BadRequest("bad chunk size")
            if size == 0:
                while (await asyncio.wait_for(self._reader.readuntil(b"\r\n"), BODY_TIMEOUT)) != b"\r\n":
                    pass  # trailers ignored
                return
            while size:
                piece = await asyncio.wait_for(self._reader.readexactly(min(CHUNK, size)), BODY_TIMEOUT)
                size -= len(piece)
                yield piece
            if await asyncio.wait_for(self._reader.readexactly(2), BODY_TIMEOUT) != b"\r\n":
                raise BadRequest("bad chunk end")

    async def body(self, limit=JSON_BODY_MAX):
        return b"".join([p async for p in self.chunks(limit)])

    async def json(self):
        """Body as a JSON object; anything else reads as {} (the integration's input is data, R5)."""
        try:
            obj = json.loads(await self.body())
        except (ValueError, UnicodeDecodeError, RecursionError):
            return {}
        return obj if isinstance(obj, dict) else {}

    async def form(self):
        try:
            return dict(parse_qsl((await self.body()).decode("utf-8")))
        except UnicodeDecodeError:
            return {}


def _head(status, headers, keep_alive, length=None):
    head = [f"HTTP/1.1 {status} {REASONS.get(status, 'Status')}"]
    head += [f"Content-Length: {length}"] if length is not None else []
    head += [f"Connection: {'keep-alive' if keep_alive else 'close'}"]
    headers = {"Cache-Control": "no-store", **headers}
    head += [f"{k}: {v}" for k, v in headers.items()]
    return ("\r\n".join(head) + "\r\n\r\n").encode()


def response(status, body, headers=None, keep_alive=True):
    headers = dict(headers or {})
    if isinstance(body, bytes):
        raw = body
        headers.setdefault("Content-Type", "application/octet-stream")
    elif isinstance(body, str):
        raw = body.encode()
        headers.setdefault("Content-Type", "text/plain; charset=utf-8")
    else:
        raw = json.dumps(body, separators=(",", ":"), default=str).encode()
        headers.setdefault("Content-Type", "application/json")
    return _head(status, headers, keep_alive, len(raw)) + raw


async def _stream(writer, status, body, headers, head_only, reader, gone=None):
    async with contextlib.aclosing(body):
        writer.write(_head(status, headers, False))  # inferred: no length known, so the close ends the body
        await writer.drain()
        if head_only:
            return
        if not body.live:
            async for piece in body:
                writer.write(piece)
                await writer.drain()
            return
        # A live stream ends as soon as its client leaves. Waiting for the next write to fail is not enough: when the
        # source has gone quiet (live video after "monitor end"), no write comes, and the body's close (which stops
        # the robot connection) would wait for the source's own timeout. A live viewer sends nothing after its GET,
        # so any end of the read side (EOF, reset, or stray bytes) means it is done. Not for other streams: a client
        # that half-closes after its request still expects the whole body.
        if gone is None:  # else the handler already watches it (Request.gone)
            gone = asyncio.ensure_future(reader.read(1))
        pieces = aiter(body)
        try:
            while True:
                nxt = asyncio.ensure_future(anext(pieces))
                await asyncio.wait({nxt, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not nxt.done():
                    nxt.cancel()
                    await asyncio.gather(nxt, return_exceptions=True)
                    return
                try:
                    piece = nxt.result()
                except StopAsyncIteration:
                    return
                writer.write(piece)
                await writer.drain()
        finally:
            gone.cancel()
            await asyncio.gather(gone, return_exceptions=True)


def _parse_head(head):
    lines = head.decode("latin-1").split("\r\n")
    method, target, version = lines[0].split(" ")
    if not version.startswith("HTTP/1.") or not target.startswith("/"):
        raise ValueError("bad request line")
    headers = {}
    for line in lines[1:]:
        if line:
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
    # inferred: no percent-decoding; object names are plain text and a literal % fails the name check (R5).
    return method, target, version, headers


async def _handle(reader, writer, handler):
    timeout = READ_TIMEOUT
    try:
        while True:
            keep, head, req = True, b"", None
            try:
                try:
                    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
                except asyncio.IncompleteReadError:
                    return  # client closed between requests
                if len(head) > MAX_HEAD:
                    raise ValueError("request head too large")
                req = Request(*_parse_head(head), reader, writer)
                keep = req.version == "HTTP/1.1" and req.headers.get("connection", "").lower() != "close"
                try:
                    status, body, headers = await handler(req)
                except BadRequest as e:
                    status, body, headers = (413 if "too large" in str(e) else 400), {"error": str(e)}, {}
                    keep = False
                except Exception:
                    log.exception("request handler failed")
                    status, body, headers = 500, {"error": "internal error"}, {}
                keep = keep and req.body_done  # an unread body would be parsed as the next request
            except (asyncio.LimitOverrunError, ValueError, BadRequest):
                status, body, headers, keep = 400, {"error": "bad request"}, {}, False
            gone = req._gone if req is not None else None  # Request.gone, if the handler watched its client
            try:
                if isinstance(body, Stream):
                    await _stream(writer, status, body, headers, head.startswith(b"HEAD "), reader, gone)
                    return
                if gone is not None and gone.done():
                    return  # the client left while its answer was made: nothing to send it
            finally:
                if gone is not None:  # still waiting means no byte was read: the next request stays intact
                    gone.cancel()
                    await asyncio.gather(gone, return_exceptions=True)
            out = response(status, body, headers, keep)
            if head.startswith(b"HEAD "):
                out = out[:out.index(b"\r\n\r\n") + 4]  # a HEAD answer has headers only
            writer.write(out)
            await writer.drain()
            if not keep:
                return
            timeout = IDLE_TIMEOUT
    except (ConnectionError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


async def serve(host, port, handler, ssl=None):
    """Start a listener. Stop it with stop(server): kept-alive connections would hold wait_closed() open."""
    conns = set()

    async def client(reader, writer):
        conns.add(writer)
        try:
            await _handle(reader, writer, handler)
        finally:
            conns.discard(writer)

    server = await asyncio.start_server(client, host, port, ssl=ssl, limit=MAX_HEAD)
    server.mova_conns = conns
    return server


async def stop(server):
    server.close()
    for w in list(server.mova_conns):
        w.close()
    await server.wait_closed()
