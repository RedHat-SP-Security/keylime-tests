import json
import ssl

import pytest

from osa import stub_jwks, token_factory
from osa.jwks_client import JwksClient, JwksError, parse_cache_ttl


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture()
def jwks_files(tmp_path):
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text(json.dumps(token_factory.jwks_of(token_factory.generate_key())))
    b.write_text(json.dumps(token_factory.jwks_of(token_factory.generate_key())))
    return str(a), str(b)


def _url(server, scheme="http"):
    return f"{scheme}://127.0.0.1:{server.server_port}{stub_jwks.JWKS_PATH}"


@pytest.mark.parametrize("header,default,expected", [
    (None, 0, 0),
    (None, 60, 60),
    ("max-age=300, public", 0, 300),
    ("public, max-age=5", 0, 5),
    ('max-age="7"', 0, 7),
    ("no-store", 60, 0),
    ("max-age=300, no-cache", 60, 0),
    ("public", 42, 42),
])
def test_parse_cache_ttl(header, default, expected):
    assert parse_cache_ttl(header, default) == expected


def test_cached_for_max_age_then_refetched(jwks_files):
    server = stub_jwks.start_in_thread([jwks_files[0]], max_age=300)
    clock = Clock()
    client = JwksClient(_url(server), clock=clock)
    first = client.get()
    clock.t += 299
    assert client.get() is first and client.fetch_count == 1
    clock.t += 1
    client.get()
    assert client.fetch_count == 2 and server.request_count == 2
    assert client.last_headers["content-type"] == "application/jwk-set+json"
    assert client.last_headers["access-control-allow-origin"] == "*"
    server.shutdown()


def test_no_cache_header_uses_default_ttl(jwks_files):
    server = stub_jwks.start_in_thread([jwks_files[0]], max_age=-1)
    client = JwksClient(_url(server), clock=Clock())
    client.get()
    client.get()
    assert client.fetch_count == 2
    client2 = JwksClient(_url(server), clock=Clock(), default_ttl=60)
    client2.get()
    client2.get()
    assert client2.fetch_count == 1
    server.shutdown()


def test_forced_refresh_hooks_and_rate_limit(jwks_files):
    server = stub_jwks.start_in_thread(list(jwks_files), max_age=300)
    clock = Clock()
    client = JwksClient(_url(server), clock=clock, min_refresh_interval=10)
    seen = []
    client.add_refresh_hook(lambda old, new: seen.append((old, new)))
    a = client.get()
    assert client.refresh() is a  # within min_refresh_interval: no fetch
    clock.t += 10
    b = client.refresh()
    assert b != a and client.fetch_count == 2
    assert seen == [(None, a), (a, b)]
    server.shutdown()


def test_http_404_raises(jwks_files):
    server = stub_jwks.start_in_thread([jwks_files[0]], mode="404")
    with pytest.raises(JwksError, match="HTTP 404"):
        JwksClient(_url(server)).get()
    server.shutdown()


def test_delay_beyond_timeout_raises(jwks_files):
    server = stub_jwks.start_in_thread([jwks_files[0]], mode="delay", delay=2)
    with pytest.raises(JwksError):
        JwksClient(_url(server), timeout=0.5).get()
    server.shutdown()


def test_wrong_path_and_bad_json(tmp_path, jwks_files):
    bad = tmp_path / "bad.json"
    bad.write_text('{"nokeys": []}')
    server = stub_jwks.start_in_thread([str(bad)])
    with pytest.raises(JwksError, match="keys"):
        JwksClient(_url(server)).get()
    with pytest.raises(JwksError, match="404"):
        JwksClient(f"http://127.0.0.1:{server.server_port}/jwks").get()
    server.shutdown()


def test_https_with_ca_and_without(tmp_path, jwks_files):
    cert, key = stub_jwks.make_self_signed(str(tmp_path / "tls"))
    server = stub_jwks.start_in_thread([jwks_files[0]], tls=(cert, key))
    url = f"https://localhost:{server.server_port}{stub_jwks.JWKS_PATH}"
    assert JwksClient(url, cafile=cert).get()["keys"]
    with pytest.raises(JwksError):
        JwksClient(url).get()  # system CAs do not trust the stub certificate
    assert JwksClient(url, insecure=True).get()["keys"]
    server.shutdown()


def test_request_log(tmp_path, jwks_files):
    log = tmp_path / "req.log"
    server = stub_jwks.start_in_thread(list(jwks_files), log_path=str(log))
    client = JwksClient(_url(server))
    client.get()
    client.get(force=True)  # the default max-age=300 would serve the second get from the cache
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert [e["n"] for e in entries] == [0, 1]
    assert [e["file"] for e in entries] == list(jwks_files)
    server.shutdown()


def test_ssl_module_available():
    assert ssl.OPENSSL_VERSION
