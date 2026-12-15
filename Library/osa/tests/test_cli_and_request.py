"""CLI commands and the e2e `request` mode against an in-process mock v3 verifier."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from osa import cli, stub_jwks, token_factory, v3_request


def test_mint_and_run_fixtures(tmp_path, capsys):
    assert cli.main(["mint", "--out-dir", str(tmp_path)]) == 0
    assert cli.main(["run-fixtures", "--manifest", str(tmp_path / "fixtures.json")]) == 0
    out = capsys.readouterr().out
    assert "12/12 fixtures as expected" in out


def _fixture(minted, fid):
    base, manifest = minted
    fx = next(f for f in manifest["fixtures"] if f["id"] == fid)
    return base, manifest, fx


@pytest.mark.parametrize("fid,rc,code", [
    ("C1-valid-affirming", 0, "accepted"),
    ("C2-contraindicated", 1, "ear_status_contraindicated"),
    ("C7-alg-none", 1, "alg_none"),
])
def test_validate_file_mode(minted, capsys, fid, rc, code):
    base, manifest, fx = _fixture(minted, fid)
    argv = ["validate", "--token", os.path.join(base, fx["token"]), "--nonce", fx["nonce"],
            "--jwks", os.path.join(base, fx["jwks"]), "--now", str(manifest["validate_at"])]
    assert cli.main(argv) == rc
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == code and out["check"] == fx["check"]


def test_validate_url_mode_with_refresh(minted, capsys):
    base, manifest, fx = _fixture(minted, "C8-kid-after-refresh")
    server = stub_jwks.start_in_thread([os.path.join(base, fx["jwks"]), os.path.join(base, fx["jwks_after_refresh"])])
    url = f"http://127.0.0.1:{server.server_port}{stub_jwks.JWKS_PATH}"
    argv = ["validate", "--token", os.path.join(base, fx["token"]), "--nonce", fx["nonce"], "--jwks", url,
            "--now", str(manifest["validate_at"])]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["refreshed_on_unknown_kid"] is True and out["jwks_fetches"] == 2
    server.shutdown()


def test_validate_jwks_error(minted, capsys):
    base, _, fx = _fixture(minted, "C1-valid-affirming")
    argv = ["validate", "--token", os.path.join(base, fx["token"]), "--nonce", fx["nonce"],
            "--jwks", "http://127.0.0.1:9/.well-known/jwks.json", "--timeout", "1"]
    assert cli.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["code"] == "jwks_error"


def test_build_v3_request_shape():
    body = v3_request.build_v3_request({"quote": "q"}, nonce="abc", evidence_id="node-1")
    a = body["data"]["attributes"]
    assert body["data"]["type"] == "evidence-verification"
    assert a["evidences"] == [{"id": "node-1", "type": "tpm", "data": {"quote": "q"}}]
    assert a["evaluations"] == [{"evidence": "node-1", "policy": "tpm:inline"}]
    broken = v3_request.build_v3_request({}, drop=["nonce"], empty=["evaluations"])
    assert "nonce" not in broken["data"]["attributes"] and broken["data"]["attributes"]["evaluations"] == []


class MockVerifier(ThreadingHTTPServer):
    """Minimal v3 verifier per design rev 0.11: signs EAR tokens with a factory key, serves JWKS."""

    def __init__(self, status="affirming"):
        super().__init__(("127.0.0.1", 0), _MockHandler)
        self.key = token_factory.generate_key()
        self.status = status
        self.last_request = None


class _MockHandler(BaseHTTPRequestHandler):
    server: MockVerifier

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Vary", "Accept")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # pylint: disable=invalid-name
        self._send(200, json.dumps(token_factory.jwks_of(self.server.key)).encode(), "application/jwk-set+json")

    def do_POST(self):  # pylint: disable=invalid-name
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.last_request = body
        a = body["data"]["attributes"]
        token = token_factory.sign(token_factory.ear_claims(a["nonce"], status=self.server.status,
                                                            evidence_id=a["evidences"][0]["id"]), self.server.key)
        if self.headers.get("Accept", "").startswith("application/eat+jwt"):
            self._send(200, token.encode(), v3_request.EAT_JWT)
            return
        doc = {"data": {"type": "evidence-verification-result",
                        "attributes": {"results": [], "attestation_result": token}}}
        self._send(200, json.dumps(doc).encode(), v3_request.JSONAPI)


@pytest.mark.parametrize("accept,status,rc,code", [
    ("jsonapi", "affirming", 0, "accepted"),
    ("eat-jwt", "affirming", 0, "accepted"),
    ("jsonapi", "contraindicated", 1, "ear_status_contraindicated"),
])
def test_request_mode_against_mock_verifier(tmp_path, capsys, accept, status, rc, code):
    server = MockVerifier(status)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ev = tmp_path / "evidence.json"
    ev.write_text(json.dumps({"quote": "rAAAA", "nonce": "n"}))
    argv = ["request", "--verifier", f"http://127.0.0.1:{server.server_port}", "--evidence", str(ev),
            "--accept", accept]
    assert cli.main(argv) == rc
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == code and out["http_status"] == 200
    assert server.last_request["data"]["attributes"]["nonce"] == out["nonce"]
    server.shutdown()


def test_request_mode_without_token(tmp_path, capsys):
    class NotFound(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):  # pylint: disable=invalid-name
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), NotFound)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ev = tmp_path / "evidence.json"
    ev.write_text("{}")
    assert cli.main(["request", "--verifier", f"http://127.0.0.1:{server.server_port}", "--evidence", str(ev)]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["code"] == "no_token" and out["http_status"] == 404
    server.shutdown()
