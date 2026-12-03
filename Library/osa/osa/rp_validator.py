"""Pure relying-party validator for Keylime EAR tokens.

Implements the validation contract of TC-INT-001 (keylime one-shot
attestation feature test design). No I/O: the JWKS, the expected nonce
and the clock are passed in. Network fetching and unknown-kid refresh
live in jwks_client / relying_party.

Order of checks (signature before any claim is trusted):
  1. compact JWS structure, protected header JSON
  2. header alg: "none" -> rejected (C7); symmetric HS* -> rejected (C6)
  3. kid present and found in the JWKS -> else rejected (C8)
  4. JWK must carry "alg" and be asymmetric; header alg must equal the
     JWK's alg -- the JWK decides, never the header (C6)
  5. signature verified with the JWK, alg pinned (C5)
  6. exp (C4), nbf, optional iss / eat_profile
  7. eat_nonce == expected nonce, compared as decoded bytes (C3)
  8. ear_status: "affirming" accepted (C1), "contraindicated" rejected (C2)
"""

import base64
import binascii
import json
import re
from typing import Any, Dict, List, Optional, Union

from jwcrypto import jwk as jwcrypto_jwk
from jwcrypto import jws as jwcrypto_jws
from jwcrypto.common import JWException

CHECK_PREFIX = "TC-INT-001"

# Verdict codes -> TC-INT-001 check ID (None: no dedicated check)
CODE_TO_CHECK = {
    "accepted": "C1",
    "ear_status_contraindicated": "C2",
    "nonce_mismatch": "C3",
    "expired": "C4",
    "bad_signature": "C5",
    "alg_denied": "C6",
    "alg_mismatch": "C6",
    "alg_none": "C7",
    "unknown_kid": "C8",
    "malformed": None,
    "missing_kid": None,
    "jwk_unusable": None,
    "missing_claim": None,
    "not_yet_valid": None,
    "issuer_mismatch": None,
    "profile_mismatch": None,
    "nonce_malformed": None,
    "ear_status_not_affirming": None,
}

# Same denylist as the verifier (design "Cryptographic Algorithm Policy").
DENIED_ALGS = frozenset({"none", "HS256", "HS384", "HS512"})
ASYMMETRIC_KTY = frozenset({"EC", "RSA", "OKP", "AKP"})

_B64URL_UNPADDED = re.compile(r"[A-Za-z0-9_-]*")
_B64_ANY = re.compile(r"[A-Za-z0-9+/_-]*={0,2}")


class Verdict:
    """Outcome of a token validation."""

    def __init__(self, code: str, reason: str, claims: Optional[Dict[str, Any]] = None,
                 header: Optional[Dict[str, Any]] = None):
        if code not in CODE_TO_CHECK:
            raise ValueError(f"unknown verdict code {code!r}")
        self.code = code
        self.reason = reason
        self.claims = claims
        self.header = header

    @property
    def accepted(self) -> bool:
        return self.code == "accepted"

    @property
    def check(self) -> Optional[str]:
        c = CODE_TO_CHECK[self.code]
        return f"{CHECK_PREFIX}/{c}" if c else None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "accepted": self.accepted,
            "code": self.code,
            "check": self.check,
            "reason": self.reason,
            "kid": (self.header or {}).get("kid"),
            "ear_status": (self.claims or {}).get("ear_status"),
        }

    def __repr__(self) -> str:
        return f"Verdict({self.code!r}, {self.reason!r})"


def b64url_decode(segment: str) -> bytes:
    """Decode an unpadded base64url segment strictly."""
    if not isinstance(segment, str) or _B64URL_UNPADDED.fullmatch(segment) is None:
        raise ValueError("not unpadded base64url")
    try:
        return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    except (binascii.Error, ValueError) as e:
        raise ValueError(str(e)) from e


def decode_nonce(nonce: Union[str, bytes]) -> bytes:
    """Decode a relying-party nonce given in either base64 alphabet, padded
    or not (KBS uses padded standard base64, RFC 9711 clients unpadded
    base64url). Bytes are returned unchanged."""
    if isinstance(nonce, bytes):
        return nonce
    if not isinstance(nonce, str) or not nonce or _B64_ANY.fullmatch(nonce) is None:
        raise ValueError("nonce is not base64/base64url")
    stripped = nonce.rstrip("=")
    urlsafe = "-" in stripped or "_" in stripped
    padded = stripped + "=" * (-len(stripped) % 4)
    try:
        return base64.b64decode(padded, altchars=b"-_" if urlsafe else None, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(str(e)) from e


def find_jwk(jwks: Dict[str, Any], kid: str) -> Optional[Dict[str, Any]]:
    for key in (jwks or {}).get("keys", []) or []:
        if isinstance(key, dict) and key.get("kid") == kid:
            return key
    return None


def _json_segment(segment: str) -> Dict[str, Any]:
    obj = json.loads(b64url_decode(segment))
    if not isinstance(obj, dict):
        raise ValueError("not a JSON object")
    return obj


def validate_token(
    token: str,
    jwks: Dict[str, Any],
    expected_nonce: Union[str, bytes],
    now: int,
    *,
    leeway: int = 0,
    expected_issuer: Optional[str] = None,
    expected_profile: Optional[str] = None,
) -> Verdict:
    """Validate an EAR token. Returns a Verdict; never raises for bad tokens."""
    if not isinstance(token, str):
        return Verdict("malformed", "token is not a string")
    parts = token.strip().split(".")
    if len(parts) != 3:
        return Verdict("malformed", f"compact JWS needs 3 parts, got {len(parts)}")

    try:
        header = _json_segment(parts[0])
    except (ValueError, UnicodeDecodeError) as e:
        return Verdict("malformed", f"protected header is not base64url JSON: {e}")

    alg = header.get("alg")
    if not isinstance(alg, str) or not alg:
        return Verdict("malformed", "protected header has no alg", header=header)
    if alg.lower() == "none":
        return Verdict("alg_none", "alg 'none' is never accepted", header=header)
    if alg in DENIED_ALGS or alg.upper().startswith("HS"):
        return Verdict("alg_denied", f"symmetric alg {alg!r} is never accepted", header=header)

    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        return Verdict("missing_kid", "protected header has no kid", header=header)
    key = find_jwk(jwks, kid)
    if key is None:
        return Verdict("unknown_kid", f"kid {kid!r} not in JWKS", header=header)

    jwk_alg = key.get("alg")
    if not isinstance(jwk_alg, str) or not jwk_alg:
        return Verdict("jwk_unusable", f"JWK {kid!r} has no alg member; cannot pin the algorithm", header=header)
    if key.get("kty") not in ASYMMETRIC_KTY or jwk_alg in DENIED_ALGS:
        return Verdict("jwk_unusable", f"JWK {kid!r} is not an asymmetric signing key", header=header)
    if key.get("use") not in (None, "sig"):
        return Verdict("jwk_unusable", f"JWK {kid!r} has use={key.get('use')!r}", header=header)
    if alg != jwk_alg:
        return Verdict("alg_mismatch", f"header alg {alg!r} != JWK alg {jwk_alg!r}", header=header)

    try:
        pub = jwcrypto_jwk.JWK(**key)
        verifier = jwcrypto_jws.JWS()
        verifier.allowed_algs = [jwk_alg]
        verifier.deserialize(token.strip())
        verifier.verify(pub, alg=jwk_alg)
    except (JWException, ValueError, TypeError) as e:
        return Verdict("bad_signature", f"signature verification failed: {e}", header=header)

    try:
        claims = json.loads(verifier.payload)
        if not isinstance(claims, dict):
            raise ValueError("payload is not a JSON object")
    except (ValueError, UnicodeDecodeError) as e:
        return Verdict("malformed", f"payload is not a JSON object: {e}", header=header)

    def reject(code: str, reason: str) -> Verdict:
        return Verdict(code, reason, claims=claims, header=header)

    exp = claims.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int):
        return reject("missing_claim", "exp is missing or not an integer")
    if now >= exp + leeway:
        return reject("expired", f"token expired at {exp}, now {now}")
    nbf = claims.get("nbf")
    if nbf is not None:
        if isinstance(nbf, bool) or not isinstance(nbf, int):
            return reject("missing_claim", "nbf is not an integer")
        if now + leeway < nbf:
            return reject("not_yet_valid", f"token not valid before {nbf}, now {now}")

    if expected_issuer is not None and claims.get("iss") != expected_issuer:
        return reject("issuer_mismatch", f"iss {claims.get('iss')!r} != {expected_issuer!r}")
    if expected_profile is not None and claims.get("eat_profile") != expected_profile:
        return reject("profile_mismatch", f"eat_profile {claims.get('eat_profile')!r} != {expected_profile!r}")

    try:
        want = decode_nonce(expected_nonce)
    except ValueError as e:
        raise ValueError(f"expected nonce is invalid: {e}") from e
    eat_nonce = claims.get("eat_nonce")
    if eat_nonce is None:
        return reject("missing_claim", "eat_nonce is missing")
    # RFC 9711 allows an array of nonces; Keylime emits a single string.
    candidates: List[Any] = eat_nonce if isinstance(eat_nonce, list) else [eat_nonce]
    decoded = []
    for c in candidates:
        try:
            decoded.append(b64url_decode(c))
        except ValueError:
            return reject("nonce_malformed", f"eat_nonce {c!r} is not canonical unpadded base64url")
    if want not in decoded:
        return reject("nonce_mismatch", "eat_nonce does not match the relying party nonce")

    status = claims.get("ear_status")
    if status == "affirming":
        return Verdict("accepted", "token valid, ear_status affirming", claims=claims, header=header)
    if status == "contraindicated":
        return reject("ear_status_contraindicated", "ear_status is contraindicated")
    if status is None:
        return reject("missing_claim", "ear_status is missing")
    return reject("ear_status_not_affirming", f"ear_status is {status!r}")
