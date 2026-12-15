#!/bin/bash
# vim: dict+=/usr/share/beakerlib/dictionary.vim cpt=.,w,b,u,t,i,k
. /usr/share/beakerlib/beakerlib.sh || exit 1

# Mock AMD KDS/CRL harness (SECENGSP-13188, harness H-MOCK-KDS).
# Validates the harness standalone with curl and openssl (acceptance
# criteria AC1-AC7 of SECENGSP-13188). No Keylime service is needed.

OSA_LIB="$(realpath ../../Library/osa)"
JWCRYPTO_MIN="1.5.7"

# start_kds NAME [EXTRA ARGS]  -> KDS_PID, KDS_URL (base, no trailing slash)
#   HTTPS with a self-signed CA in $TmpDir/tls/cert.pem unless --http is given
start_kds() {
    local name=$1; shift
    local tls=(--tls-self-signed "$TmpDir/tls") scheme=https
    if [ "$1" == "--http" ]; then tls=(); scheme=http; shift; fi
    rm -f "$TmpDir/$name.port"
    $PY -m osa.mock_kds "${tls[@]}" --port 0 --port-file "$TmpDir/$name.port" \
        --log "$TmpDir/$name.log" "$@" > "$TmpDir/$name.out" 2>&1 &
    KDS_PID=$!
    local i
    for i in $(seq 50); do [ -s "$TmpDir/$name.port" ] && break; sleep 0.1; done
    KDS_URL="$scheme://localhost:$(cat "$TmpDir/$name.port")"
    rlLog "mock KDS $name: pid $KDS_PID, $KDS_URL"
}

stop_kds() {
    [ -n "$KDS_PID" ] && kill "$KDS_PID" 2>/dev/null && wait "$KDS_PID" 2>/dev/null
    KDS_PID=""
}

CURL() { curl -sS --cacert "$TmpDir/tls/cert.pem" "$@"; }

# ctl PATH JSON  -> POST to the control API, fail on non-200
ctl() { CURL -f -o /dev/null -X POST -H 'Content-Type: application/json' -d "$2" "$KDS_URL/_control/$1"; }

# state EXPR  -> python expression evaluated on the state dict `s`
state() {
    CURL "$KDS_URL/_control/state" | $PY -c 'import json,sys; s=json.load(sys.stdin); v=eval(sys.argv[1]); print(v if isinstance(v,str) else json.dumps(v))' "$1"
}

# http_code URL [CURL ARGS]  -> HTTP status code only
http_code() { local u=$1; shift; CURL -o /dev/null -w '%{http_code}' "$@" "$u"; }

rlJournalStart

    rlPhaseStartSetup "Prepare Python environment and start the mock KDS"
        rlRun "TmpDir=\$(mktemp -d)"
        rlAssertExists "$OSA_LIB/osa/mock_kds.py"
        PY=python3
        # the harness needs only cryptography; the shared unit suite's conftest also imports jwcrypto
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
            rlRun "python3 -m venv --system-site-packages $TmpDir/venv" 0 "Create virtualenv"
            rlRun "$TmpDir/venv/bin/pip install 'jwcrypto>=$JWCRYPTO_MIN' pytest" 0 "Install jwcrypto and pytest from PyPI"
            PY="$TmpDir/venv/bin/python3"
        fi
        export PYTHONPATH="$OSA_LIB"
        FX="$OSA_LIB/fixtures/kds"
        start_kds main
        rlRun "CURL -f $KDS_URL/_control/state -o $TmpDir/state.json" 0 "Mock KDS is up (HTTPS)"
        rlAssertEquals "Three fixture VCEKs loaded" "$(state 'len(s["vceks"])')" "3"
        GENOA_PATH=$(state 'next(v["url_path"] for v in s["vceks"] if v["file"].startswith("genoa-az"))')
        GENOA_KEY=$(state 'next(v["key"] for v in s["vceks"] if v["file"].startswith("genoa-az"))')
        GENOA_HWID=$(state 'next(v["hwid"] for v in s["vceks"] if v["file"].startswith("genoa-az"))')
        OTHER_GENOA_PATH=$(state 'next(v["url_path"] for v in s["vceks"] if v["file"].startswith("genoa-baseline"))')
        rlRun "CURL -f -o $TmpDir/genoa-chain.pem $KDS_URL/vcek/v1/Genoa/cert_chain" 0 "Fetch the genuine Genoa ASK+ARK"
        KDS_PID_MAIN=$KDS_PID
    rlPhaseEnd

    rlPhaseStartTest "Unit suite of the mock KDS"
        rlRun "$PY -m pytest -p no:cacheprovider -v $OSA_LIB/tests/test_mock_kds.py" 0 "pytest test_mock_kds.py"
    rlPhaseEnd

    rlPhaseStartTest "AC1: canned VCEK (DER) per product, hwid and TCB"
        for f in "$FX"/vcek/*.pem; do
            name=$(basename "$f")
            path=$(state "next(v['url_path'] for v in s['vceks'] if v['file'] == '$name')")
            rlRun "CURL -f -D $TmpDir/h.txt -o $TmpDir/got.der '$KDS_URL$path'" 0 "GET VCEK of $name"
            rlAssertGrep "^content-type: application/octet-stream" "$TmpDir/h.txt" -i
            rlRun "openssl x509 -in $f -outform DER -out $TmpDir/want.der"
            rlRun "cmp $TmpDir/want.der $TmpDir/got.der" 0 "$name: served DER equals the fixture"
        done
        rlRun "CURL -f -o $TmpDir/genoa.der '$KDS_URL$GENOA_PATH'"
        rlRun "openssl x509 -inform DER -in $TmpDir/genoa.der -out $TmpDir/genoa.pem"
        rlRun "openssl verify -CAfile $TmpDir/genoa-chain.pem $TmpDir/genoa.pem" 0 "Genuine VCEK chains to the AMD Genoa ARK/ASK"
        # replace the snpSPL value (sed keeps the following &ucodeSPL=... intact;
        # bash ${VAR/snpSPL=/snpSPL=9} would only prefix the old value)
        WRONG_TCB_URL=$(echo "$GENOA_PATH" | sed 's/snpSPL=[0-9]\+/snpSPL=9/')
        rlAssertEquals "Wrong TCB -> 404" "$(http_code "$KDS_URL$WRONG_TCB_URL")" "404"
        rlAssertEquals "Unknown hwid -> 404" "$(http_code "$KDS_URL${GENOA_PATH/$GENOA_HWID/$(printf '0%.0s' {1..128})}")" "404"
        rlAssertEquals "Missing SPL parameters -> 400" "$(http_code "$KDS_URL${GENOA_PATH%%\?*}")" "400"
        rlAssertEquals "Turin without fmcSPL -> 400" \
            "$(http_code "$KDS_URL/vcek/v1/Turin/abababababababab?blSPL=1&teeSPL=0&snpSPL=1&ucodeSPL=1")" "400"
    rlPhaseEnd

    rlPhaseStartTest "AC2: faults switch on and off at runtime"
        rlRun "ctl fault '{\"endpoint\": \"vcek\", \"mode\": \"error\"}'" 0 "Switch VCEK endpoint to HTTP 503"
        rlAssertEquals "VCEK -> 503" "$(http_code "$KDS_URL$GENOA_PATH")" "503"
        rlAssertEquals "CRL endpoint unaffected" "$(http_code "$KDS_URL/vcek/v1/Genoa/crl")" "200"
        rlRun "ctl fault '{\"endpoint\": \"vcek\", \"mode\": \"normal\"}'" 0 "Switch the fault off"
        rlAssertEquals "VCEK -> 200 again" "$(http_code "$KDS_URL$GENOA_PATH")" "200"
        rlRun "ctl fault '{\"endpoint\": \"vcek\", \"mode\": \"error\", \"status\": 500, \"count\": 2}'" 0 "Two HTTP 500, then normal"
        codes="$(http_code "$KDS_URL$GENOA_PATH") $(http_code "$KDS_URL$GENOA_PATH") $(http_code "$KDS_URL$GENOA_PATH")"
        rlAssertEquals "Count-limited fault" "$codes" "500 500 200"
        rlRun "ctl fault '{\"endpoint\": \"vcek\", \"mode\": \"hang\"}'" 0 "Switch VCEK endpoint to hang"
        rlRun "CURL --max-time 2 -o /dev/null '$KDS_URL$GENOA_PATH'" 28 "Hanging endpoint -> client timeout"
        rlRun "ctl fault '{\"endpoint\": \"vcek\", \"mode\": \"normal\"}'" 0 "Release the hang"
        rlAssertEquals "VCEK -> 200 after release" "$(http_code "$KDS_URL$GENOA_PATH")" "200"
        rlRun "kill -0 $KDS_PID_MAIN" 0 "Same server process throughout (no restart)"
    rlPhaseEnd

    rlPhaseStartTest "AC3: request log with per-endpoint counts including zero"
        rlRun "ctl reset-log '{}'"
        rlAssertEquals "All counts zero" "$(state 's["counts"]')" '{"cert_chain": 0, "crl": 0, "other": 0, "vcek": 0}'
        CURL -o /dev/null "$KDS_URL$GENOA_PATH"; CURL -o /dev/null "$KDS_URL$GENOA_PATH"
        CURL -o /dev/null "$KDS_URL/vcek/v1/Genoa/crl"
        rlAssertEquals "Counts after 2 VCEK + 1 CRL" "$(state 's["counts"]')" '{"cert_chain": 0, "crl": 1, "other": 0, "vcek": 2}'
        rlRun -s "CURL '$KDS_URL/_control/requests?path=${GENOA_PATH%%\?*}'"
        rlAssertGrep '"count": 2' "$rlRun_LOG"
        rlAssertGrep "$GENOA_HWID" "$TmpDir/main.log"
    rlPhaseEnd

    rlPhaseStartTest "AC4: latency injection and concurrent in-flight connections"
        rlRun "ctl reset-log '{}'"
        rlRun "ctl delay '{\"endpoint\": \"vcek\", \"seconds\": 1}'" 0 "VCEK responses delayed by 1 s"
        start=$(date +%s%N)
        pids=()
        for i in 1 2 3 4 5; do CURL -o /dev/null "$KDS_URL$GENOA_PATH" & pids+=($!); done
        wait "${pids[@]}"
        elapsed_ms=$(( ($(date +%s%N) - start) / 1000000 ))
        rlRun "[ $elapsed_ms -ge 1000 ]" 0 "Responses took at least the delay (${elapsed_ms} ms)"
        rlAssertEquals "Five concurrent VCEK connections recorded" "$(state 's["max_inflight"]["vcek"]')" "5"
        rlAssertEquals "No connection left in flight" "$(state 's["inflight"]["vcek"]')" "0"
        rlRun "ctl delay '{\"endpoint\": \"vcek\", \"seconds\": 0}'"
    rlPhaseEnd

    rlPhaseStartTest "AC5: CRL modes"
        # real: the genuine AMD CRL, verifiable with the ARK
        rlRun "CURL -f -o $TmpDir/real.crl $KDS_URL/vcek/v1/Genoa/crl"
        rlRun "cmp $FX/amd/Genoa/crl.der $TmpDir/real.crl" 0 "real: genuine AMD CRL copy"
        rlRun -s "openssl crl -inform DER -in $TmpDir/real.crl -CAfile $TmpDir/genoa-chain.pem -noout" 0 "real: signed by the AMD ARK"
        rlAssertGrep "verify OK" "$rlRun_LOG"
        if [ "$(state 's["products"]["Genoa"]["real_crl"]["stale"]')" == "true" ]; then
            rlLogWarning "Stored AMD CRL is past nextUpdate; refresh with: python3 -m osa.mock_kds --fetch-amd $FX/amd"
        fi
        ASK_SERIAL=$(state 's["products"]["Genoa"]["ask_serial"]')
        # revoke-ask: test-signed, issuer = ARK, lists the ASK serial
        rlRun "ctl crl '{\"mode\": \"revoke-ask\"}'"
        rlRun "CURL -f -o $TmpDir/ask.crl $KDS_URL/vcek/v1/Genoa/crl"
        rlRun -s "openssl crl -inform DER -in $TmpDir/ask.crl -noout -text"
        rlAssertGrep "Issuer: .*CN=ARK-Genoa" "$rlRun_LOG"
        rlAssertGrep "Serial Number: $(printf '%06X' "$ASK_SERIAL")" "$rlRun_LOG"
        rlRun "openssl crl -inform DER -in $TmpDir/ask.crl -CAfile $TmpDir/genoa-chain.pem -noout" 1 "revoke-ask: not signed by the AMD ARK"
        # revoke-vcek: lists serial 0, the serial of every AMD VCEK
        rlRun "ctl crl '{\"mode\": \"revoke-vcek\"}'"
        rlRun -s "CURL -f $KDS_URL/vcek/v1/Genoa/crl | openssl crl -inform DER -noout -text"
        rlAssertGrep "Serial Number: 00" "$rlRun_LOG"
        # foreign-signed: same content, rejected by the ARK
        rlRun "ctl crl '{\"mode\": \"foreign-signed\"}'"
        rlRun "CURL -f -o $TmpDir/foreign.crl $KDS_URL/vcek/v1/Genoa/crl"
        rlRun "openssl crl -inform DER -in $TmpDir/foreign.crl -CAfile $TmpDir/genoa-chain.pem -noout" 1 "foreign-signed: not signed by the AMD ARK"
        rlRun "ctl crl '{\"mode\": \"empty\"}'"
        rlRun -s "CURL -f $KDS_URL/vcek/v1/Genoa/crl | openssl crl -inform DER -noout -text"
        rlAssertGrep "No Revoked Certificates" "$rlRun_LOG"
        rlRun "ctl crl '{\"mode\": \"unavailable\"}'"
        rlAssertEquals "unavailable -> 503" "$(http_code "$KDS_URL/vcek/v1/Genoa/crl")" "503"
        rlRun "ctl crl '{\"mode\": \"unavailable\", \"product\": \"Milan\"}'"
        rlRun "ctl crl '{\"mode\": \"real\", \"product\": \"Genoa\"}'"
        rlAssertEquals "Per-product mode: Genoa real" "$(http_code "$KDS_URL/vcek/v1/Genoa/crl")" "200"
        rlAssertEquals "Per-product mode: Milan unavailable" "$(http_code "$KDS_URL/vcek/v1/Milan/crl")" "503"
        rlRun "ctl reset '{}'"
    rlPhaseEnd

    rlPhaseStartTest "AC6: foreign-ASK VCEK for a selected hwid and TCB"
        rlRun "ctl vcek '{\"key\": \"$GENOA_KEY\", \"variant\": \"foreign-ask\"}'" 0 "Select foreign-ASK for $GENOA_KEY"
        rlRun "CURL -f -o $TmpDir/foreign.der '$KDS_URL$GENOA_PATH'"
        rlRun "openssl x509 -inform DER -in $TmpDir/foreign.der -out $TmpDir/foreign.pem"
        rlRun "openssl verify -CAfile $TmpDir/genoa-chain.pem $TmpDir/foreign.pem" 2 "Foreign-ASK VCEK fails AMD chain validation"
        rlAssertEquals "Same subject" "$(openssl x509 -in $TmpDir/foreign.pem -noout -subject)" "$(openssl x509 -in $TmpDir/genoa.pem -noout -subject)"
        rlAssertEquals "Same issuer DN" "$(openssl x509 -in $TmpDir/foreign.pem -noout -issuer)" "$(openssl x509 -in $TmpDir/genoa.pem -noout -issuer)"
        rlAssertEquals "Same serial (0)" "$(openssl x509 -in $TmpDir/foreign.pem -noout -serial)" "serial=00"
        rlAssertEquals "Same public key" "$(openssl x509 -in $TmpDir/foreign.pem -noout -pubkey)" "$(openssl x509 -in $TmpDir/genoa.pem -noout -pubkey)"
        rlRun "CURL -f '$KDS_URL$OTHER_GENOA_PATH' | openssl x509 -inform DER -out $TmpDir/other.pem"
        rlRun "openssl verify -CAfile $TmpDir/genoa-chain.pem $TmpDir/other.pem" 0 "Other Genoa chip still genuine"
        rlRun "ctl vcek '{\"hwid\": \"$GENOA_HWID\", \"variant\": \"genuine\"}'" 0 "Switch back to genuine"
        rlRun "CURL -f -o $TmpDir/back.der '$KDS_URL$GENOA_PATH'"
        rlRun "cmp $TmpDir/genoa.der $TmpDir/back.der" 0 "Genuine VCEK served again"
    rlPhaseEnd

    rlPhaseStartTest "AC7: self-contained process over plain HTTP too"
        stop_kds
        start_kds http --http
        rlRun "curl -sSf -o $TmpDir/http.der '$KDS_URL$GENOA_PATH'" 0 "GET VCEK over HTTP"
        rlRun "cmp $TmpDir/genoa.der $TmpDir/http.der"
        stop_kds
    rlPhaseEnd

    rlPhaseStartCleanup "Cleanup"
        stop_kds
        rlRun "rm -rf $TmpDir"
    rlPhaseEnd

rlJournalEnd
