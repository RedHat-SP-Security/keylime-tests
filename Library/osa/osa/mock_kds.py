"""Mock AMD KDS/CRL server (harness H-MOCK-KDS, SECENGSP-13188).

A controllable stand-in for the AMD Key Distribution Service that the
verifier's `snp_kds_url` can point at. It needs no network and no Keylime
service. The URL layout copies the real KDS (base `/vcek/v1/`, AMD spec
57230):

  GET {base}/{product}/{hwid}?blSPL=&teeSPL=&snpSPL=&ucodeSPL=[&fmcSPL=]
                                     VCEK certificate, DER
  GET {base}/{product}/cert_chain    ASK + ARK, PEM (genuine AMD copy)
  GET {base}/{product}/crl           CRL, DER (see CRL modes)

`product` is `Milan`, `Genoa` or `Turin`. Turin uses an 8-byte hwid and
needs `fmcSPL`. Missing or non-numeric SPL parameters -> HTTP 400; an
unknown (product, hwid, TCB) -> HTTP 404. Responses use
`application/octet-stream`, as the real KDS does.

VCEKs are loaded from PEM/DER files. The lookup key (product, hwid, SPLs)
is read from the AMD extensions of each VCEK (OIDs 1.3.6.1.4.1.3704.1.*),
so any recorded `vcek.pem` can be dropped in.

Runtime control (no restart; JSON over the same port, not counted as KDS
requests):

  GET  /_control/state                 loaded VCEKs, faults, delays, CRL modes,
                                       per-endpoint request counts (incl. 0),
                                       in-flight and max in-flight connections
  GET  /_control/requests[?endpoint=E][&path=P]
                                       request log (+ count)
  POST /_control/reset                 everything back to defaults
  POST /_control/reset-log             request log, counters, max in-flight
  POST /_control/fault  {"endpoint", "mode": "normal"|"error"|"hang",
                         "status": 503, "count": N, "hang_max": 600}
                         count: apply to the next N requests only (hang too);
                         a hung request is released when the fault
                         configuration changes or after hang_max
  POST /_control/delay  {"endpoint", "seconds"}
  POST /_control/vcek   {"key" | "hwid", "variant": "genuine"|"foreign-ask"}
  POST /_control/crl    {"mode", "product"?, "serials"?}

Endpoints: `vcek`, `cert_chain`, `crl` (or `*` for fault/delay on all).

CRL modes (TC-SNP-007):
  real            the genuine AMD CRL copy for the product (signed by the ARK)
  empty           an empty CRL signed by the throwaway test key
  revoke-vcek     test-signed CRL listing the VCEK serials of the product
                  (or `serials`); issuer DN = the AMD ARK
  revoke-ask      test-signed CRL listing the product's ASK serial
  foreign-signed  same content as revoke-vcek (named for TC-SNP-007/C9)
  unavailable     HTTP 503
Test-signed CRLs only take effect in a verifier whose CRL signature check
is bypassed by the test (see TC-SNP-007); that is their purpose.

VCEK variant `foreign-ask`: the same certificate (subject, issuer DN,
serial, public key, extensions) re-signed by a throwaway key instead of the
AMD ASK, for chain-validation-failure cases (TC-SNP-005/C6).
"""

import argparse
import datetime
import json
import os
import ssl
import sys
import threading
import time
import urllib.parse
import warnings
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterable, List, Optional, Tuple

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

DEFAULT_BASE_PATH = "/vcek/v1"
FIXTURES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures", "kds")
DEFAULT_VCEK_DIR = os.path.join(FIXTURES_DIR, "vcek")
DEFAULT_AMD_DIR = os.path.join(FIXTURES_DIR, "amd")
PRODUCTS = ("Milan", "Genoa", "Turin")
ENDPOINTS = ("vcek", "cert_chain", "crl")
CRL_MODES = ("real", "empty", "revoke-vcek", "revoke-ask", "foreign-signed", "unavailable")
VCEK_VARIANTS = ("genuine", "foreign-ask")
OCTET = "application/octet-stream"

_AMD = "1.3.6.1.4.1.3704.1."
OID_PRODUCT = _AMD + "2"
OID_HWID = _AMD + "4"
# query parameter -> TCB SPL extension OID
SPL_OIDS = {
    "blSPL": _AMD + "3.1",
    "teeSPL": _AMD + "3.2",
    "snpSPL": _AMD + "3.3",
    "ucodeSPL": _AMD + "3.8",
    "fmcSPL": _AMD + "3.9",
}


def spl_params(product: str) -> Tuple[str, ...]:
    base = ("blSPL", "teeSPL", "snpSPL", "ucodeSPL")
    return base + ("fmcSPL",) if product == "Turin" else base


# --- minimal DER helpers for the AMD extension values ------------------------

def _der_tlv(raw: bytes) -> Optional[Tuple[int, bytes]]:
    """(tag, content) if raw is exactly one DER TLV, else None."""
    if len(raw) < 2:
        return None
    tag, length, off = raw[0], raw[1], 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4 or len(raw) < 2 + n:
            return None
        length = int.from_bytes(raw[2:2 + n], "big")
        off = 2 + n
    if off + length != len(raw):
        return None
    return tag, raw[off:]


def _ext_raw(cert: x509.Certificate, oid: str) -> Optional[bytes]:
    try:
        ext = cert.extensions.get_extension_for_oid(x509.ObjectIdentifier(oid))
    except x509.ExtensionNotFound:
        return None
    return getattr(ext.value, "value", None)


def _ext_int(cert: x509.Certificate, oid: str) -> Optional[int]:
    raw = _ext_raw(cert, oid)
    tlv = _der_tlv(raw) if raw is not None else None
    if not tlv or tlv[0] != 0x02:
        return None
    return int.from_bytes(tlv[1], "big", signed=True)


def _ext_hwid(cert: x509.Certificate) -> Optional[bytes]:
    """hwID: an OCTET STRING in current VCEKs; older Milan VCEKs carry the raw bytes."""
    raw = _ext_raw(cert, OID_HWID)
    if raw is None:
        return None
    tlv = _der_tlv(raw)
    if tlv and tlv[0] == 0x04 and len(tlv[1]) in (8, 64):
        return tlv[1]
    return raw


def _ext_product(cert: x509.Certificate) -> Optional[str]:
    raw = _ext_raw(cert, OID_PRODUCT)
    if raw is None:
        return None
    tlv = _der_tlv(raw)
    text = (tlv[1] if tlv else raw).decode("ascii", "replace")
    return text.split("-", 1)[0]  # "Milan-B0" -> "Milan"


def _cn(name: x509.Name) -> str:
    attrs = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(attrs[0].value) if attrs else ""


_PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA384()), salt_length=48)

# Every AMD VCEK has serial number 0, which RFC 5280 forbids. cryptography
# loads such certificates with a deprecation warning and refuses to build
# them, so serial 0 is written as a placeholder and patched into the
# to-be-signed bytes, which are then re-signed (_patch_and_resign).
warnings.filterwarnings("ignore", message="Parsed a serial number which wasn't positive")


class _TestSigner:
    """Throwaway RSA key. RSASSA-PSS/SHA-384 like AMD; PKCS#1 v1.5 on cryptography < 41."""

    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pss: Optional[bool] = None

    def sign_builder(self, builder):
        if self.pss is not False:
            try:
                obj = builder.sign(self.key, hashes.SHA384(), rsa_padding=_PSS)
                self.pss = True
                return obj
            except TypeError:
                self.pss = False
        return builder.sign(self.key, hashes.SHA384())

    def sign_bytes(self, data: bytes) -> bytes:
        return self.key.sign(data, _PSS if self.pss else padding.PKCS1v15(), hashes.SHA384())


def _patch_and_resign(der: bytes, tbs: bytes, signature: bytes, old: bytes, new: bytes,
                      signer: _TestSigner) -> bytes:
    """Replace `old` by `new` (same length) in the TBS part of a signed object and re-sign it."""
    if len(old) != len(new) or tbs.count(old) != 1:
        raise ValueError("cannot patch the to-be-signed bytes unambiguously")
    new_tbs = tbs.replace(old, new)
    new_sig = signer.sign_bytes(new_tbs)
    if len(new_sig) != len(signature) or der.count(tbs) != 1 or der.count(signature) != 1:
        raise ValueError("cannot re-sign in place")
    return der.replace(tbs, new_tbs).replace(signature, new_sig)


def _utc(cert_or_crl, attr: str) -> Optional[datetime.datetime]:
    value = getattr(cert_or_crl, attr + "_utc", None)
    if value is None:
        value = getattr(cert_or_crl, attr)
        if value is not None:
            value = value.replace(tzinfo=datetime.timezone.utc)
    return value


def load_pem_certs(data: bytes) -> List[x509.Certificate]:
    marker = b"-----END CERTIFICATE-----"
    return [x509.load_pem_x509_certificate(chunk + marker)
            for chunk in data.split(marker) if b"-----BEGIN CERTIFICATE-----" in chunk]


# --- data model --------------------------------------------------------------

class Vcek:
    def __init__(self, path: str, cert: x509.Certificate):
        self.path = path
        self.cert = cert
        self.der = cert.public_bytes(serialization.Encoding.DER)
        product = _ext_product(cert) or _cn(cert.issuer).replace("SEV-", "")
        if product not in PRODUCTS:
            raise ValueError(f"{path}: unknown product {product!r}")
        self.product = product
        hwid = _ext_hwid(cert)
        if hwid is None:
            raise ValueError(f"{path}: no hwID extension ({OID_HWID})")
        self.hwid = hwid.hex()
        self.spl: Dict[str, int] = {}
        for param in spl_params(product):
            value = _ext_int(cert, SPL_OIDS[param])
            if value is None:
                raise ValueError(f"{path}: no {param} extension ({SPL_OIDS[param]})")
            self.spl[param] = value
        self.key = make_key(product, self.hwid, self.spl)

    def url_path(self, base: str = DEFAULT_BASE_PATH) -> str:
        query = "&".join(f"{p}={self.spl[p]}" for p in spl_params(self.product))
        return f"{base}/{self.product}/{self.hwid}?{query}"

    def info(self, base: str) -> Dict[str, Any]:
        return {"key": self.key, "product": self.product, "hwid": self.hwid, "spl": self.spl,
                "serial": self.cert.serial_number, "file": os.path.basename(self.path),
                "url_path": self.url_path(base)}


def make_key(product: str, hwid: str, spl: Dict[str, int]) -> str:
    return f"{product}/{hwid.lower()}/" + ".".join(str(spl[p]) for p in spl_params(product))


def load_vceks(paths: Iterable[str]) -> List[Vcek]:
    out: List[Vcek] = []
    for path in paths:
        with open(path, "rb") as f:
            data = f.read()
        cert = (x509.load_pem_x509_certificate(data) if b"-----BEGIN" in data
                else x509.load_der_x509_certificate(data))
        out.append(Vcek(path, cert))
    return out


def vcek_files(dirs: Iterable[str], files: Iterable[str]) -> List[str]:
    paths = list(files)
    for d in dirs:
        paths += sorted(os.path.join(d, n) for n in os.listdir(d) if n.endswith((".pem", ".der", ".crt")))
    return paths


class AmdProductData:
    """Genuine AMD material for one product: cert_chain.pem (ASK + ARK) and crl.der."""

    def __init__(self, product: str, directory: Optional[str] = None):
        self.product = product
        self.chain_pem: Optional[bytes] = None
        self.ask: Optional[x509.Certificate] = None
        self.ark: Optional[x509.Certificate] = None
        self.crl_der: Optional[bytes] = None
        if directory is None:
            return
        chain = os.path.join(directory, "cert_chain.pem")
        if os.path.exists(chain):
            with open(chain, "rb") as f:
                self.chain_pem = f.read()
            for cert in load_pem_certs(self.chain_pem):
                if _cn(cert.subject).startswith("ARK-"):
                    self.ark = cert
                else:
                    self.ask = cert
        crl = os.path.join(directory, "crl.der")
        if os.path.exists(crl):
            with open(crl, "rb") as f:
                self.crl_der = f.read()

    def ark_name(self) -> x509.Name:
        if self.ark is not None:
            return self.ark.subject
        return x509.Name([
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, "Engineering"),
            x509.NameAttribute(NameOID.COUNTRY_NAME, "US"),
            x509.NameAttribute(NameOID.LOCALITY_NAME, "Santa Clara"),
            x509.NameAttribute(NameOID.STATE_OR_PROVINCE_NAME, "CA"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Advanced Micro Devices"),
            x509.NameAttribute(NameOID.COMMON_NAME, f"ARK-{self.product}"),
        ])

    def real_crl_info(self) -> Optional[Dict[str, Any]]:
        if self.crl_der is None:
            return None
        crl = x509.load_der_x509_crl(self.crl_der)
        nxt = _utc(crl, "next_update")
        return {"next_update": nxt.isoformat() if nxt else None,
                "stale": bool(nxt and nxt < datetime.datetime.now(datetime.timezone.utc)),
                "revoked_serials": [r.serial_number for r in crl]}


def load_amd(directory: str) -> Dict[str, AmdProductData]:
    out = {}
    for product in PRODUCTS:
        d = os.path.join(directory, product)
        if os.path.isdir(d):
            out[product] = AmdProductData(product, d)
    return out


# --- server ------------------------------------------------------------------

class MockKdsServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, vceks: List[Vcek], amd: Dict[str, AmdProductData], *,
                 base_path: str = DEFAULT_BASE_PATH, log_path: Optional[str] = None):
        super().__init__(address, _Handler)
        self.base_path = "/" + base_path.strip("/")
        self.vceks = {v.key: v for v in vceks}
        self.amd = amd
        self.log_path = log_path
        self.lock = threading.Lock()
        self._signer: Optional[_TestSigner] = None
        self._foreign: Dict[str, bytes] = {}
        self.fault_gen = 0  # bumped on every fault-configuration change; releases hung requests
        self.reset()

    # state ------------------------------------------------------------------
    def reset(self) -> None:
        with self.lock:
            self.faults: Dict[str, Dict[str, Any]] = {e: {"mode": "normal"} for e in ENDPOINTS}
            self.delays: Dict[str, float] = {e: 0.0 for e in ENDPOINTS}
            self.variants: Dict[str, str] = {}
            self.crl_modes: Dict[str, Dict[str, Any]] = {"*": {"mode": "real"}}
            self.fault_gen += 1
        self.reset_log()

    def reset_log(self) -> None:
        with self.lock:
            self.requests: List[Dict[str, Any]] = []
            self.counts: Dict[str, int] = {e: 0 for e in ENDPOINTS + ("other",)}
            self.inflight: Dict[str, int] = {e: 0 for e in ENDPOINTS + ("other",)}
            self.max_inflight: Dict[str, int] = dict(self.inflight)
            self.inflight_total = 0
            self.max_inflight_total = 0

    def state(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "base_path": self.base_path,
                "vceks": [v.info(self.base_path) for v in self.vceks.values()],
                "products": {p: {"cert_chain": d.chain_pem is not None,
                                 "ask_serial": d.ask.serial_number if d.ask else None,
                                 "real_crl": d.real_crl_info()} for p, d in self.amd.items()},
                "faults": json.loads(json.dumps(self.faults)),
                "delays": dict(self.delays),
                "vcek_variants": dict(self.variants),
                "crl_modes": json.loads(json.dumps(self.crl_modes)),
                "counts": dict(self.counts),
                "inflight": dict(self.inflight),
                "max_inflight": dict(self.max_inflight),
                "inflight_total": self.inflight_total,
                "max_inflight_total": self.max_inflight_total,
            }

    def enter(self, endpoint: str) -> None:
        with self.lock:
            self.counts[endpoint] += 1
            self.inflight[endpoint] += 1
            self.inflight_total += 1
            self.max_inflight[endpoint] = max(self.max_inflight[endpoint], self.inflight[endpoint])
            self.max_inflight_total = max(self.max_inflight_total, self.inflight_total)

    def leave(self, endpoint: str, entry: Dict[str, Any]) -> None:
        with self.lock:
            self.inflight[endpoint] -= 1
            self.inflight_total -= 1
            self.requests.append(entry)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")

    def take_fault(self, endpoint: str) -> Dict[str, Any]:
        """The fault applying to this request (decrements a count-limited fault)."""
        with self.lock:
            fault = dict(self.faults[endpoint])
            if fault["mode"] != "normal" and fault.get("count") is not None:
                remaining = self.faults[endpoint]["count"] - 1
                if remaining <= 0:
                    self.faults[endpoint] = {"mode": "normal"}
                else:
                    self.faults[endpoint]["count"] = remaining
            return fault

    def fault_generation(self) -> int:
        with self.lock:
            return self.fault_gen

    # test PKI -----------------------------------------------------------------
    def signer(self) -> _TestSigner:
        with self.lock:
            if self._signer is None:
                self._signer = _TestSigner()
            return self._signer

    def test_public_key(self):
        return self.signer().key.public_key()

    def foreign_vcek_der(self, vcek: Vcek) -> bytes:
        signer = self.signer()
        with self.lock:
            cached = self._foreign.get(vcek.key)
        if cached is not None:
            return cached
        c = vcek.cert
        serial = c.serial_number
        builder = (x509.CertificateBuilder()
                   .subject_name(c.subject).issuer_name(c.issuer)
                   .public_key(c.public_key()).serial_number(serial if serial > 0 else 1)
                   .not_valid_before(_utc(c, "not_valid_before"))
                   .not_valid_after(_utc(c, "not_valid_after")))
        for ext in c.extensions:
            builder = builder.add_extension(ext.value, ext.critical)
        cert = signer.sign_builder(builder)
        der = cert.public_bytes(serialization.Encoding.DER)
        if serial == 0:  # version [0] v3, then INTEGER serial: 1 -> 0
            der = _patch_and_resign(der, cert.tbs_certificate_bytes, cert.signature,
                                    b"\xa0\x03\x02\x01\x02\x02\x01\x01", b"\xa0\x03\x02\x01\x02\x02\x01\x00",
                                    signer)
        with self.lock:
            self._foreign[vcek.key] = der
        return der

    def crl_mode(self, product: str) -> Dict[str, Any]:
        with self.lock:
            return dict(self.crl_modes.get(product) or self.crl_modes["*"])

    def build_crl(self, product: str, serials: List[int]) -> bytes:
        data = self.amd.get(product) or AmdProductData(product)
        now = datetime.datetime.now(datetime.timezone.utc)
        builder = (x509.CertificateRevocationListBuilder()
                   .issuer_name(data.ark_name())
                   .last_update(now - datetime.timedelta(minutes=1))
                   .next_update(now + datetime.timedelta(days=7))
                   .add_extension(x509.CRLNumber(int(now.timestamp())), critical=False))
        wanted = set(serials)
        if any(s < 0 for s in wanted):
            raise ValueError("negative serial numbers are not supported")
        # serial 0 (every VCEK) cannot be built: use a free one-byte placeholder, patch it afterwards
        placeholder = next(p for p in range(0x7F, 0, -1) if p not in wanted) if 0 in wanted else None
        for serial in sorted(wanted):
            builder = builder.add_revoked_certificate(
                x509.RevokedCertificateBuilder().serial_number(placeholder if serial == 0 else serial)
                .revocation_date(now - datetime.timedelta(minutes=1)).build())
        signer = self.signer()
        crl = signer.sign_builder(builder)
        der = crl.public_bytes(serialization.Encoding.DER)
        if placeholder is not None:  # revoked entry: INTEGER serial followed by UTCTime
            der = _patch_and_resign(der, crl.tbs_certlist_bytes, crl.signature,
                                    bytes([0x02, 0x01, placeholder, 0x17]), b"\x02\x01\x00\x17", signer)
        return der


def _parse_serial(value: Any) -> int:
    if isinstance(value, int):
        return value
    text = str(value).strip().lower()
    return int(text, 16) if text.startswith("0x") else int(text)


class _Handler(BaseHTTPRequestHandler):
    server: MockKdsServer
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence default stderr logging
        pass

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: Any) -> None:
        self._send(code, (json.dumps(obj, sort_keys=True) + "\n").encode())

    # control API ----------------------------------------------------------------
    def _control(self, method: str, path: str, query: Dict[str, List[str]]) -> None:
        srv = self.server
        body: Dict[str, Any] = {}
        if method == "POST":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
        if method == "GET" and path == "/_control/state":
            return self._json(200, srv.state())
        if method == "GET" and path == "/_control/requests":
            with srv.lock:
                entries = list(srv.requests)
            if "endpoint" in query:
                entries = [e for e in entries if e["endpoint"] == query["endpoint"][0]]
            if "path" in query:
                entries = [e for e in entries if e["path"] == query["path"][0]]
            return self._json(200, {"count": len(entries), "entries": entries})
        if method != "POST":
            return self._json(404, {"error": f"unknown control request {method} {path}"})
        try:
            body = json.loads(raw) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
            result = self._control_post(path, body)
        except (ValueError, KeyError, TypeError) as e:
            return self._json(400, {"error": str(e)})
        if result is None:
            return self._json(404, {"error": f"unknown control request POST {path}"})
        return self._json(200, result)

    @staticmethod
    def _endpoints(body: Dict[str, Any]) -> List[str]:
        endpoint = body.get("endpoint", "*")
        if endpoint == "*":
            return list(ENDPOINTS)
        if endpoint not in ENDPOINTS:
            raise ValueError(f"endpoint must be one of {ENDPOINTS} or '*'")
        return [endpoint]

    def _control_post(self, path: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        srv = self.server
        if path == "/_control/reset":
            srv.reset()
        elif path == "/_control/reset-log":
            srv.reset_log()
        elif path == "/_control/fault":
            mode = body.get("mode", "normal")
            if mode not in ("normal", "error", "hang"):
                raise ValueError("mode must be normal, error or hang")
            fault: Dict[str, Any] = {"mode": mode}
            if mode == "error":
                fault["status"] = int(body.get("status", 503))
                if not 400 <= fault["status"] <= 599:
                    raise ValueError("status must be 4xx or 5xx")
            if mode == "hang":
                fault["hang_max"] = float(body.get("hang_max", 600))
            if mode != "normal" and body.get("count") is not None:
                fault["count"] = int(body["count"])
                if fault["count"] < 1:
                    raise ValueError("count must be >= 1")
            endpoints = self._endpoints(body)
            with srv.lock:
                for e in endpoints:
                    srv.faults[e] = dict(fault)
                srv.fault_gen += 1  # releases requests hanging on the previous configuration
        elif path == "/_control/delay":
            seconds = float(body.get("seconds", 0))
            if seconds < 0:
                raise ValueError("seconds must be >= 0")
            endpoints = self._endpoints(body)
            with srv.lock:
                for e in endpoints:
                    srv.delays[e] = seconds
        elif path == "/_control/vcek":
            variant = body.get("variant", "genuine")
            if variant not in VCEK_VARIANTS:
                raise ValueError(f"variant must be one of {VCEK_VARIANTS}")
            if "key" in body:
                keys = [body["key"]] if body["key"] in srv.vceks else []
            elif "hwid" in body:
                keys = [k for k, v in srv.vceks.items() if v.hwid == str(body["hwid"]).lower()]
            else:
                raise ValueError("give 'key' or 'hwid'")
            if not keys:
                raise ValueError("no loaded VCEK matches")
            with srv.lock:
                for k in keys:
                    srv.variants[k] = variant
        elif path == "/_control/crl":
            mode = body.get("mode")
            if mode not in CRL_MODES:
                raise ValueError(f"mode must be one of {CRL_MODES}")
            product = body.get("product", "*")
            if product != "*" and product not in PRODUCTS:
                raise ValueError(f"product must be one of {PRODUCTS} or '*'")
            setting: Dict[str, Any] = {"mode": mode}
            if body.get("serials") is not None:
                setting["serials"] = [_parse_serial(s) for s in body["serials"]]
            with srv.lock:
                if product == "*":
                    srv.crl_modes = {"*": setting}
                else:
                    srv.crl_modes[product] = setting
        else:
            return None
        return srv.state()

    # KDS endpoints ----------------------------------------------------------------
    def _route(self, path: str) -> Tuple[str, Optional[str], Optional[str]]:
        base = self.server.base_path
        if not path.startswith(base + "/"):
            return "other", None, None
        parts = path[len(base) + 1:].split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            return "other", None, None
        product, leaf = parts
        if leaf in ("cert_chain", "crl"):
            return leaf, product, None
        return "vcek", product, leaf

    def _serve(self, endpoint: str, product: Optional[str], hwid: Optional[str],
               query: Dict[str, List[str]], entry: Dict[str, Any]) -> Tuple[int, bytes, str]:
        srv = self.server
        if endpoint == "other":
            return 404, b'{"error": "not found"}', "application/json"
        if product not in PRODUCTS:
            return 404, b"unknown product", "text/plain"
        if endpoint == "cert_chain":
            data = srv.amd.get(product)
            if not data or data.chain_pem is None:
                return 404, b"no cert_chain for product", "text/plain"
            return 200, data.chain_pem, OCTET
        if endpoint == "crl":
            return self._serve_crl(product, entry)
        params = spl_params(product)
        spl = {}
        for p in params:
            values = query.get(p)
            if not values or not values[0].isdigit():
                return 400, f"missing or invalid {p}".encode(), "text/plain"
            spl[p] = int(values[0])
        key = make_key(product, hwid or "", spl)
        entry["key"] = key
        vcek = srv.vceks.get(key)
        if vcek is None:
            return 404, b"no VCEK for this hwid/TCB", "text/plain"
        with srv.lock:
            variant = srv.variants.get(key, "genuine")
        entry["variant"] = variant
        der = srv.foreign_vcek_der(vcek) if variant == "foreign-ask" else vcek.der
        return 200, der, OCTET

    def _serve_crl(self, product: str, entry: Dict[str, Any]) -> Tuple[int, bytes, str]:
        srv = self.server
        setting = srv.crl_mode(product)
        mode = setting["mode"]
        entry["crl_mode"] = mode
        data = srv.amd.get(product)
        if mode == "unavailable":
            return 503, b"CRL unavailable (mock)", "text/plain"
        if mode == "real":
            if not data or data.crl_der is None:
                return 404, b"no real CRL for product", "text/plain"
            return 200, data.crl_der, OCTET
        serials: Optional[List[int]] = setting.get("serials")
        if mode == "empty":
            serials = []
        elif mode == "revoke-ask" and serials is None:
            if not data or data.ask is None:
                return 404, b"no ASK known for product", "text/plain"
            serials = [data.ask.serial_number]
        elif serials is None:  # revoke-vcek, foreign-signed
            serials = [v.cert.serial_number for v in srv.vceks.values() if v.product == product]
        entry["crl_serials"] = sorted(set(serials))
        return 200, srv.build_crl(product, serials), OCTET

    def _hang(self, hang_max: float, generation: int) -> None:
        """Hang until the fault configuration changes (control API) or hang_max expires.

        Keyed to the generation captured when the request took the fault, not
        to the live fault mode: a count-limited hang must keep hanging after
        take_fault() has spent the count (the shared fault is already back to
        "normal" then); switching the fault via the control API bumps the
        generation and releases the request.
        """
        deadline = time.monotonic() + hang_max
        while time.monotonic() < deadline and self.server.fault_generation() == generation:
            time.sleep(0.05)

    def do_GET(self):  # pylint: disable=invalid-name
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if url.path.startswith("/_control/"):
            return self._control("GET", url.path, query)
        endpoint, product, hwid = self._route(url.path)
        srv = self.server
        start = time.time()
        entry: Dict[str, Any] = {"time": start, "method": "GET", "path": url.path, "query": url.query,
                                 "endpoint": endpoint, "product": product}
        if hwid is not None:
            entry["hwid"] = hwid.lower()
        srv.enter(endpoint)
        try:
            if endpoint != "other":
                with srv.lock:
                    delay = srv.delays[endpoint]
                if delay:
                    time.sleep(delay)
                generation = srv.fault_generation()
                fault = srv.take_fault(endpoint)
                entry["fault"] = fault["mode"]
                if fault["mode"] == "hang":
                    self._hang(fault["hang_max"], generation)
                    entry["status"] = None  # connection dropped without a response
                    self.close_connection = True
                    return
                if fault["mode"] == "error":
                    entry["status"] = fault["status"]
                    self._send(fault["status"], b"injected error (mock KDS)", "text/plain")
                    return
            code, body, ctype = self._serve(endpoint, product, hwid, query, entry)
            entry["status"] = code
            self._send(code, body, ctype)
        finally:
            entry["duration"] = round(time.time() - start, 3)
            srv.leave(endpoint, entry)

    def do_POST(self):  # pylint: disable=invalid-name
        url = urllib.parse.urlsplit(self.path)
        if url.path.startswith("/_control/"):
            return self._control("POST", url.path, urllib.parse.parse_qs(url.query))
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        return self._send(405, b"method not allowed", "text/plain")


# --- helpers for tests and the CLI ---------------------------------------------

def build_server(*, vcek_dirs: Optional[List[str]] = None, vcek_paths: Optional[List[str]] = None,
                 amd_dir: str = DEFAULT_AMD_DIR, bind: str = "127.0.0.1", port: int = 0,
                 tls: Optional[Tuple[str, str]] = None, **kwargs) -> MockKdsServer:
    if vcek_dirs is None and not vcek_paths:
        vcek_dirs = [DEFAULT_VCEK_DIR]
    vceks = load_vceks(vcek_files(vcek_dirs or [], vcek_paths or []))
    server = MockKdsServer((bind, port), vceks, load_amd(amd_dir), **kwargs)
    if tls:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    return server


def start_in_thread(**kwargs) -> MockKdsServer:
    """Start a mock KDS in a daemon thread (for unit tests); returns it (server.server_port)."""
    server = build_server(**kwargs)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class MockKdsControl:
    """Small client for the control API (for tests driving the harness from Python)."""

    def __init__(self, base_url: str, cafile: Optional[str] = None, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.ctx = ssl.create_default_context(cafile=cafile) if base_url.startswith("https") else None

    def _call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as resp:
            return json.loads(resp.read())

    def state(self) -> Dict[str, Any]:
        return self._call("GET", "/_control/state")

    def requests(self, endpoint: Optional[str] = None) -> Dict[str, Any]:
        q = f"?endpoint={endpoint}" if endpoint else ""
        return self._call("GET", "/_control/requests" + q)

    def reset(self) -> Dict[str, Any]:
        return self._call("POST", "/_control/reset", {})

    def reset_log(self) -> Dict[str, Any]:
        return self._call("POST", "/_control/reset-log", {})

    def fault(self, endpoint: str, mode: str, **kw) -> Dict[str, Any]:
        return self._call("POST", "/_control/fault", dict(endpoint=endpoint, mode=mode, **kw))

    def delay(self, endpoint: str, seconds: float) -> Dict[str, Any]:
        return self._call("POST", "/_control/delay", {"endpoint": endpoint, "seconds": seconds})

    def vcek_variant(self, variant: str, *, key: Optional[str] = None,
                     hwid: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"variant": variant}
        body.update({"key": key} if key else {"hwid": hwid})
        return self._call("POST", "/_control/vcek", body)

    def crl(self, mode: str, product: str = "*", serials: Optional[List[Any]] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"mode": mode, "product": product}
        if serials is not None:
            body["serials"] = serials
        return self._call("POST", "/_control/crl", body)


def fetch_amd(out_dir: str, products: Iterable[str] = PRODUCTS, base_url: str = "https://kdsintf.amd.com",
              timeout: float = 30.0) -> List[str]:
    """Download the genuine cert_chain and CRL per product (network; used to refresh the fixtures)."""
    written = []
    for product in products:
        d = os.path.join(out_dir, product)
        os.makedirs(d, exist_ok=True)
        for leaf, name in (("cert_chain", "cert_chain.pem"), ("crl", "crl.der")):
            with urllib.request.urlopen(f"{base_url}{DEFAULT_BASE_PATH}/{product}/{leaf}", timeout=timeout) as r:
                data = r.read()
            path = os.path.join(d, name)
            with open(path, "wb") as f:
                f.write(data)
            written.append(path)
    return written


def main(argv: Optional[List[str]] = None) -> int:
    from osa.stub_jwks import make_self_signed  # pylint: disable=import-outside-toplevel

    p = argparse.ArgumentParser(prog="osa serve-kds", description="Mock AMD KDS/CRL server (H-MOCK-KDS)")
    p.add_argument("--vcek-dir", action="append", help=f"directory of VCEK files (default {DEFAULT_VCEK_DIR})")
    p.add_argument("--vcek", action="append", help="one VCEK file; repeatable")
    p.add_argument("--amd-dir", default=DEFAULT_AMD_DIR, help="<product>/cert_chain.pem and crl.der")
    p.add_argument("--base-path", default=DEFAULT_BASE_PATH)
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--port-file", help="write the bound port here (useful with --port 0)")
    p.add_argument("--log", help="append one JSON line per KDS request")
    p.add_argument("--tls-cert")
    p.add_argument("--tls-key")
    p.add_argument("--tls-self-signed", metavar="DIR", help="generate cert.pem/key.pem in DIR and serve HTTPS")
    p.add_argument("--list", action="store_true", help="print the loaded VCEKs (JSON) and exit")
    p.add_argument("--fetch-amd", metavar="DIR", help="download genuine AMD cert_chain/crl into DIR and exit")
    args = p.parse_args(argv)

    if args.fetch_amd:
        for path in fetch_amd(args.fetch_amd):
            print(path)
        return 0
    if args.list:
        dirs = args.vcek_dir if args.vcek_dir is not None else ([] if args.vcek else [DEFAULT_VCEK_DIR])
        vceks = load_vceks(vcek_files(dirs, args.vcek or []))
        print(json.dumps([v.info("/" + args.base_path.strip("/")) for v in vceks], indent=2))
        return 0

    tls = None
    if args.tls_self_signed:
        tls = make_self_signed(args.tls_self_signed)
    elif args.tls_cert or args.tls_key:
        if not (args.tls_cert and args.tls_key):
            p.error("--tls-cert and --tls-key go together")
        tls = (args.tls_cert, args.tls_key)
    server = build_server(vcek_dirs=args.vcek_dir, vcek_paths=args.vcek, amd_dir=args.amd_dir, bind=args.bind,
                          port=args.port, tls=tls, base_path=args.base_path, log_path=args.log)
    port = server.server_port
    if args.port_file:
        with open(args.port_file, "w", encoding="ascii") as f:
            f.write(f"{port}\n")
    scheme = "https" if tls else "http"
    print(f"mock KDS serving {scheme}://{args.bind}:{port}{server.base_path}/ "
          f"({len(server.vceks)} VCEKs, products with AMD data: {', '.join(sorted(server.amd))})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
