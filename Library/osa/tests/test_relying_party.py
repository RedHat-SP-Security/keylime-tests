import json

from osa import stub_jwks, token_factory
from osa.jwks_client import JwksClient
from osa.relying_party import RelyingParty


def _setup(tmp_path, *sets, **server_kw):
    files = []
    for i, s in enumerate(sets):
        p = tmp_path / f"jwks{i}.json"
        p.write_text(json.dumps(s))
        files.append(str(p))
    server = stub_jwks.start_in_thread(files, **server_kw)
    client = JwksClient(f"http://127.0.0.1:{server.server_port}{stub_jwks.JWKS_PATH}")
    return server, client


def test_unknown_kid_refresh_then_accepted(tmp_path):
    old, new = token_factory.generate_key(), token_factory.generate_key()
    server, client = _setup(tmp_path, token_factory.jwks_of(old), token_factory.jwks_of(old, new))
    rp = RelyingParty(client)
    n = token_factory.new_nonce()
    v = rp.validate(token_factory.sign(token_factory.ear_claims(n), new), n)
    assert v.accepted and rp.refreshed_on_unknown_kid
    assert client.fetch_count == 2 and server.request_count == 2
    server.shutdown()


def test_unknown_kid_still_unknown_after_refresh(tmp_path):
    published, foreign = token_factory.generate_key(), token_factory.generate_key()
    server, client = _setup(tmp_path, token_factory.jwks_of(published))
    rp = RelyingParty(client)
    n = token_factory.new_nonce()
    v = rp.validate(token_factory.sign(token_factory.ear_claims(n), foreign), n)
    assert v.code == "unknown_kid" and v.check == "TC-INT-001/C8"
    assert "after JWKS refresh" in v.reason
    assert client.fetch_count == 2
    server.shutdown()


def test_known_kid_uses_cache(tmp_path):
    k = token_factory.generate_key()
    server, client = _setup(tmp_path, token_factory.jwks_of(k), max_age=300)
    rp = RelyingParty(client)
    for _ in range(3):
        n = token_factory.new_nonce()
        assert rp.validate(token_factory.sign(token_factory.ear_claims(n), k), n).accepted
    assert client.fetch_count == 1 and not rp.refreshed_on_unknown_kid
    server.shutdown()


def test_refresh_failure_reported_as_unknown_kid(tmp_path):
    published, foreign = token_factory.generate_key(), token_factory.generate_key()
    server, client = _setup(tmp_path, token_factory.jwks_of(published))
    rp = RelyingParty(client)
    client.get()
    server.mode = "404"
    n = token_factory.new_nonce()
    v = rp.validate(token_factory.sign(token_factory.ear_claims(n), foreign), n)
    assert v.code == "unknown_kid" and "refresh failed" in v.reason
    server.shutdown()
