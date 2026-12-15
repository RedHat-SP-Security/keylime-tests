"""Mint labelled EAR token fixtures for relying-party tests.

Token shape follows the Keylime implementation, not the design examples:
  - header {"alg", "typ": "JWT", "kid": RFC 7638 thumbprint}  (keylime#1979)
  - claims as assembled by keylime/claims/ear.py (keylime#1986): draft-06 /
    ear 0.6.0 spellings, eat_nonce as canonical unpadded base64url,
    eat_profile "tag:ietf.org,2026:rats/ear#04".
Minted tokens are self-produced fixtures: when Keylime changes the shape
(profile value, claim names), update the constants here and re-mint.

`mint_fixtures()` writes one token per TC-INT-001 case plus a manifest
(fixtures.json) mapping each token to its JWKS, nonce and expected verdict.
"""

import base64
import copy
import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional

from jwcrypto import jwk as jwcrypto_jwk
from jwcrypto import jws as jwcrypto_jws

EAR_PROFILE = "tag:ietf.org,2026:rats/ear#04"
DEFAULT_ISSUER = "https://localhost:8881"
DEFAULT_TTL = 300
VERIFIER_ID = {"developer": "https://keylime.dev", "build": "keylime-osa-token-factory"}

_KEY_PARAMS = {
    "ES256": {"kty": "EC", "crv": "P-256"},
    "ES384": {"kty": "EC", "crv": "P-384"},
    "ES512": {"kty": "EC", "crv": "P-521"},
    "EdDSA": {"kty": "OKP", "crv": "Ed25519"},
    "RS256": {"kty": "RSA", "size": 3072},
    "PS256": {"kty": "RSA", "size": 3072},
}

SAMPLE_TPM_CLAIMS = {
    "pcrs": {"0": "00" * 32, "10": "11" * 32},
    "ima": {"entries_count": 3, "violations": []},
    "measured_boot": {"entries_count": 5},
}


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_nonce(nbytes: int = 32) -> str:
    """Relying-party nonce: random bytes, canonical unpadded base64url."""
    return b64url(os.urandom(nbytes))


def generate_key(alg: str = "ES256") -> jwcrypto_jwk.JWK:
    """Private signing key with kid = RFC 7638 SHA-256 thumbprint (as Keylime)."""
    if alg not in _KEY_PARAMS:
        raise ValueError(f"unsupported alg {alg!r}; choose from {sorted(_KEY_PARAMS)}")
    key = jwcrypto_jwk.JWK.generate(**_KEY_PARAMS[alg])
    key["kid"] = key.thumbprint()
    key["alg"] = alg
    return key


def public_jwk(key: jwcrypto_jwk.JWK) -> Dict[str, Any]:
    pub = json.loads(key.export_public())
    pub["kid"] = key.get("kid")
    pub["use"] = "sig"
    pub["alg"] = key.get("alg")
    return pub


def jwks_of(*keys: jwcrypto_jwk.JWK) -> Dict[str, Any]:
    return {"keys": [public_jwk(k) for k in keys]}


def ear_claims(
    nonce: str,
    *,
    status: str = "affirming",
    iat: Optional[int] = None,
    ttl: int = DEFAULT_TTL,
    iss: str = DEFAULT_ISSUER,
    evidence_id: str = "default",
    policy: str = "tpm:inline",
    attester_claims: Optional[Dict[str, Any]] = None,
    failures: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """EAR claim set with one submod, mirroring keylime assemble_ear_claims()."""
    if iat is None:
        iat = int(time.time())
    if status == "contraindicated" and failures is None:
        failures = [{"type": "tpm.pcr_mismatch", "message": "PCR 0 value is not in the policy", "context": None}]
    return {
        "eat_profile": EAR_PROFILE,
        "iss": iss,
        "iat": iat,
        "nbf": iat,
        "exp": iat + ttl,
        "jti": str(uuid.uuid4()),
        "eat_nonce": b64url(base64.urlsafe_b64decode(nonce + "=" * (-len(nonce) % 4))),
        "ear_verifier_id": dict(VERIFIER_ID),
        "ear_status": status,
        "submods": {
            evidence_id: {
                "ear_status": status,
                "ear_appraisal_policy_ids": [policy],
                "ear_attester_claims": copy.deepcopy(attester_claims or SAMPLE_TPM_CLAIMS),
                "keylime_evidence_type": "tpm",
                "keylime_policy_source": "inline",
                "keylime_failures": failures or [],
                "keylime_trust_anchor_fingerprints": None,
                "keylime_evidence_nonce": "ZXZpZGVuY2Utbm9uY2U",
            }
        },
    }


def sign(claims: Dict[str, Any], key: jwcrypto_jwk.JWK, alg: Optional[str] = None,
         kid: Optional[str] = None) -> str:
    """Compact JWS with the Keylime protected header {alg, typ, kid}."""
    alg = alg or key.get("alg")
    protected = {"alg": alg, "typ": "JWT", "kid": kid or key.get("kid")}
    token = jwcrypto_jws.JWS(json.dumps(claims))
    token.add_signature(key, alg=alg, protected=json.dumps(protected))
    return str(token.serialize(compact=True))


def tamper_payload(token: str) -> str:
    """Modify exactly one byte of the decoded payload (a hex digit of jti),
    keep it valid JSON, re-encode it and keep the original signature."""
    h, p, s = token.split(".")
    payload = base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)).decode()
    claims = json.loads(payload)
    jti = claims["jti"]
    pos = payload.index(jti) + len(jti) - 1
    new_char = "0" if payload[pos] != "0" else "1"
    tampered = payload[:pos] + new_char + payload[pos + 1:]
    return f"{h}.{b64url(tampered.encode())}.{s}"


def hs256_confusion(claims: Dict[str, Any], key: jwcrypto_jwk.JWK, secret_form: str = "pem") -> str:
    """Re-sign claims as HS256 using the PUBLIC key as the HMAC secret
    (algorithm confusion attack). secret_form: "pem" or "jwk"."""
    if secret_form == "pem":
        secret = key.export_to_pem(private_key=False)
    elif secret_form == "jwk":
        secret = json.dumps(public_jwk(key), sort_keys=True).encode()
    else:
        raise ValueError("secret_form must be 'pem' or 'jwk'")
    header = {"alg": "HS256", "typ": "JWT", "kid": key.get("kid")}
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}"
    sig = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64url(sig)}"


def alg_none(claims: Dict[str, Any], kid: str) -> str:
    """Unsecured JWS: alg "none", empty signature."""
    header = {"alg": "none", "typ": "JWT", "kid": kid}
    return f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}."


def _write_json(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, sort_keys=True)
        f.write("\n")


def mint_fixtures(out_dir: str, alg: str = "ES256", now: Optional[int] = None) -> Dict[str, Any]:
    """Write keys/, jwks/, tokens/ and fixtures.json under out_dir; return the manifest.

    Every fixture is validated at manifest["validate_at"] against
    jwks (and jwks_after_refresh, if present, after an unknown-kid refresh).
    """
    if now is None:
        now = int(time.time())
    for sub in ("keys", "jwks", "tokens"):
        os.makedirs(os.path.join(out_dir, sub), exist_ok=True)

    main = generate_key(alg)
    rotated = generate_key(alg)  # appears only after a JWKS refresh
    foreign = generate_key(alg)  # never published
    rsa = generate_key("RS256")  # for the header/JWK alg mismatch case

    keys = {"main": main, "rotated": rotated, "foreign": foreign, "rsa": rsa}
    for name, k in keys.items():
        _write_json(os.path.join(out_dir, "keys", f"{name}.private.jwk.json"), json.loads(k.export_private()))
    jwks_files = {
        "main": jwks_of(main),
        "main+rotated": jwks_of(main, rotated),
    }
    for name, obj in jwks_files.items():
        _write_json(os.path.join(out_dir, "jwks", f"{name}.json"), obj)

    nonce = new_nonce()
    std_nonce_bytes = b"\xfb\xff\xfe" * 11  # base64 of these contains '+' and '/'
    std_nonce = base64.b64encode(std_nonce_bytes).decode()
    std_nonce_url = b64url(std_nonce_bytes)

    def claims(**kw: Any) -> Dict[str, Any]:
        kw.setdefault("iat", now)
        return ear_claims(kw.pop("nonce", nonce), **kw)

    fixtures: List[Dict[str, Any]] = []

    def add(fid: str, check: str, description: str, token: str, code: str, *,
            jwks: str = "main", rp_nonce: str = nonce, after_refresh: Optional[str] = None,
            refresh: bool = False) -> None:
        path = os.path.join("tokens", f"{fid}.jwt")
        with open(os.path.join(out_dir, path), "w", encoding="ascii") as f:
            f.write(token + "\n")
        entry: Dict[str, Any] = {
            "id": fid,
            "check": check,
            "description": description,
            "token": path,
            "nonce": rp_nonce,
            "jwks": f"jwks/{jwks}.json",
            "expected": {"accepted": code == "accepted", "code": code, "refresh": refresh},
        }
        if after_refresh:
            entry["jwks_after_refresh"] = f"jwks/{after_refresh}.json"
        fixtures.append(entry)

    add("C1-valid-affirming", "TC-INT-001/C1", "valid affirming token, expected nonce",
        sign(claims(), main), "accepted")
    add("C1-nonce-std-base64-padded", "TC-INT-001/C3",
        "relying party nonce in padded standard base64; eat_nonce is the canonical base64url of the same bytes",
        sign(claims(nonce=std_nonce_url), main), "accepted", rp_nonce=std_nonce)
    add("C2-contraindicated", "TC-INT-001/C2", "valid token with ear_status contraindicated",
        sign(claims(status="contraindicated"), main), "ear_status_contraindicated")
    add("C3-nonce-mismatch", "TC-INT-001/C3", "eat_nonce differs from the relying party nonce",
        sign(claims(nonce=new_nonce()), main), "nonce_mismatch")
    add("C4-expired", "TC-INT-001/C4", "exp in the past (iat now-900, ttl 300)",
        sign(claims(iat=now - 900), main), "expired")
    add("C5-tampered-payload", "TC-INT-001/C5", "one payload byte modified after signing",
        tamper_payload(sign(claims(), main)), "bad_signature")
    add("C6-hs256-pubkey-pem", "TC-INT-001/C6", "re-signed as HS256 with the PEM public key as HMAC secret",
        hs256_confusion(claims(), main, "pem"), "alg_denied")
    add("C6-hs256-pubkey-jwk", "TC-INT-001/C6", "re-signed as HS256 with the JWK public key as HMAC secret",
        hs256_confusion(claims(), main, "jwk"), "alg_denied")
    add("C6-alg-mismatch", "TC-INT-001/C6",
        "header alg RS256 (signed by another RSA key) with the kid of the published EC key",
        sign(claims(), rsa, alg="RS256", kid=main.get("kid")), "alg_mismatch")
    add("C7-alg-none", "TC-INT-001/C7", "alg none, empty signature",
        alg_none(claims(), main.get("kid")), "alg_none")
    add("C8-unknown-kid", "TC-INT-001/C8", "signed by a key never published; still unknown after refresh",
        sign(claims(), foreign), "unknown_kid", after_refresh="main", refresh=True)
    add("C8-kid-after-refresh", "TC-INT-001/C8",
        "signed by a rotated key; the refreshed JWKS contains it -> accepted after one refresh",
        sign(claims(), rotated), "accepted", after_refresh="main+rotated", refresh=True)

    manifest = {
        "format": 1,
        "generated_at": now,
        "validate_at": now + 1,
        "alg": alg,
        "issuer": DEFAULT_ISSUER,
        "eat_profile": EAR_PROFILE,
        "kids": {name: k.get("kid") for name, k in keys.items()},
        "fixtures": fixtures,
    }
    _write_json(os.path.join(out_dir, "fixtures.json"), manifest)
    return manifest
