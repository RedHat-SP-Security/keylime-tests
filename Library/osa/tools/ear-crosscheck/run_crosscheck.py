#!/usr/bin/env python3
"""Run the ear 0.6.0 cross-check over a token-factory fixture set.

usage: run_crosscheck.py <fixtures-dir> <ear-crosscheck-binary>

For every fixture whose kid is in its JWKS (or JWKS after refresh), decode
the token with the ear crate and compare with what the crate is expected to
do. The crate verifies signature, algorithm and exp and runs
Ear::validate(); it does not know the relying-party nonce and does not gate
on ear_status, so C2/C3 tokens must decode fine (the relying party rejects
them on claims). Exit 0 when every fixture behaves as expected.
"""

import base64
import json
import os
import subprocess
import sys
import tempfile

# expected ear-crate outcome per verdict code of our validator
EXPECT_OK = {"accepted", "ear_status_contraindicated", "nonce_mismatch"}
EXPECT_REJECTED = {"expired", "bad_signature", "alg_denied", "alg_mismatch", "alg_none"}


def header(token):
    h = token.split(".")[0]
    return json.loads(base64.urlsafe_b64decode(h + "=" * (-len(h) % 4)))


def main():
    base, binary = sys.argv[1], sys.argv[2]
    with open(os.path.join(base, "fixtures.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    failures = 0
    for fx in manifest["fixtures"]:
        with open(os.path.join(base, fx["token"]), encoding="ascii") as f:
            token = f.read().strip()
        kid = header(token).get("kid")
        keys = []
        for rel in (fx["jwks"], fx.get("jwks_after_refresh")):
            if rel:
                with open(os.path.join(base, rel), encoding="utf-8") as f:
                    keys += json.load(f)["keys"]
        jwk = next((k for k in keys if k["kid"] == kid), None)
        code = fx["expected"]["code"]
        if jwk is None:
            print(f"SKIP {fx['id']:<28} kid not published (nothing to verify against)")
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as kf:
            json.dump(jwk, kf)
        try:
            res = subprocess.run([binary, os.path.join(base, fx["token"]), kf.name, jwk["alg"]],
                                 capture_output=True, text=True, check=False)
        finally:
            os.unlink(kf.name)
        ok_expected = code in EXPECT_OK
        good = (res.returncode == 0) == ok_expected
        failures += 0 if good else 1
        print(f"{'PASS' if good else 'FAIL'} {fx['id']:<28} ours={code:<27} ear: {res.stdout.strip() or res.stderr.strip()}")
    print("all fixtures as expected" if failures == 0 else f"{failures} unexpected results")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
