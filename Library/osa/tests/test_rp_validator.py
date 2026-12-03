import base64
import json
import os
import time

import pytest

from osa import rp_validator, token_factory
from osa.relying_party import RelyingParty
from osa.cli import StaticSequence

NOW = int(time.time())


def _read(base, rel):
    with open(os.path.join(base, rel), encoding="ascii") as f:
        return f.read().strip()


def _load(base, rel):
    with open(os.path.join(base, rel), encoding="utf-8") as f:
        return json.load(f)


def test_manifest_covers_every_tc_int_001_check(minted):
    _, manifest = minted
    checks = {fx["check"] for fx in manifest["fixtures"]}
    assert checks == {f"TC-INT-001/C{i}" for i in range(1, 9)}


@pytest.mark.parametrize("index", range(12))
def test_each_fixture_yields_expected_verdict(minted, index):
    base, manifest = minted
    fx = manifest["fixtures"][index]
    paths = [os.path.join(base, fx["jwks"])]
    if fx.get("jwks_after_refresh"):
        paths.append(os.path.join(base, fx["jwks_after_refresh"]))
    rp = RelyingParty(StaticSequence(paths), clock=lambda: manifest["validate_at"])
    verdict = rp.validate(_read(base, fx["token"]), fx["nonce"])
    assert verdict.code == fx["expected"]["code"], verdict.reason
    assert verdict.accepted == fx["expected"]["accepted"]
    assert rp.refreshed_on_unknown_kid == fx["expected"]["refresh"]
    if verdict.accepted:
        assert verdict.check == "TC-INT-001/C1"
    else:
        assert verdict.check == fx["check"]


def test_fixture_count_matches_parametrize(minted):
    assert len(minted[1]["fixtures"]) == 12


@pytest.fixture(scope="module")
def key():
    return token_factory.generate_key("ES256")


@pytest.fixture(scope="module")
def jwks(key):
    return token_factory.jwks_of(key)


def _claims(nonce, **kw):
    kw.setdefault("iat", NOW)
    return token_factory.ear_claims(nonce, **kw)


def test_accepts_valid(key, jwks):
    n = token_factory.new_nonce()
    v = rp_validator.validate_token(token_factory.sign(_claims(n), key), jwks, n, NOW)
    assert v.accepted and v.check == "TC-INT-001/C1"
    assert v.to_dict()["ear_status"] == "affirming"


@pytest.mark.parametrize("alg", ["ES384", "EdDSA", "RS256", "PS256"])
def test_accepts_other_asymmetric_algs(alg):
    k = token_factory.generate_key(alg)
    n = token_factory.new_nonce()
    v = rp_validator.validate_token(token_factory.sign(_claims(n), k), token_factory.jwks_of(k), n, NOW)
    assert v.accepted, v.reason


def test_nonce_compared_as_bytes_any_alphabet(key, jwks):
    raw = os.urandom(24) + b"\xfb\xff"
    eat = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    token = token_factory.sign(_claims(eat), key)
    for rp_nonce in (eat, base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode(), raw):
        assert rp_validator.validate_token(token, jwks, rp_nonce, NOW).accepted


def test_eat_nonce_array(key, jwks):
    n1, n2 = token_factory.new_nonce(), token_factory.new_nonce()
    c = _claims(n1)
    c["eat_nonce"] = [n2, n1]
    assert rp_validator.validate_token(token_factory.sign(c, key), jwks, n1, NOW).accepted


def test_eat_nonce_not_canonical_rejected(key, jwks):
    n = token_factory.new_nonce(33)  # 33 bytes -> 44 chars, no padding needed; add padding to break canonical form
    c = _claims(n)
    c["eat_nonce"] = n + "="
    assert rp_validator.validate_token(token_factory.sign(c, key), jwks, n, NOW).code == "nonce_malformed"


def test_invalid_expected_nonce_is_caller_error(key, jwks):
    n = token_factory.new_nonce()
    with pytest.raises(ValueError):
        rp_validator.validate_token(token_factory.sign(_claims(n), key), jwks, "not base64!", NOW)


@pytest.mark.parametrize("missing", ["exp", "eat_nonce", "ear_status"])
def test_missing_claims(key, jwks, missing):
    n = token_factory.new_nonce()
    c = _claims(n)
    del c[missing]
    assert rp_validator.validate_token(token_factory.sign(c, key), jwks, n, NOW).code == "missing_claim"


def test_exp_boundary_and_leeway(key, jwks):
    n = token_factory.new_nonce()
    t = token_factory.sign(_claims(n, iat=NOW, ttl=10), key)
    assert rp_validator.validate_token(t, jwks, n, NOW + 9).accepted
    assert rp_validator.validate_token(t, jwks, n, NOW + 10).code == "expired"
    assert rp_validator.validate_token(t, jwks, n, NOW + 10, leeway=5).accepted


def test_nbf_in_future(key, jwks):
    n = token_factory.new_nonce()
    t = token_factory.sign(_claims(n, iat=NOW + 100), key)
    assert rp_validator.validate_token(t, jwks, n, NOW).code == "not_yet_valid"


def test_warning_status_not_accepted(key, jwks):
    n = token_factory.new_nonce()
    t = token_factory.sign(_claims(n, status="warning"), key)
    v = rp_validator.validate_token(t, jwks, n, NOW)
    assert v.code == "ear_status_not_affirming" and v.check is None


def test_optional_issuer_and_profile(key, jwks):
    n = token_factory.new_nonce()
    t = token_factory.sign(_claims(n), key)
    assert rp_validator.validate_token(t, jwks, n, NOW, expected_issuer=token_factory.DEFAULT_ISSUER,
                                       expected_profile=token_factory.EAR_PROFILE).accepted
    assert rp_validator.validate_token(t, jwks, n, NOW, expected_issuer="https://other").code == "issuer_mismatch"
    assert rp_validator.validate_token(t, jwks, n, NOW, expected_profile="tag:x").code == "profile_mismatch"


def test_jwk_without_alg_cannot_be_pinned(key):
    n = token_factory.new_nonce()
    pub = token_factory.public_jwk(key)
    del pub["alg"]
    v = rp_validator.validate_token(token_factory.sign(_claims(n), key), {"keys": [pub]}, n, NOW)
    assert v.code == "jwk_unusable"


def test_symmetric_jwk_rejected(key):
    n = token_factory.new_nonce()
    oct_jwk = {"kty": "oct", "k": "c2VjcmV0", "kid": key.get("kid"), "alg": "ES256"}
    v = rp_validator.validate_token(token_factory.sign(_claims(n), key), {"keys": [oct_jwk]}, n, NOW)
    assert v.code == "jwk_unusable"


def test_missing_kid(key, jwks):
    n = token_factory.new_nonce()
    t = token_factory.sign(_claims(n), key)
    h, p, s = t.split(".")
    hdr = json.loads(base64.urlsafe_b64decode(h + "=="))
    del hdr["kid"]
    t2 = f"{token_factory.b64url(json.dumps(hdr).encode())}.{p}.{s}"
    assert rp_validator.validate_token(t2, jwks, n, NOW).code == "missing_kid"


@pytest.mark.parametrize("token", ["", "a.b", "a.b.c.d", "!!!.e30.sig", "e30.e30.sig", 42])
def test_malformed(jwks, token):
    assert rp_validator.validate_token(token, jwks, token_factory.new_nonce(), NOW).code == "malformed"


@pytest.mark.parametrize("alg", ["NONE", "None"])
def test_alg_none_case_insensitive(key, jwks, alg):
    n = token_factory.new_nonce()
    t = token_factory.alg_none(_claims(n), key.get("kid"))
    h, p, s = t.split(".")
    t = f"{token_factory.b64url(json.dumps({'alg': alg, 'kid': key.get('kid')}).encode())}.{p}.{s}"
    assert rp_validator.validate_token(t, jwks, n, NOW).code == "alg_none"


def test_unknown_verdict_code_rejected():
    with pytest.raises(ValueError):
        rp_validator.Verdict("bogus", "x")
