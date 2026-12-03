"""Stub JWKS server for relying-party tests.

Serves GET /.well-known/jwks.json from static files, with the headers the
Keylime verifier is specified to send (design "JWKS Endpoint"):
  Content-Type: application/jwk-set+json
  Cache-Control: max-age=<N>, public   (--max-age, -1 omits the header)
  Access-Control-Allow-Origin: *

Behaviour knobs:
  --jwks FILE [--jwks FILE ...]  sequence: request n serves file n, the last
                                 file is repeated (key rotation, C8 refresh)
  --mode normal|404|delay        404: always "Not Found"; delay: sleep
                                 --delay seconds before answering
  --log FILE                     one JSON line per request (cache checks)
  --tls-cert/--tls-key, or
  --tls-self-signed DIR          HTTPS; DIR gets cert.pem/key.pem (SAN
                                 localhost, 127.0.0.1) for the client CA
  --port 0 --port-file FILE      pick a free port, write it to FILE
"""

import argparse
import datetime
import ipaddress
import json
import os
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import List, Optional, Tuple

JWKS_PATH = "/.well-known/jwks.json"


def make_self_signed(directory: str) -> Tuple[str, str]:
    """Create cert.pem/key.pem (EC P-256, SAN localhost + 127.0.0.1) in directory."""
    from cryptography import x509  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives import hashes, serialization  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives.asymmetric import ec  # pylint: disable=import-outside-toplevel
    from cryptography.x509.oid import NameOID  # pylint: disable=import-outside-toplevel

    os.makedirs(directory, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = os.path.join(directory, "cert.pem")
    key_path = os.path.join(directory, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
    return cert_path, key_path


class StubJwksServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, jwks_files: List[str], mode: str = "normal", delay: float = 0.0,
                 max_age: int = 300, log_path: Optional[str] = None):
        super().__init__(address, _Handler)
        if not jwks_files:
            raise ValueError("at least one JWKS file is required")
        self.jwks_files = jwks_files
        self.mode = mode
        self.delay = delay
        self.max_age = max_age
        self.log_path = log_path
        self.request_count = 0
        self._lock = threading.Lock()

    def next_file(self) -> Tuple[int, str]:
        with self._lock:
            n = self.request_count
            self.request_count += 1
        return n, self.jwks_files[min(n, len(self.jwks_files) - 1)]

    def log_request_entry(self, entry: dict) -> None:
        if not self.log_path:
            return
        with self._lock, open(self.log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


class _Handler(BaseHTTPRequestHandler):
    server: StubJwksServer

    def log_message(self, *args):  # silence default stderr logging
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # pylint: disable=invalid-name
        path = self.path.split("?", 1)[0]
        entry = {"time": time.time(), "path": path}
        if path != JWKS_PATH:
            entry.update(status=404)
            self.server.log_request_entry(entry)
            self._send(404, b'{"error": "not found"}', "application/json")
            return
        n, jwks_file = self.server.next_file()
        entry.update(n=n, file=jwks_file)
        if self.server.mode == "404":
            entry.update(status=404)
            self.server.log_request_entry(entry)
            self._send(404, b'{"error": "not found"}', "application/json")
            return
        if self.server.mode == "delay":
            time.sleep(self.server.delay)
        with open(jwks_file, "rb") as f:
            body = f.read()
        headers = {"Access-Control-Allow-Origin": "*"}
        if self.server.max_age >= 0:
            headers["Cache-Control"] = f"max-age={self.server.max_age}, public"
        entry.update(status=200)
        self.server.log_request_entry(entry)
        self._send(200, body, "application/jwk-set+json", headers)


def start_in_thread(jwks_files: List[str], *, port: int = 0, tls: Optional[Tuple[str, str]] = None,
                    **kwargs) -> StubJwksServer:
    """Start a stub server in a daemon thread (for unit tests); returns it (server.server_port)."""
    server = StubJwksServer(("127.0.0.1", port), jwks_files, **kwargs)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="osa serve-jwks", description="Stub JWKS server")
    p.add_argument("--jwks", action="append", required=True, help="JWKS file; repeat for a sequence")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--port-file", help="write the bound port here (useful with --port 0)")
    p.add_argument("--mode", choices=["normal", "404", "delay"], default="normal")
    p.add_argument("--delay", type=float, default=5.0, help="seconds, for --mode delay")
    p.add_argument("--max-age", type=int, default=300, help="Cache-Control max-age; -1 omits the header")
    p.add_argument("--log", help="append one JSON line per request")
    p.add_argument("--tls-cert")
    p.add_argument("--tls-key")
    p.add_argument("--tls-self-signed", metavar="DIR", help="generate cert.pem/key.pem in DIR and serve HTTPS")
    args = p.parse_args(argv)

    server = StubJwksServer((args.bind, args.port), args.jwks, mode=args.mode, delay=args.delay,
                            max_age=args.max_age, log_path=args.log)
    tls = None
    if args.tls_self_signed:
        tls = make_self_signed(args.tls_self_signed)
    elif args.tls_cert or args.tls_key:
        if not (args.tls_cert and args.tls_key):
            p.error("--tls-cert and --tls-key go together")
        tls = (args.tls_cert, args.tls_key)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_port
    if args.port_file:
        with open(args.port_file, "w", encoding="ascii") as f:
            f.write(f"{port}\n")
    scheme = "https" if tls else "http"
    print(f"stub JWKS serving {scheme}://{args.bind}:{port}{JWKS_PATH} mode={args.mode}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
