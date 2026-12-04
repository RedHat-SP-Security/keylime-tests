"""Command line entry point: python3 -m osa.cli <command> (PYTHONPATH=Library/osa).

Commands:
  validate      validate one token -> verdict JSON (exit 0 accepted, 1 rejected, 2 error)
  mint          write labelled fixtures (tokens, JWKS, fixtures.json)
  run-fixtures  validate every fixture of a manifest, compare with the expected verdicts
  serve-jwks    stub JWKS server (see osa.stub_jwks)
  serve-kds     mock AMD KDS/CRL server (see osa.mock_kds)
  collect       collect TPM evidence via the keylime_oneshot_attestation script
  request       e2e: fresh nonce -> POST /v3/verify/evidence -> validate the returned token
                (needs a verifier with SECENGSP-12708/12709; not usable before)
"""

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from osa import rp_validator, stub_jwks, token_factory, v3_request
from osa.jwks_client import JwksClient, JwksError, StaticJwks
from osa.relying_party import RelyingParty

EXIT_ACCEPTED, EXIT_REJECTED, EXIT_ERROR = 0, 1, 2


class StaticSequence:
    """Static JWKS source: get() serves the first set, refresh() moves to the next one."""

    def __init__(self, paths: List[str]):
        self._sets = [StaticJwks.from_file(p).get() for p in paths]
        self._i = 0
        self.fetch_count = 1

    def get(self, force: bool = False) -> Dict[str, Any]:
        return self._sets[self._i]

    def refresh(self) -> Dict[str, Any]:
        self._i = min(self._i + 1, len(self._sets) - 1)
        self.fetch_count += 1
        return self._sets[self._i]


def _jwks_source(args: argparse.Namespace, clock) -> Any:
    if args.jwks.startswith(("http://", "https://")):
        return JwksClient(args.jwks, cafile=args.cacert, insecure=args.insecure, timeout=args.timeout,
                          clock=clock)
    return StaticSequence([args.jwks] + ([args.jwks_after_refresh] if args.jwks_after_refresh else []))


def _add_rp_args(p: argparse.ArgumentParser, jwks_required: bool = True, timeout: float = 10.0) -> None:
    p.add_argument("--jwks", required=jwks_required, help="JWKS file or URL")
    p.add_argument("--jwks-after-refresh", help="(file mode) JWKS served after an unknown-kid refresh")
    p.add_argument("--cacert", help="CA file for HTTPS JWKS / verifier")
    p.add_argument("--insecure", action="store_true", help="do not verify the server certificate")
    p.add_argument("--timeout", type=float, default=timeout)
    p.add_argument("--now", type=int, help="validate at this UNIX time instead of the system clock")
    p.add_argument("--leeway", type=int, default=0)
    p.add_argument("--expected-issuer")
    p.add_argument("--expected-profile")


def _rp(args: argparse.Namespace) -> RelyingParty:
    clock = (lambda: args.now) if args.now is not None else time.time
    return RelyingParty(_jwks_source(args, clock), clock=clock, leeway=args.leeway,
                        expected_issuer=args.expected_issuer, expected_profile=args.expected_profile)


def _emit(verdict: rp_validator.Verdict, rp: RelyingParty, extra: Optional[Dict[str, Any]] = None) -> int:
    out = verdict.to_dict()
    out["refreshed_on_unknown_kid"] = rp.refreshed_on_unknown_kid
    out["jwks_fetches"] = getattr(rp.jwks_source, "fetch_count", None)
    out.update(extra or {})
    print(json.dumps(out, sort_keys=True))
    return EXIT_ACCEPTED if verdict.accepted else EXIT_REJECTED


def cmd_validate(args: argparse.Namespace) -> int:
    token = sys.stdin.read() if args.token == "-" else open(args.token, encoding="ascii").read()
    rp = _rp(args)
    try:
        verdict = rp.validate(token.strip(), args.nonce)
    except JwksError as e:
        print(json.dumps({"accepted": False, "code": "jwks_error", "check": None, "reason": str(e)}))
        return EXIT_ERROR
    return _emit(verdict, rp)


def cmd_mint(args: argparse.Namespace) -> int:
    manifest = token_factory.mint_fixtures(args.out_dir, alg=args.alg, now=args.now)
    print(f"minted {len(manifest['fixtures'])} fixtures into {args.out_dir} (alg {args.alg})")
    return 0


def cmd_run_fixtures(args: argparse.Namespace) -> int:
    base = os.path.dirname(os.path.abspath(args.manifest))
    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)
    now = manifest["validate_at"]
    failed = 0
    for fx in manifest["fixtures"]:
        paths = [os.path.join(base, fx["jwks"])]
        if fx.get("jwks_after_refresh"):
            paths.append(os.path.join(base, fx["jwks_after_refresh"]))
        rp = RelyingParty(StaticSequence(paths), clock=lambda: now)
        with open(os.path.join(base, fx["token"]), encoding="ascii") as tf:
            verdict = rp.validate(tf.read().strip(), fx["nonce"])
        exp = fx["expected"]
        ok = verdict.code == exp["code"] and rp.refreshed_on_unknown_kid == exp["refresh"]
        failed += 0 if ok else 1
        print(f"{'PASS' if ok else 'FAIL'} {fx['check']:<15} {fx['id']:<28} got={verdict.code} "
              f"expected={exp['code']} refresh={rp.refreshed_on_unknown_kid}")
    print(f"{len(manifest['fixtures']) - failed}/{len(manifest['fixtures'])} fixtures as expected")
    return 0 if failed == 0 else 1


def cmd_collect(args: argparse.Namespace) -> int:
    data = v3_request.collect_tpm_evidence(
        args.oneshot_script, hash_alg=args.hash_alg, mb_log=args.mb_log,
        runtime_policy=args.runtime_policy, tpm_policy=args.tpm_policy, mb_policy=args.mb_policy)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return 0


def cmd_request(args: argparse.Namespace) -> int:
    with open(args.evidence, encoding="utf-8") as f:
        evidence = json.load(f)
    nonce = v3_request.new_request_nonce()
    body = v3_request.build_v3_request(evidence, nonce=nonce, evidence_id=args.evidence_id, policy=args.policy)
    accept = v3_request.EAT_JWT if args.accept == "eat-jwt" else v3_request.JSONAPI
    url = args.verifier.rstrip("/") + "/v3/verify/evidence"
    status, headers, raw = v3_request.post_v3_request(url, body, accept=accept, cafile=args.cacert,
                                                      insecure=args.insecure, timeout=args.timeout)
    token = v3_request.extract_token(status, headers, raw)
    if token is None:
        print(json.dumps({"accepted": False, "code": "no_token", "check": None, "http_status": status,
                          "reason": raw[:500].decode("utf-8", "replace")}))
        return EXIT_ERROR
    if not args.jwks:
        args.jwks = args.verifier.rstrip("/") + "/.well-known/jwks.json"
    rp = _rp(args)
    try:
        verdict = rp.validate(token, nonce)
    except JwksError as e:
        print(json.dumps({"accepted": False, "code": "jwks_error", "check": None, "reason": str(e)}))
        return EXIT_ERROR
    return _emit(verdict, rp, {"http_status": status, "nonce": nonce})


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "serve-jwks":
        return stub_jwks.main(argv[1:])
    if argv and argv[0] == "serve-kds":
        from osa import mock_kds  # pylint: disable=import-outside-toplevel
        return mock_kds.main(argv[1:])

    parser = argparse.ArgumentParser(prog="osa", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="validate one token")
    p.add_argument("--token", required=True, help="token file, or - for stdin")
    p.add_argument("--nonce", required=True, help="relying party nonce (base64/base64url)")
    _add_rp_args(p)
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("mint", help="mint labelled fixtures")
    p.add_argument("--out-dir", required=True)
    p.add_argument("--alg", default="ES256")
    p.add_argument("--now", type=int)
    p.set_defaults(func=cmd_mint)

    p = sub.add_parser("run-fixtures", help="validate all fixtures of a manifest")
    p.add_argument("--manifest", required=True)
    p.set_defaults(func=cmd_run_fixtures)

    sub.add_parser("serve-jwks", help="stub JWKS server (see --help of that command)")
    sub.add_parser("serve-kds", help="mock AMD KDS/CRL server (see --help of that command)")

    p = sub.add_parser("collect", help="collect TPM evidence")
    p.add_argument("--oneshot-script", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--hash-alg", default="sha256")
    p.add_argument("--mb-log")
    p.add_argument("--runtime-policy")
    p.add_argument("--tpm-policy")
    p.add_argument("--mb-policy")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("request", help="e2e: POST evidence to /v3/verify/evidence, validate the token")
    p.add_argument("--verifier", required=True, help="e.g. https://server:8881")
    p.add_argument("--evidence", required=True, help="evidence JSON from 'collect'")
    p.add_argument("--evidence-id", default="default")
    p.add_argument("--policy", default="tpm:inline")
    p.add_argument("--accept", choices=["jsonapi", "eat-jwt"], default="jsonapi")
    _add_rp_args(p, jwks_required=False, timeout=60.0)
    p.set_defaults(func=cmd_request)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
