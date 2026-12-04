#!/bin/bash
# vim: dict+=/usr/share/beakerlib/dictionary.vim cpt=.,w,b,u,t,i,k
. /usr/share/beakerlib/beakerlib.sh || exit 1

# Mock relying-party harness (SECENGSP-13187, harness H-MOCK-RP).
# Exercises the relying-party validation contract of TC-INT-001 (C1-C8)
# against self-minted EAR tokens and a stub JWKS server. No Keylime
# service is needed. Assertion messages reference TC-INT-001/Cn.

OSA_LIB="$(realpath ../../Library/osa)"
JWCRYPTO_MIN="1.5.7"

# start_stub NAME JWKS_FILE [JWKS_FILE...] [-- EXTRA ARGS]
#   starts the stub JWKS server over HTTPS (self-signed, CA in $TmpDir/tls/cert.pem),
#   sets STUB_PID and STUB_URL; request log in $TmpDir/NAME.log
start_stub() {
    local name=$1; shift
    local args=()
    while [ $# -gt 0 ] && [ "$1" != "--" ]; do args+=(--jwks "$1"); shift; done
    [ "$1" == "--" ] && shift
    rm -f "$TmpDir/$name.port" "$TmpDir/$name.log"
    $PY -m osa.cli serve-jwks "${args[@]}" "$@" --tls-self-signed "$TmpDir/tls" \
        --port 0 --port-file "$TmpDir/$name.port" --log "$TmpDir/$name.log" > "$TmpDir/$name.out" 2>&1 &
    STUB_PID=$!
    local i
    for i in $(seq 50); do [ -s "$TmpDir/$name.port" ] && break; sleep 0.1; done
    if [ ! -s "$TmpDir/$name.port" ]; then
        rlLogError "stub JWKS $name did not start; output:"
        rlLog "$(cat "$TmpDir/$name.out" 2>/dev/null)"
        rlFail "stub JWKS $name failed to start (no port file)"
        STUB_PID=""
        STUB_URL=""
        return 1
    fi
    STUB_URL="https://localhost:$(cat "$TmpDir/$name.port")/.well-known/jwks.json"
    rlLog "stub JWKS $name: pid $STUB_PID, $STUB_URL"
}

stop_stub() {
    [ -n "$STUB_PID" ] && kill "$STUB_PID" 2>/dev/null && wait "$STUB_PID" 2>/dev/null
    STUB_PID=""
}

# json_get FILE KEY  -> value of a top-level key of a one-line JSON object
json_get() {
    $PY -c 'import json,sys; v=json.load(open(sys.argv[1]))[sys.argv[2]]; print(json.dumps(v) if not isinstance(v,str) else v)' "$1" "$2"
}

rlJournalStart

    rlPhaseStartSetup "Prepare Python environment"
        rlRun "TmpDir=\$(mktemp -d)"
        rlAssertExists "$OSA_LIB/osa/rp_validator.py"
        PY=python3
        if python3 - "$JWCRYPTO_MIN" 2>/dev/null <<'EOF'
import sys
from importlib.metadata import version
import pytest  # noqa: F401
def v(s): return tuple(int(x) for x in s.split(".")[:3] if x.isdigit())
sys.exit(0 if v(version("jwcrypto")) >= v(sys.argv[1]) else 1)
EOF
        then
            rlLog "Using system python3 (jwcrypto >= $JWCRYPTO_MIN and pytest available)"
        else
            # keep the system site-packages untouched: install into a venv
            rlRun "python3 -m venv --system-site-packages $TmpDir/venv" 0 "Create virtualenv"
            rlRun "$TmpDir/venv/bin/pip install 'jwcrypto>=$JWCRYPTO_MIN' pytest" 0 "Install jwcrypto and pytest from PyPI"
            PY="$TmpDir/venv/bin/python3"
        fi
        rlRun "$PY -c 'import jwcrypto, cryptography; from importlib.metadata import version; print(\"jwcrypto\", version(\"jwcrypto\"))'"
        export PYTHONPATH="$OSA_LIB"
    rlPhaseEnd

    rlPhaseStartTest "Unit suite of the shared OSA library"
        rlRun "$PY -m pytest -p no:cacheprovider -v $OSA_LIB/tests" 0 "pytest Library/osa/tests"
    rlPhaseEnd

    rlPhaseStartTest "Mint TC-INT-001 fixtures"
        rlRun "$PY -m osa.cli mint --out-dir $TmpDir/fx" 0 "Mint labelled tokens"
        rlAssertExists "$TmpDir/fx/fixtures.json"
        VALIDATE_AT=$(json_get "$TmpDir/fx/fixtures.json" validate_at)
        C1_NONCE=$($PY -c 'import json,sys; print(next(f["nonce"] for f in json.load(open(sys.argv[1]))["fixtures"] if f["id"] == "C1-valid-affirming"))' "$TmpDir/fx/fixtures.json")
        # cross-check: the pure validator agrees with every label (file JWKS)
        rlRun "$PY -m osa.cli run-fixtures --manifest $TmpDir/fx/fixtures.json" 0 "All fixtures yield their expected verdict"
    rlPhaseEnd

    rlPhaseStartTest "TC-INT-001 C1-C8 via the stub JWKS server over HTTPS"
        # one line per fixture: id check token nonce jwks jwks_after_refresh code refresh
        $PY - "$TmpDir/fx/fixtures.json" > "$TmpDir/fixtures.tsv" <<'EOF'
import json, sys
m = json.load(open(sys.argv[1]))
for f in m["fixtures"]:
    e = f["expected"]
    print("\t".join([f["id"], f["check"], f["token"], f["nonce"], f["jwks"],
                     f.get("jwks_after_refresh", "-"), e["code"], str(e["refresh"]).lower()]))
EOF
        while IFS=$'\t' read -r fid check token nonce jwks after code refresh; do
            files=("$TmpDir/fx/$jwks")
            [ "$after" != "-" ] && files+=("$TmpDir/fx/$after")
            start_stub "$fid" "${files[@]}"
            rlRun -s "$PY -m osa.cli validate --token $TmpDir/fx/$token --nonce '$nonce' \
                --jwks $STUB_URL --cacert $TmpDir/tls/cert.pem --now $VALIDATE_AT" 0-1 "$check: validate $fid"
            tail -1 "$rlRun_LOG" > "$TmpDir/$fid.verdict"
            rlAssertEquals "$check: $fid -> $code" "$(json_get "$TmpDir/$fid.verdict" code)" "$code"
            if [ "$code" == "accepted" ]; then
                rlAssertEquals "$fid: accepted maps to TC-INT-001/C1" "$(json_get "$TmpDir/$fid.verdict" check)" "TC-INT-001/C1"
            else
                rlAssertEquals "$fid: verdict names $check" "$(json_get "$TmpDir/$fid.verdict" check)" "$check"
            fi
            rlAssertEquals "$check: $fid unknown-kid refresh = $refresh" \
                "$(json_get "$TmpDir/$fid.verdict" refreshed_on_unknown_kid)" "$refresh"
            expected_fetches=1; [ "$refresh" == "true" ] && expected_fetches=2
            rlAssertEquals "$check: $fid JWKS requests seen by the stub" "$(wc -l < "$TmpDir/$fid.log")" "$expected_fetches"
            stop_stub
        done < "$TmpDir/fixtures.tsv"
    rlPhaseEnd

    rlPhaseStartTest "Stub JWKS server headers (design: JWKS Endpoint)"
        start_stub headers "$TmpDir/fx/jwks/main.json"
        rlRun "curl -sS --cacert $TmpDir/tls/cert.pem -D $TmpDir/headers.txt -o $TmpDir/body.json $STUB_URL"
        rlAssertGrep "^content-type: application/jwk-set+json" "$TmpDir/headers.txt" -i
        rlAssertGrep "^cache-control: max-age=300, public" "$TmpDir/headers.txt" -i
        rlAssertGrep "^access-control-allow-origin: \*" "$TmpDir/headers.txt" -i
        rlRun "$PY -c 'import json,sys; k=json.load(open(sys.argv[1]))[\"keys\"]; assert k and all(\"d\" not in x for x in k)' $TmpDir/body.json" \
            0 "JWKS has keys and no private material"
        stop_stub
    rlPhaseEnd

    rlPhaseStartTest "Relying party fails closed when the JWKS is unavailable"
        start_stub nf "$TmpDir/fx/jwks/main.json" -- --mode 404
        rlRun -s "$PY -m osa.cli validate --token $TmpDir/fx/tokens/C1-valid-affirming.jwt --nonce '$C1_NONCE' \
            --jwks $STUB_URL --cacert $TmpDir/tls/cert.pem --now $VALIDATE_AT" 2 "JWKS HTTP 404 -> error, token not accepted"
        rlAssertGrep '"code": "jwks_error"' "$rlRun_LOG"
        stop_stub
        start_stub slow "$TmpDir/fx/jwks/main.json" -- --mode delay --delay 5
        rlRun -s "$PY -m osa.cli validate --token $TmpDir/fx/tokens/C1-valid-affirming.jwt --nonce '$C1_NONCE' \
            --jwks $STUB_URL --cacert $TmpDir/tls/cert.pem --timeout 1 --now $VALIDATE_AT" 2 "JWKS slower than timeout -> error"
        rlAssertGrep '"code": "jwks_error"' "$rlRun_LOG"
        stop_stub
        start_stub untrusted "$TmpDir/fx/jwks/main.json"
        rlRun -s "$PY -m osa.cli validate --token $TmpDir/fx/tokens/C1-valid-affirming.jwt --nonce '$C1_NONCE' \
            --jwks $STUB_URL --now $VALIDATE_AT" 2 "JWKS server certificate not trusted -> error"
        rlAssertGrep '"code": "jwks_error"' "$rlRun_LOG"
        stop_stub
    rlPhaseEnd

    rlPhaseStartCleanup "Cleanup"
        stop_stub
        rlRun "rm -rf $TmpDir"
    rlPhaseEnd

rlJournalEnd
