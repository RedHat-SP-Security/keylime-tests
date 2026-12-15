# Mock KDS fixtures (H-MOCK-KDS, SECENGSP-13188)

All files are public certificates and CRLs; no private keys.

## `vcek/` — VCEK certificates served by `osa/mock_kds.py`

The mock reads the lookup key (product, hwid, TCB SPLs) from each VCEK's AMD
extensions, so more recorded `vcek.pem` files can be dropped in.

| File | Product | Origin | SHA-256 |
| --- | --- | --- | --- |
| `genoa-az-DC2ads_v5-westeurope-20261123.pem` | Genoa | Azure Standard_DC2ads_v5 capture (az-snp-vtpm v2), keylime-feature-design `testing/fixtures/az-snp-vtpm/genoa/v2-Standard_DC2ads_v5-westeurope-20261123/vcek.pem` | `a20dd72c89d36903bfc36acc6186f0aba224ef9f677a6e58d2d205f4c1b0e7c3` |
| `genoa-baseline-pr1973.pem` | Genoa | keylime/keylime#1973 fixtures (origin metadata incomplete), keylime-feature-design `testing/fixtures/baseline-pr1973/vcek-genoa.pem` | `d1d0050a7dde712e22d8d1fc5be85698beebb1cac9e320641d82afb2eeb076cd` |
| `milan-baseline-pr1973.pem` | Milan | keylime/keylime#1973 fixtures, keylime-feature-design `testing/fixtures/baseline-pr1973/vcek.pem` (first certificate only; the source bundles the Milan ASK and ARK, source SHA-256 `757811b4…a413a5`) | `48a173f3a58cd868bf7b4d7359ee98c8af3c92bc703af0581a4006c761745daa` |

## `amd/<product>/` — genuine AMD KDS material

`cert_chain.pem` (ASK + ARK) and `crl.der`, downloaded 2026-12-04 from
`https://kdsintf.amd.com/vcek/v1/<product>/{cert_chain,crl}`.

| Product | CRL lastUpdate | CRL nextUpdate | Revoked | ASK serial |
| --- | --- | --- | --- | --- |
| Milan | 2026-11-24 | **2027-01-09** | none | `0x10001` |
| Genoa | 2026-11-24 | **2027-01-09** | `0x020001` (an older Genoa ASK) | `0x20002` |
| Turin | 2026-11-24 | **2027-01-09** | none | — |

The stored CRLs pass their `nextUpdate` on 2027-01-09. A verifier that
enforces `nextUpdate` will then treat the `real` CRL mode as stale
(feature-design OQ-037). `/_control/state` reports `real_crl.stale`. Refresh
with (network required):

```bash
PYTHONPATH=Library/osa python3 -m osa.mock_kds --fetch-amd Library/osa/fixtures/kds/amd
```

## Facts that matter for the CRL tests

- Every AMD VCEK has **serial number 0** (all three fixtures do). A CRL
  entry for serial 0 therefore matches any VCEK, not one chip. RFC 5280
  forbids non-positive serials; `cryptography` loads them with a deprecation
  warning ("will cause an exception in a future release") and refuses to
  build them, so the mock patches serial 0 in after building and re-signs.
- The AMD CRL is issued by the **ARK**, so under RFC 5280 it covers only
  certificates the ARK issued (the ASK). VCEKs are issued by the ASK.
