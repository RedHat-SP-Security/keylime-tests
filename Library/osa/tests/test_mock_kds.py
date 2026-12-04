"""Unit tests of the mock AMD KDS/CRL harness (osa.mock_kds, SECENGSP-13188 AC1-AC7)."""

import io
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import redirect_stdout

import pytest
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from osa import cli, mock_kds
from osa.stub_jwks import make_self_signed

# every AMD VCEK has serial number 0; cryptography warns on each load
pytestmark = pytest.mark.filterwarnings("ignore:Parsed a serial number which wasn't positive")

PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA384()), salt_length=48)


def amd(product):
    return mock_kds.AmdProductData(product, os.path.join(mock_kds.DEFAULT_AMD_DIR, product))


def verifies(public_key, signature, data, pad=PSS):
    try:
        public_key.verify(signature, data, pad, hashes.SHA384())
        return True
    except InvalidSignature:
        return False


def signed_by_test_key(server, signature, data):
    pad = PSS if server.signer().pss else padding.PKCS1v15()
    return verifies(server.test_public_key(), signature, data, pad)


@pytest.fixture(scope="module")
def server():
    srv = mock_kds.start_in_thread()
    yield srv
    srv.shutdown()


@pytest.fixture
def kds(server):
    """(base URL, control client) with the server reset to defaults."""
    base = f"http://127.0.0.1:{server.server_port}"
    ctl = mock_kds.MockKdsControl(base)
    ctl.reset()
    return base, ctl


def get(url, timeout=5.0, context=None):
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=context) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def post(url, raw):
    req = urllib.request.Request(url, data=raw, method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def vcek_by_product(state, product):
    return next(v for v in state["vceks"] if v["product"] == product)


# --- loading ---------------------------------------------------------------------

def test_fixture_vceks_are_parsed():
    vceks = mock_kds.load_vceks(mock_kds.vcek_files([mock_kds.DEFAULT_VCEK_DIR], []))
    assert sorted(v.product for v in vceks) == ["Genoa", "Genoa", "Milan"]
    assert len({v.hwid for v in vceks}) == 3
    for v in vceks:
        assert len(v.hwid) == 128  # 64-byte chip id
        assert set(v.spl) == {"blSPL", "teeSPL", "snpSPL", "ucodeSPL"}
        assert v.cert.serial_number == 0  # every AMD VCEK has serial 0


def test_list_cli_prints_vceks():
    out = io.StringIO()
    with redirect_stdout(out):
        assert cli.main(["serve-kds", "--list"]) == 0
    listed = json.loads(out.getvalue())
    assert len(listed) == 3
    assert all(e["url_path"].startswith("/vcek/v1/") for e in listed)


# --- R1 / AC1: VCEK serving --------------------------------------------------------

def test_vcek_der_served(kds):
    base, ctl = kds
    for v in ctl.state()["vceks"]:
        status, headers, body = get(base + v["url_path"])
        assert status == 200
        assert headers["Content-Type"] == "application/octet-stream"
        with open(os.path.join(mock_kds.DEFAULT_VCEK_DIR, v["file"]), "rb") as f:
            expected = x509.load_pem_x509_certificate(f.read()).public_bytes(serialization.Encoding.DER)
        assert body == expected


def test_vcek_hwid_is_case_insensitive(kds):
    base, ctl = kds
    v = vcek_by_product(ctl.state(), "Genoa")
    assert get(base + v["url_path"].replace(v["hwid"], v["hwid"].upper()))[0] == 200


def test_vcek_lookup_misses(kds):
    base, ctl = kds
    state = ctl.state()
    genoa = vcek_by_product(state, "Genoa")
    wrong_tcb = genoa["url_path"].replace(f"snpSPL={genoa['spl']['snpSPL']}", "snpSPL=255")
    assert get(base + wrong_tcb)[0] == 404
    assert get(base + genoa["url_path"].replace("/Genoa/", "/Milan/"))[0] == 404
    assert get(base + genoa["url_path"].replace(genoa["hwid"], "00" * 64))[0] == 404
    assert get(base + genoa["url_path"].replace("/Genoa/", "/Bergamo/"))[0] == 404
    assert get(base + "/elsewhere")[0] == 404


def test_vcek_spl_parameters_required(kds):
    base, ctl = kds
    genoa = vcek_by_product(ctl.state(), "Genoa")
    path, _ = genoa["url_path"].split("?")
    assert get(base + path)[0] == 400
    assert get(base + path + "?blSPL=1&teeSPL=0&snpSPL=x&ucodeSPL=1")[0] == 400
    turin = base + "/vcek/v1/Turin/" + "ab" * 8
    assert get(turin + "?blSPL=1&teeSPL=0&snpSPL=1&ucodeSPL=1")[0] == 400  # fmcSPL missing
    assert get(turin + "?blSPL=1&teeSPL=0&snpSPL=1&ucodeSPL=1&fmcSPL=1")[0] == 404


def test_cert_chain_served(kds):
    base, ctl = kds
    status, _, body = get(base + "/vcek/v1/Genoa/cert_chain")
    assert status == 200
    certs = mock_kds.load_pem_certs(body)
    assert [mock_kds._cn(c.subject) for c in certs] == ["SEV-Genoa", "ARK-Genoa"]
    assert ctl.state()["products"]["Genoa"]["ask_serial"] == certs[0].serial_number


# --- R2 / AC2: fault injection ---------------------------------------------------------

def test_error_fault_switches_at_runtime(kds):
    base, ctl = kds
    url = base + vcek_by_product(ctl.state(), "Genoa")["url_path"]
    ctl.fault("vcek", "error")
    assert get(url)[0] == 503
    assert get(base + "/vcek/v1/Genoa/crl")[0] == 200  # other endpoints unaffected
    ctl.fault("vcek", "error", status=500)
    assert get(url)[0] == 500
    ctl.fault("vcek", "normal")
    assert get(url)[0] == 200


def test_count_limited_fault(kds):
    base, ctl = kds
    url = base + vcek_by_product(ctl.state(), "Genoa")["url_path"]
    ctl.fault("vcek", "error", count=2)
    assert [get(url)[0] for _ in range(3)] == [503, 503, 200]
    assert ctl.state()["faults"]["vcek"] == {"mode": "normal"}


def test_fault_on_all_endpoints(kds):
    base, ctl = kds
    ctl.fault("*", "error", status=502)
    assert get(base + "/vcek/v1/Genoa/crl")[0] == 502
    assert get(base + "/vcek/v1/Genoa/cert_chain")[0] == 502


def test_hang_fault_times_out_and_releases(kds):
    base, ctl = kds
    url = base + "/vcek/v1/Genoa/crl"
    ctl.fault("crl", "hang")
    t0 = time.monotonic()
    with pytest.raises((TimeoutError, OSError)):
        get(url, timeout=0.5)
    assert time.monotonic() - t0 < 3
    ctl.fault("crl", "normal")
    assert get(url)[0] == 200
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and ctl.state()["inflight"]["crl"]:
        time.sleep(0.05)
    # entries are logged on completion: the released hung request may come last
    hung = [e for e in ctl.requests("crl")["entries"] if e["fault"] == "hang"]
    assert len(hung) == 1 and hung[0]["status"] is None


def test_count_limited_hang(kds):
    base, ctl = kds
    url = base + "/vcek/v1/Genoa/crl"
    ctl.fault("crl", "hang", count=1, hang_max=5)
    t0 = time.monotonic()
    with pytest.raises((TimeoutError, OSError)):
        get(url, timeout=0.5)
    # it must really hang, not drop the connection: spending the count used to
    # reset the fault before the hang loop looked at it (7 ms, curl exit 52)
    assert time.monotonic() - t0 >= 0.4
    # the count is spent: the next request is served normally
    assert get(url)[0] == 200
    # the hung request is released by a fault-configuration change
    ctl.fault("crl", "normal")
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and ctl.state()["inflight"]["crl"]:
        time.sleep(0.05)
    entries = ctl.requests("crl")["entries"]
    hung = [e for e in entries if e["fault"] == "hang"]
    assert len(hung) == 1 and hung[0]["status"] is None
    assert any(e["status"] == 200 for e in entries)


# --- R3 / AC3: request log -----------------------------------------------------------------

def test_request_counts_include_zero(kds):
    base, ctl = kds
    assert ctl.state()["counts"] == {"vcek": 0, "cert_chain": 0, "crl": 0, "other": 0}
    url = vcek_by_product(ctl.state(), "Milan")["url_path"]
    get(base + url)
    get(base + url)
    get(base + "/vcek/v1/Milan/crl")
    state = ctl.state()
    assert state["counts"] == {"vcek": 2, "cert_chain": 0, "crl": 1, "other": 0}
    assert ctl.requests("vcek")["count"] == 2
    assert ctl.requests("cert_chain")["count"] == 0
    path = url.split("?")[0]
    log = ctl._call("GET", f"/_control/requests?path={path}")
    assert log["count"] == 2 and all(e["status"] == 200 for e in log["entries"])
    ctl.reset_log()
    assert ctl.state()["counts"]["vcek"] == 0


def test_control_requests_are_not_counted(kds):
    _, ctl = kds
    for _ in range(3):
        ctl.state()
    assert sum(ctl.state()["counts"].values()) == 0


def test_log_file(tmp_path):
    log = tmp_path / "kds.log"
    srv = mock_kds.start_in_thread(log_path=str(log))
    try:
        get(f"http://127.0.0.1:{srv.server_port}/vcek/v1/Genoa/crl")
    finally:
        srv.shutdown()
    entries = [json.loads(line) for line in log.read_text().splitlines()]
    assert entries[0]["endpoint"] == "crl" and entries[0]["crl_mode"] == "real"


# --- R4 / AC4: latency and concurrency ----------------------------------------------------

def test_delay_and_concurrent_inflight(kds):
    base, ctl = kds
    url = base + vcek_by_product(ctl.state(), "Genoa")["url_path"]
    ctl.delay("vcek", 0.5)
    results = []
    threads = [threading.Thread(target=lambda: results.append(get(url)[0])) for _ in range(5)]
    t0 = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert time.monotonic() - t0 >= 0.5
    assert results == [200] * 5
    state = ctl.state()
    assert state["max_inflight"]["vcek"] == 5
    assert state["inflight"]["vcek"] == 0
    assert all(e["duration"] >= 0.5 for e in ctl.requests("vcek")["entries"])


# --- R5 / AC5: CRL modes ------------------------------------------------------------------------

def test_crl_real_is_genuine_amd(kds):
    base, _ = kds
    status, _, body = get(base + "/vcek/v1/Genoa/crl")
    assert status == 200
    with open(os.path.join(mock_kds.DEFAULT_AMD_DIR, "Genoa", "crl.der"), "rb") as f:
        assert body == f.read()
    crl = x509.load_der_x509_crl(body)
    assert verifies(amd("Genoa").ark.public_key(), crl.signature, crl.tbs_certlist_bytes)


def test_real_crl_info_in_state(kds):
    _, ctl = kds
    info = ctl.state()["products"]["Genoa"]["real_crl"]
    assert 0x20001 in info["revoked_serials"]  # AMD revoked an old Genoa ASK
    assert info["next_update"] and isinstance(info["stale"], bool)


def test_crl_revoke_ask(kds, server):
    base, ctl = kds
    ctl.crl("revoke-ask")
    crl = x509.load_der_x509_crl(get(base + "/vcek/v1/Genoa/crl")[2])
    data = amd("Genoa")
    assert crl.issuer == data.ark.subject
    assert [r.serial_number for r in crl] == [data.ask.serial_number]
    assert not verifies(data.ark.public_key(), crl.signature, crl.tbs_certlist_bytes)
    assert signed_by_test_key(server, crl.signature, crl.tbs_certlist_bytes)


def test_crl_revoke_vcek_lists_serial_zero(kds, server):
    base, ctl = kds
    ctl.crl("revoke-vcek")
    body = get(base + "/vcek/v1/Milan/crl")[2]
    crl = x509.load_der_x509_crl(body)
    assert crl.issuer == amd("Milan").ark.subject
    assert [r.serial_number for r in crl] == [0]
    assert signed_by_test_key(server, crl.signature, crl.tbs_certlist_bytes)
    entry = ctl.requests("crl")["entries"][-1]
    assert entry["crl_mode"] == "revoke-vcek" and entry["crl_serials"] == [0]


def test_crl_serial_override_and_modes(kds):
    base, ctl = kds
    ctl.crl("foreign-signed", serials=["0x10", 0, 7])
    crl = x509.load_der_x509_crl(get(base + "/vcek/v1/Genoa/crl")[2])
    assert sorted(r.serial_number for r in crl) == [0, 7, 16]
    ctl.crl("empty")
    crl = x509.load_der_x509_crl(get(base + "/vcek/v1/Genoa/crl")[2])
    assert len(list(crl)) == 0
    ctl.crl("unavailable")
    assert get(base + "/vcek/v1/Genoa/crl")[0] == 503


def test_crl_mode_per_product(kds):
    base, ctl = kds
    ctl.crl("unavailable", product="Milan")
    assert get(base + "/vcek/v1/Milan/crl")[0] == 503
    assert get(base + "/vcek/v1/Genoa/crl")[0] == 200
    assert ctl.state()["crl_modes"]["Milan"] == {"mode": "unavailable"}


# --- R6 / AC6: foreign-ASK VCEK -------------------------------------------------------------

def test_foreign_ask_vcek(kds, server):
    base, ctl = kds
    state = ctl.state()
    genoa = [v for v in state["vceks"] if v["product"] == "Genoa"]
    target, other = genoa[0], genoa[1]
    genuine = x509.load_der_x509_certificate(get(base + target["url_path"])[2])
    ctl.vcek_variant("foreign-ask", key=target["key"])
    foreign_der = get(base + target["url_path"])[2]
    foreign = x509.load_der_x509_certificate(foreign_der)
    assert foreign_der != genuine.public_bytes(serialization.Encoding.DER)
    assert foreign.subject == genuine.subject and foreign.issuer == genuine.issuer
    assert foreign.serial_number == genuine.serial_number == 0
    assert foreign.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) == genuine.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    assert list(foreign.extensions) == list(genuine.extensions)
    ask = amd("Genoa").ask.public_key()
    assert verifies(ask, genuine.signature, genuine.tbs_certificate_bytes)
    assert not verifies(ask, foreign.signature, foreign.tbs_certificate_bytes)
    assert signed_by_test_key(server, foreign.signature, foreign.tbs_certificate_bytes)
    # other chips stay genuine; switch back
    other_cert = x509.load_der_x509_certificate(get(base + other["url_path"])[2])
    assert verifies(ask, other_cert.signature, other_cert.tbs_certificate_bytes)
    assert ctl.requests("vcek")["entries"][-2]["variant"] == "foreign-ask"
    ctl.vcek_variant("genuine", hwid=target["hwid"])
    assert get(base + target["url_path"])[2] == genuine.public_bytes(serialization.Encoding.DER)


# --- control API errors and reset ---------------------------------------------------------

def test_control_errors(kds):
    base, _ = kds
    assert post(base + "/_control/fault", b'{"endpoint": "vcek", "mode": "explode"}')[0] == 400
    assert post(base + "/_control/fault", b'{"endpoint": "nope", "mode": "error"}')[0] == 400
    assert post(base + "/_control/fault", b'{"endpoint": "vcek", "mode": "error", "status": 200}')[0] == 400
    assert post(base + "/_control/delay", b'{"endpoint": "vcek", "seconds": -1}')[0] == 400
    assert post(base + "/_control/crl", b'{"mode": "bogus"}')[0] == 400
    assert post(base + "/_control/crl", b'{"mode": "real", "product": "Naples"}')[0] == 400
    assert post(base + "/_control/vcek", b'{"hwid": "00", "variant": "foreign-ask"}')[0] == 400
    assert post(base + "/_control/vcek", b'{"variant": "foreign-ask"}')[0] == 400
    assert post(base + "/_control/fault", b"not json")[0] == 400
    assert post(base + "/_control/fault", b"[1]")[0] == 400
    assert post(base + "/_control/nothing", b"{}")[0] == 404
    assert get(base + "/_control/nothing")[0] == 404


def test_reset_restores_defaults(kds):
    base, ctl = kds
    ctl.fault("*", "error")
    ctl.delay("crl", 2)
    ctl.crl("unavailable")
    ctl.vcek_variant("foreign-ask", hwid=vcek_by_product(ctl.state(), "Milan")["hwid"])
    state = ctl.reset()
    assert all(f == {"mode": "normal"} for f in state["faults"].values())
    assert state["delays"] == {"vcek": 0.0, "cert_chain": 0.0, "crl": 0.0}
    assert state["crl_modes"] == {"*": {"mode": "real"}}
    assert state["vcek_variants"] == {}
    assert get(base + "/vcek/v1/Genoa/crl")[0] == 200


# --- AC7: HTTPS, self-contained ----------------------------------------------------------------

def test_https(tmp_path):
    tls = make_self_signed(str(tmp_path / "tls"))
    srv = mock_kds.start_in_thread(tls=tls)
    try:
        base = f"https://localhost:{srv.server_port}"
        ctl = mock_kds.MockKdsControl(base, cafile=tls[0])
        url = base + vcek_by_product(ctl.state(), "Genoa")["url_path"]
        status, _, body = get(url, context=ctl.ctx)
        assert status == 200 and x509.load_der_x509_certificate(body)
    finally:
        srv.shutdown()


def test_custom_base_path_and_vcek_file(tmp_path):
    path = os.path.join(mock_kds.DEFAULT_VCEK_DIR, "milan-baseline-pr1973.pem")
    srv = mock_kds.start_in_thread(vcek_paths=[path], base_path="/kds/vcek/v1/")
    try:
        ctl = mock_kds.MockKdsControl(f"http://127.0.0.1:{srv.server_port}")
        state = ctl.state()
        assert [v["product"] for v in state["vceks"]] == ["Milan"]
        assert state["vceks"][0]["url_path"].startswith("/kds/vcek/v1/Milan/")
        assert get(ctl.base_url + state["vceks"][0]["url_path"])[0] == 200
    finally:
        srv.shutdown()
