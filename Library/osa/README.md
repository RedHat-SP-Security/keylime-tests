# Library/osa — shared code for one-shot attestation (OSA) tests

Plain Python code shared by the `functional/OSA-*` tests. This is **not** a
beakerlib library (no `lib.sh`, no `rlImport`). tmt copies the whole
repository to the test machine, so a test reaches this directory by
relative path:

```bash
OSA_LIB="$(realpath ../../Library/osa)"
export PYTHONPATH="$OSA_LIB"
python3 -m osa.cli --help
```

Dependency: `jwcrypto >= 1.5.7` (the floor Keylime uses for JWT signing,
keylime/keylime#1979). `cryptography` comes with it. The unit suite also
needs `pytest`. When the RPMs are missing or too old, install from PyPI into
a virtualenv with `--system-site-packages` (see
`functional/OSA-mock-relying-party/test.sh`).

## Contents

| Module | Purpose |
| --- | --- |
| `osa/rp_validator.py` | Pure relying-party validator (no I/O): JWKS, nonce and clock are passed in. Implements TC-INT-001 C1–C8; every verdict carries its check ID (`TC-INT-001/Cn`). |
| `osa/jwks_client.py` | JWKS client: HTTPS without a client certificate, caching per `Cache-Control: max-age`, forced refresh with an optional rate limit, refresh hooks (for key-rotation tests, SECENGSP-13192). `StaticJwks` serves a file instead (air-gapped mode). |
| `osa/relying_party.py` | Validator + JWKS source; refreshes the JWKS once on an unknown `kid`. |
| `osa/token_factory.py` | Mints EAR tokens and labelled fixtures (`fixtures.json`) for every TC-INT-001 case. |
| `osa/stub_jwks.py` | Stub JWKS server (HTTP/HTTPS, file sequence for rotation, 404 and delay modes, request log). |
| `osa/v3_request.py` | TPM evidence collection and `POST /v3/verify/evidence` request building. Copied from `functional/one-shot-attestation-v3-endpoint/v3helper.py`; that test still has its own copy. |
| `osa/mock_kds.py` | Mock AMD KDS/CRL server for `snp_kds_url` (H-MOCK-KDS, SECENGSP-13188): canned VCEKs per (product, hwid, TCB), genuine `cert_chain`, CRL modes, 5xx/hang faults, delays, request log, in-flight counts, foreign-ASK VCEKs; runtime control API. Needs only `cryptography`: `python3 -m osa.mock_kds --help`. See "Mock KDS" below. |
| `fixtures/kds/` | VCEKs from recorded evidence and genuine AMD `cert_chain`/CRL copies, with provenance (`fixtures/kds/README.md`). |
| `osa/cli.py` | `python3 -m osa.cli validate / mint / run-fixtures / serve-jwks / serve-kds / collect / request`. |
| `tests/` | pytest unit suite: `python3 -m pytest -p no:cacheprovider Library/osa/tests` |
| `tools/ear-crosscheck/` | One-time check of minted tokens against the `ear` 0.6.0 Rust crate. Not run in CI. |

## Validation contract (rp_validator)

Checks run in this order. The signature is verified before any claim is
trusted.

| # | Check | Verdict code | TC-INT-001 |
| --- | --- | --- | --- |
| 1 | Compact JWS, protected header is JSON | `malformed` | — |
| 2 | Header `alg` is `none` (any case) | `alg_none` | C7 |
| 3 | Header `alg` is symmetric (`HS*`) | `alg_denied` | C6 |
| 4 | Header has a `kid` | `missing_kid` | — |
| 5 | `kid` is in the JWKS (one refresh on miss, see relying_party) | `unknown_kid` | C8 |
| 6 | The JWK has `alg`, is asymmetric (`EC`/`RSA`/`OKP`/`AKP`) and has `use` `sig` or no `use` | `jwk_unusable` | — |
| 7 | Header `alg` equals the JWK's `alg` (the JWK decides) | `alg_mismatch` | C6 |
| 8 | Signature verifies with the JWK, alg pinned | `bad_signature` | C5 |
| 9 | `exp` present, `now < exp + leeway` | `expired` / `missing_claim` | C4 |
| 10 | `nbf` (if present) `<= now + leeway` | `not_yet_valid` | — |
| 11 | Optional `iss` / `eat_profile` match | `issuer_mismatch` / `profile_mismatch` | — |
| 12 | `eat_nonce` (string or array) decodes as canonical unpadded base64url and equals the relying-party nonce as **bytes** | `nonce_mismatch` / `nonce_malformed` | C3 |
| 13 | `ear_status`: `affirming` accepted; `contraindicated` rejected; anything else rejected | `accepted` / `ear_status_contraindicated` / `ear_status_not_affirming` | C1 / C2 |

The relying-party nonce may be given in either base64 alphabet, padded or
not: KBS uses padded standard base64, RFC 9711 clients use unpadded
base64url. Keylime puts the canonical unpadded base64url form into
`eat_nonce`, so the comparison is done on the decoded bytes.

Not checked (possible extensions): `submods` contents (expected evidence
types and policies), consistency between submod and top-level status,
duplicate `jti` (replay).

## Token shape

The token shape follows the Keylime code, not the design document's
examples:

- header `{"alg", "typ": "JWT", "kid": RFC 7638 thumbprint}`, as in keylime#1979;
- claims as assembled by `keylime/claims/ear.py` in keylime#1986:
  draft-ietf-rats-ear-06 / ear 0.6.0 spellings, `eat_profile`
  `tag:ietf.org,2026:rats/ear#04`, `eat_nonce` canonical unpadded base64url,
  `ear_trustworthiness_vector` omitted in Phase 1.

If Keylime changes the shape (profile value, claim names, the OQ-035
runtime-data representation), update the constants in `token_factory.py`
and re-mint. The fixtures are generated at test time, not stored.

## ear 0.6.0 cross-check

```bash
cd Library/osa/tools/ear-crosscheck
cargo build --release                      # needs network for crates.io
PYTHONPATH=../.. python3 -m osa.cli mint --out-dir /tmp/fx --alg ES256
python3 run_crosscheck.py /tmp/fx target/release/ear-crosscheck
```

`Ear::from_jwt_jwk()` verifies the signature, the algorithm and `exp`, and
`Ear::validate()` checks the claim set. The crate does not know the
relying-party nonce and does not gate on `ear_status`, so the C2 and C3
tokens must decode. Last result (2026-12-03, ear 0.6.0, ES256 / EdDSA /
PS256): every accepted token decoded and validated. The expired, tampered,
HS256, `alg: none` and alg-mismatch tokens were rejected by the crate too.
The C8 unknown-kid token is skipped because there is no key to verify it
against.

## Mock KDS (mock_kds)

```bash
PYTHONPATH=Library/osa python3 -m osa.mock_kds --tls-self-signed /tmp/kds-tls \
    --port 0 --port-file /tmp/kds.port --log /tmp/kds.log
# verifier: snp_kds_url = https://localhost:<port>/vcek/v1/  (trust /tmp/kds-tls/cert.pem)
```

KDS endpoints follow the real service: `/vcek/v1/{product}/{hwid}?blSPL=&teeSPL=&snpSPL=&ucodeSPL=[&fmcSPL=]`,
`/vcek/v1/{product}/cert_chain`, `/vcek/v1/{product}/crl`. The control API
(`/_control/state`, `requests`, `reset`, `reset-log`, `fault`, `delay`,
`vcek`, `crl`) is documented in the module docstring; `MockKdsControl`
wraps it for Python tests.

| Control | Effect | Used by |
| --- | --- | --- |
| `fault` `error` / `hang`, optional `count` | 5xx, or no response until switched off (client timeout); `count` limits it to the next N requests | TC-SNP-005 C4/C5, TC-SNP-007 C2/C3 |
| `delay` | response latency per endpoint | TC-SNP-006 C3, TC-SNP-007 C8 |
| `state.counts`, `state.max_inflight`, `requests` | request counts (incl. 0), concurrency, log | TC-SNP-005 C1/C3/C7/C9/C10, TC-SNP-007 C4/C7 |
| `vcek` `foreign-ask` | same VCEK re-signed by a throwaway key | TC-SNP-005 C6 |
| `crl` `real` / `empty` / `revoke-vcek` / `revoke-ask` / `foreign-signed` / `unavailable` | CRL content per product | TC-SNP-007 |

Test-signed CRLs (`empty`, `revoke-*`, `foreign-signed`) carry the AMD ARK
issuer DN but are signed by a throwaway key. They only take effect in a
verifier whose CRL signature check the test bypasses (TC-SNP-007,
*[patched]* checks); unpatched, they must be rejected (TC-SNP-007/C9).

Every AMD VCEK has serial number 0, so `revoke-vcek` lists serial 0. That
matches any VCEK, not one chip; see `fixtures/kds/README.md`.
