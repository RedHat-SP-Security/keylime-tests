import base64
import json

from osa import token_factory

# Claim names emitted by keylime/claims/ear.py (keylime/keylime#1986)
TOP_LEVEL = {"eat_profile", "iss", "iat", "nbf", "exp", "jti", "eat_nonce", "ear_verifier_id", "ear_status", "submods"}
SUBMOD = {"ear_status", "ear_appraisal_policy_ids", "ear_attester_claims", "keylime_evidence_type",
          "keylime_policy_source", "keylime_failures", "keylime_trust_anchor_fingerprints",
          "keylime_evidence_nonce"}


def _decode(segment):
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def test_claim_set_matches_keylime_ear_assembly():
    n = token_factory.new_nonce()
    c = token_factory.ear_claims(n, iat=1000)
    assert set(c) == TOP_LEVEL
    assert set(c["submods"]) == {"default"}
    assert set(c["submods"]["default"]) == SUBMOD
    assert "ear_trustworthiness_vector" not in c["submods"]["default"]  # omitted, not null, in Phase 1
    assert c["eat_profile"] == "tag:ietf.org,2026:rats/ear#04"
    assert (c["iat"], c["nbf"], c["exp"]) == (1000, 1000, 1300)
    assert c["eat_nonce"] == n and "=" not in c["eat_nonce"]


def test_contraindicated_has_failures():
    c = token_factory.ear_claims(token_factory.new_nonce(), status="contraindicated")
    f = c["submods"]["default"]["keylime_failures"]
    assert f and set(f[0]) == {"type", "message", "context"}


def test_header_and_kid_thumbprint():
    k = token_factory.generate_key("ES256")
    t = token_factory.sign(token_factory.ear_claims(token_factory.new_nonce()), k)
    header = _decode(t.split(".")[0])
    assert header == {"alg": "ES256", "typ": "JWT", "kid": k.thumbprint()}
    pub = token_factory.jwks_of(k)["keys"][0]
    assert pub["kid"] == k.thumbprint() and pub["use"] == "sig" and pub["alg"] == "ES256"
    assert "d" not in pub  # no private material in the JWKS


def test_tamper_changes_exactly_one_byte():
    k = token_factory.generate_key()
    t = token_factory.sign(token_factory.ear_claims(token_factory.new_nonce()), k)
    t2 = token_factory.tamper_payload(t)
    p1 = base64.urlsafe_b64decode(t.split(".")[1] + "==")
    p2 = base64.urlsafe_b64decode(t2.split(".")[1] + "==")
    assert len(p1) == len(p2)
    assert sum(a != b for a, b in zip(p1, p2)) == 1
    assert t.split(".")[2] == t2.split(".")[2]
    json.loads(p2)


def test_hs256_and_none_headers():
    k = token_factory.generate_key()
    c = token_factory.ear_claims(token_factory.new_nonce())
    assert _decode(token_factory.hs256_confusion(c, k).split(".")[0])["alg"] == "HS256"
    t = token_factory.alg_none(c, k.get("kid"))
    assert t.endswith(".") and _decode(t.split(".")[0])["alg"] == "none"
