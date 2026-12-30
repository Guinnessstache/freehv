"""HTTPS serving.

FreeHV listens on https://<host>:5443. Port 5050, used by v0.1, only redirects
there. On first run a self-signed certificate is made; browsers warn about it
once. Settings (environment):

  FREEHV_TLS_CERT / FREEHV_TLS_KEY   use your own certificate
  FREEHV_TLS=off                     plain HTTP on 5050, e.g. behind a proxy

All TLS runs on one asyncio thread that relays to plain local sockets. The VM
console reads and writes a connection from different threads, which Python's
SSLSocket doesn't support: it can corrupt data, even on unrelated connections
that reuse a closed descriptor.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from werkzeug.serving import WSGIRequestHandler, make_server

HTTPS_PORT, HTTP_PORT = 5443, 5050

_CERT_CONF = """\
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = {name}
[ext]
subjectAltName = DNS:{name}
basicConstraints = critical,CA:FALSE
extendedKeyUsage = serverAuth
"""


def tls_files(config_dir: Path) -> tuple[str, str] | None:
    """(cert, key) paths, creating a self-signed pair if needed. None means
    TLS was explicitly turned off; there's no silent fallback to HTTP."""
    cert, key = os.environ.get("FREEHV_TLS_CERT"), os.environ.get("FREEHV_TLS_KEY")
    if cert and key:
        return cert, key
    if os.environ.get("FREEHV_TLS", "on").lower() in ("off", "0", "false", "no"):
        return None
    d = Path(config_dir) / "tls"
    c, k = d / "cert.pem", d / "key.pem"
    if not (c.exists() and k.exists()):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", suffix=".cnf") as conf:
            conf.write(_CERT_CONF.format(name=socket.gethostname()[:63]))
            conf.flush()
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                 "ec_paramgen_curve:prime256v1", "-nodes", "-days", "3650",
                 "-config", conf.name, "-keyout", str(k), "-out", str(c)],
                check=True, capture_output=True, text=True)
        os.chmod(k, 0o600)
    return str(c), str(k)


class _Loop:
    """The asyncio thread all TLS runs on."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def run(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout)
        except BaseException:
            fut.cancel()
            raise


_loop = _Loop()


async def _relay(r1, w1, r2, w2) -> None:
    """Copy both ways until either side closes; then flush and close both."""
    async def pump(r, w):
        while data := await r.read(65536):
            w.write(data)
            await w.drain()

    tasks = [asyncio.ensure_future(pump(r1, w2)),
             asyncio.ensure_future(pump(r2, w1))]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for w in (w1, w2):
            w.close()


def tls_forward(host: str, port: int, ctx: ssl.SSLContext) -> int:
    """Open a TLS connection to host:port. Returns a local port that reaches
    it, for one connection made within 10 seconds."""
    async def go():
        far = await asyncio.open_connection(host, port, ssl=ctx,
                                            server_hostname=host)
        used = False

        async def accept(r, w):
            nonlocal used
            if used:
                w.close()
                return
            used = True
            server.close()
            await _relay(r, w, *far)

        def expire():
            if not used:
                server.close()
                far[1].close()

        server = await asyncio.start_server(accept, "127.0.0.1", 0)
        asyncio.get_running_loop().call_later(10, expire)
        return server.sockets[0].getsockname()[1]
    return _loop.run(go(), 10)


class _Handler(WSGIRequestHandler):
    def setup(self):
        if self.server.ssl_context:
            # _accept sends the browser's address ahead of the request.
            self.request.settimeout(10)
            line = b""
            while not line.endswith(b"\n") and len(line) < 64:
                c = self.request.recv(1)
                if not c:
                    raise ConnectionError
                line += c
            self.request.settimeout(None)
            self.client_address = (line.decode().strip(), 0)
        super().setup()

    def log_request(self, code="-", size="-"):
        if str(code)[:1] in "45":       # polling would bury real errors
            super().log_request(code, size)


class _Redirect(BaseHTTPRequestHandler):
    timeout = 10

    def _go(self):
        host = re.sub(r":\d+$", "", self.headers.get("Host", ""))
        if not re.fullmatch(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:.]+\]", host):
            self.send_error(400)
            return
        self.send_response(302)
        self.send_header("Location", f"https://{host}:{HTTPS_PORT}/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_HEAD = do_POST = do_DELETE = _go

    def log_message(self, *args):
        pass


def run(app, tls: tuple[str, str] | None) -> None:
    if not tls:
        print(f"[freehv] listening on http://0.0.0.0:{HTTP_PORT}",
              file=sys.stderr)
        make_server("0.0.0.0", HTTP_PORT, app, threaded=True,
                    request_handler=_Handler).serve_forever()
        return

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(*tls)

    # The app itself listens on a Unix socket only root can open.
    path = os.path.join(tempfile.mkdtemp(prefix="freehv-"), "app.sock")
    srv = make_server(f"unix://{path}", 0, app, threaded=True,
                      request_handler=_Handler)
    srv.ssl_context = ctx               # makes werkzeug report https

    async def accept(r, w):
        try:
            near_r, near_w = await asyncio.open_unix_connection(path)
        except OSError:
            w.close()
            return
        near_w.write(w.get_extra_info("peername")[0].encode() + b"\n")
        await _relay(r, w, near_r, near_w)

    _loop.run(asyncio.start_server(accept, "0.0.0.0", HTTPS_PORT, ssl=ctx,
                                   ssl_handshake_timeout=10, backlog=128), 10)
    try:
        redirect = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), _Redirect)
        threading.Thread(target=redirect.serve_forever, daemon=True).start()
    except OSError as e:
        print(f"[freehv] no redirect on port {HTTP_PORT}: {e}",
              file=sys.stderr)
    print(f"[freehv] listening on https://0.0.0.0:{HTTPS_PORT}",
          file=sys.stderr)
    srv.serve_forever()
