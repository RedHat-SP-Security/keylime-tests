"""TPM evidence collection and v3 evidence-verification requests.

Copied from functional/one-shot-attestation-v3-endpoint/v3helper.py so that
tests can share it; that test still uses its own copy for now.

- collect_tpm_evidence(): v2-style TPM evidence data block, gathered with
  the functions of the installed keylime_oneshot_attestation script.
- build_v3_request(): JSON:API body for POST /v3/verify/evidence.
- post_v3_request(): send it (no client certificate) and return the
  status, headers and body.
"""

import base64
import importlib.machinery
import importlib.util
import json
import os
import ssl
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

JSONAPI = "application/vnd.api+json"
EAR_PROFILE = "tag:ietf.org,2026:rats/ear#04"
EAT_JWT = f'application/eat+jwt; eat_profile="{EAR_PROFILE}"'


def load_oneshot_module(path: str):
    loader = importlib.machinery.SourceFileLoader("keylime_oneshot_attestation", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _read_optional(path: Optional[str]) -> str:
    if not path:
        return ""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def collect_tpm_evidence(
    oneshot_script: str,
    *,
    hash_alg: str = "sha256",
    mb_log: Optional[str] = None,
    runtime_policy: Optional[str] = None,
    tpm_policy: Optional[str] = None,
    mb_policy: Optional[str] = None,
) -> Dict[str, Any]:
    """Collect TPM evidence. Note: the oneshot script prints to stdout."""
    oneshot = load_oneshot_module(oneshot_script)
    if mb_log:
        oneshot.MEASUREDBOOT_ML = mb_log
    oneshot.check_tpm2_tools_version()
    oneshot.start_tpm()
    evidence_nonce = oneshot.random_password(20)
    quote = oneshot.create_quote("", "", "generate", evidence_nonce, "rsa", "rsassa", hash_alg)
    return {
        "quote": quote,
        "nonce": evidence_nonce,
        "hash_alg": hash_alg,
        "tpm_ek": oneshot.EK,
        "tpm_ak": oneshot.AK,
        "tpm_policy": _read_optional(tpm_policy),
        "runtime_policy": _read_optional(runtime_policy),
        "mb_policy": _read_optional(mb_policy),
        "ima_measurement_list": oneshot.get_ima_measurement_list(),
        "mb_log": oneshot.get_mb_log(),
    }


def new_request_nonce(nbytes: int = 32) -> str:
    return base64.urlsafe_b64encode(os.urandom(nbytes)).rstrip(b"=").decode("ascii")


def build_v3_request(
    evidence_data: Dict[str, Any],
    *,
    nonce: Optional[str] = None,
    evidence_id: str = "default",
    evidence_type: str = "tpm",
    policy: str = "tpm:inline",
    drop: Optional[List[str]] = None,
    empty: Optional[List[str]] = None,
) -> Dict[str, Any]:
    attributes: Dict[str, Any] = {
        "nonce": nonce if nonce is not None else new_request_nonce(),
        "evidences": [{"id": evidence_id, "type": evidence_type, "data": evidence_data}],
        "evaluations": [{"evidence": evidence_id, "policy": policy}],
    }
    for field in empty or []:
        attributes[field] = []
    for field in drop or []:
        attributes.pop(field, None)
    return {"data": {"type": "evidence-verification", "attributes": attributes}}


def post_v3_request(
    url: str,
    body: Dict[str, Any],
    *,
    accept: Optional[str] = JSONAPI,
    cafile: Optional[str] = None,
    insecure: bool = False,
    timeout: float = 60.0,
) -> Tuple[int, Dict[str, str], bytes]:
    """POST without a client certificate. Returns (status, lower-cased headers, body)."""
    headers = {"Content-Type": JSONAPI}
    if accept:
        headers["Accept"] = accept
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    ctx = None
    if url.lower().startswith("https://"):
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def extract_token(status: int, headers: Dict[str, str], body: bytes) -> Optional[str]:
    """Token from a v3 response: raw eat+jwt body, or data.attributes.attestation_result."""
    if status != 200:
        return None
    ctype = headers.get("content-type", "")
    if ctype.startswith("application/eat+jwt"):
        return body.decode("ascii").strip()
    try:
        doc = json.loads(body)
        token = doc["data"]["attributes"]["attestation_result"]
    except (ValueError, KeyError, TypeError):
        return None
    return token if isinstance(token, str) else None
