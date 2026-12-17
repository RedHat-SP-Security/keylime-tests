#!/bin/bash
# vim: dict+=/usr/share/beakerlib/dictionary.vim cpt=.,w,b,u,t,i,k
# shellcheck disable=SC1091
. /usr/share/beakerlib/beakerlib.sh || exit 1

# Agent UUID ending in 2004 as a reference to the upstream issue
# keylime/keylime#2004 this test provides the regression coverage for
AGENT_ID="d432fbb3-d2f1-4a97-9ef7-75bd81c02004"
ATTESTATION_INTERVAL=10
VERIFIER_PORT=8881
CERTDIR="/var/lib/keylime/cv_ca"

# Fetch a verifier API endpoint using the tenant (admin) mTLS certificate.
# Server certificate validation is skipped (-k) as its hostname may not
# match 'localhost'.
fetch_verifier_api() {
    curl -s -k \
        --cert "${CERTDIR}/client-cert.crt" \
        --key "${CERTDIR}/client-private.pem" \
        "https://localhost:${VERIFIER_PORT}/$1"
}

# Poll a verifier API endpoint until the given jq filter succeeds or TIMEOUT
# (in seconds) is reached. Returns 1 on timeout.
wait_for_verifier_api() {
    local URL="$1" FILTER="$2" TIMEOUT="$3"
    local START=$SECONDS
    local RESPONSE
    while true; do
        RESPONSE=$(fetch_verifier_api "$URL")
        if echo "$RESPONSE" | jq -e "$FILTER" > /dev/null; then
            return 0
        fi
        if [ $(( SECONDS - START )) -ge "$TIMEOUT" ]; then
            echo "Timed out waiting for '${FILTER}' on ${URL}, last response:"
            echo "$RESPONSE"
            return 1
        fi
        sleep 2
    done
}

rlJournalStart
    rlPhaseStartSetup "Setup push attestation environment"
        rlRun 'rlImport "./test-helpers"' || rlDie "cannot import keylime-tests/test-helpers library"
        rlAssertRpm keylime

        # Backup original configuration
        limeBackupConfig

        # Set the verifier to run in PUSH mode
        rlRun "limeUpdateConf verifier mode 'push'"
        rlRun "limeUpdateConf verifier challenge_lifetime 1800"
        rlRun "limeUpdateConf verifier session_lifetime 180"
        rlRun "limeUpdateConf verifier quote_interval ${ATTESTATION_INTERVAL}"
        rlRun "limeUpdateConf agent attestation_interval_seconds ${ATTESTATION_INTERVAL}"
        rlRun "limeUpdateConf agent registrar_tls_enabled true"
        rlRun "limeUpdateConf agent enable_authentication true"

        # Disable EK certificate verification on the tenant
        rlRun "limeUpdateConf tenant require_ek_cert False"
        rlRun "limeUpdateConf keylimectl tpm require_ek_cert false"

        # Configure TPM emulator if needed
        if limeTPMEmulated; then
            rlRun "limeStartTPMEmulator"
            rlRun "limeWaitForTPMEmulator"
            rlRun "limeCondStartAbrmd"
            rlRun "limeInstallIMAConfig"
            rlRun "limeStartIMAEmulator"
        fi

        sleep 5

        # Start keylime services with push support
        rlRun "limeStartVerifier"
        rlRun "limeWaitForVerifier"
        rlRun "limeStartRegistrar"
        rlRun "limeWaitForRegistrar"
        # Start push-attestation agent
        rlRun "limeStartPushAgent"
        rlRun "limeWaitForAgentRegistration ${AGENT_ID}"

        # Create the runtime policy used to enroll the agent
        rlRun "limeCreateTestPolicy"
    rlPhaseEnd

    rlPhaseStartTest "Passing attestation baseline: failure cause fields are null"
        # Enroll the agent with the default TPM policy so that attestation passes
        rlRun "limeCtl --verifier-ip 127.0.0.1 agent add $AGENT_ID --ip 127.0.0.1 --runtime-policy policy.json --push-model" 0 "Enroll the push agent"

        # Wait for a successful attestation in the verifier log
        rlRun "rlWaitForCmd 'grep -qE \"Attestation [0-9]+ for agent .${AGENT_ID}. successfully passed verification\" \$(limeVerifierLogfile)' -m $(( ATTESTATION_INTERVAL*3 )) -d 1" 0 "Wait for a passing attestation in the verifier log"

        # Wait for attestation_status to reach PASS (PENDING -> PASS transition
        # is handled by polling)
        rlRun "limeWaitForAgentStatus --field attestation_status $AGENT_ID 'PASS' $(( ATTESTATION_INTERVAL*3 ))" 0 "Wait for attestation_status == PASS"

        # On a passing attestation both failure cause fields must be null
        AGENT_JSON=$(fetch_verifier_api "v2/agents/${AGENT_ID}")
        rlLog "GET /v2/agents/${AGENT_ID}: ${AGENT_JSON}"
        echo "$AGENT_JSON" | jq -e '.results.attestation_status == "PASS"' > /dev/null
        rlAssert0 "attestation_status is PASS" $?
        echo "$AGENT_JSON" | jq -e '.results.last_event_id == null' > /dev/null
        rlAssert0 "last_event_id is null on passing attestation" $?
        echo "$AGENT_JSON" | jq -e '.results.severity_level == null' > /dev/null
        rlAssert0 "severity_level is null on passing attestation" $?
    rlPhaseEnd

    rlPhaseStartTest "Poison the TPM policy to force a deterministic PCR 0 mismatch"
        # Determine the agent's actual PCR 0 value and derive a valid-length
        # sha256 value that provably differs from it, so that the mismatch is
        # deterministic on both emulated and real TPMs (no hardcoded firmware
        # values)
        ACTUAL_PCR0=$(tpm2_pcrread sha256:0 2>/dev/null | tr '[:upper:]' '[:lower:]' | grep -oE '[0-9a-f]{64}' | head -1)
        if [ -n "$ACTUAL_PCR0" ]; then
            rlLog "Actual PCR 0 value: ${ACTUAL_PCR0}"
            # Flip the first nibble to guarantee a different value
            if [ "${ACTUAL_PCR0:0:1}" == "f" ]; then
                BOGUS_PCR0="0${ACTUAL_PCR0:1}"
            else
                BOGUS_PCR0="f${ACTUAL_PCR0:1}"
            fi
        else
            # Fallback: a fixed bogus value; the mismatch is proven by the
            # verifier log assertion below
            rlLog "Could not read the actual PCR 0 value, using a fixed bogus value"
            BOGUS_PCR0=$(printf 'f%.0s' {1..64})
        fi
        rlLog "Bogus PCR 0 value: ${BOGUS_PCR0}"
        rlAssertNotEquals "Bogus PCR 0 value differs from the actual one" "$BOGUS_PCR0" "$ACTUAL_PCR0"

        # Poison the TPM policy: PCR 0 is the sole constrained PCR (the tenant
        # computes the quote mask from the policy keys, covering PCR 0) and its
        # expected value cannot match the agent's quote
        BAD_TPM_POLICY="{\"0\":[\"${BOGUS_PCR0}\"]}"
        rlLog "Poisoned TPM policy: ${BAD_TPM_POLICY}"

        # Update the enrolled agent with the poisoned policy
        if rlRun "limeCtl --verifier-ip 127.0.0.1 agent update $AGENT_ID --runtime-policy policy.json --tpm-policy '${BAD_TPM_POLICY}' --push-model" 0,1 "Update the agent with the poisoned TPM policy"; then
            rlLog "Agent updated with the poisoned TPM policy"
        else
            # Fallback: agent update does not support --tpm-policy in this
            # build, re-enroll the agent with the poisoned policy instead
            rlLog "limeCtl agent update failed, falling back to remove and re-enroll"
            rlRun "limeCtl --verifier-ip 127.0.0.1 agent remove $AGENT_ID" 0,1 "Remove the agent"
            rlRun "limeCtl --verifier-ip 127.0.0.1 agent add $AGENT_ID --ip 127.0.0.1 --runtime-policy policy.json --tpm-policy '${BAD_TPM_POLICY}' --push-model" 0 "Re-enroll the agent with the poisoned TPM policy"
        fi

        # Synchronize on the verifier log: the next attestation must fail on
        # the PCR 0 mismatch
        rlRun "rlWaitForCmd 'grep -qE \"PCR #0: .* from quote.* does not match expected value\" \$(limeVerifierLogfile)' -m $(( ATTESTATION_INTERVAL*3 )) -d 1" 0 "Wait for the PCR 0 mismatch in the verifier log"
        rlRun "rlWaitForCmd 'grep -qE \"Attestation [0-9]+ for agent .${AGENT_ID}. failed verification\" \$(limeVerifierLogfile)' -m $(( ATTESTATION_INTERVAL*3 )) -d 1" 0 "Wait for the failed attestation in the verifier log"
        rlAssertGrep "PCR #0: .* from quote.* does not match expected value" "$(limeVerifierLogfile)" -E
    rlPhaseEnd

    rlPhaseStartTest "Failed push attestation exposes the failure cause via GET /v2/agents"
        # Poll the verifier API until attestation_status is FAIL
        # (timeout >= 2x the attestation interval)
        rlRun "wait_for_verifier_api v2/agents/${AGENT_ID} '.results.attestation_status == \"FAIL\"' $(( ATTESTATION_INTERVAL*3 ))" 0 "Wait for attestation_status == FAIL"

        AGENT_JSON=$(fetch_verifier_api "v2/agents/${AGENT_ID}")
        rlLog "GET /v2/agents/${AGENT_ID}: ${AGENT_JSON}"

        echo "$AGENT_JSON" | jq -e '.results.attestation_status == "FAIL"' > /dev/null
        rlAssert0 "attestation_status is FAIL" $?

        # Primary assertion: last_event_id carries the classified failure event
        echo "$AGENT_JSON" | jq -e '.results.last_event_id | test("^pcr_validation\\.invalid_pcr_[0-9]+$")' > /dev/null
        rlAssert0 "last_event_id matches <component>.invalid_pcr_<n>" $?
        # PCR 0 was the sole poisoned PCR and the verifier log confirms the
        # mismatch, so the exact event id can be asserted
        echo "$AGENT_JSON" | jq -e '.results.last_event_id == "pcr_validation.invalid_pcr_0"' > /dev/null
        rlAssert0 "last_event_id is pcr_validation.invalid_pcr_0" $?

        # severity_level carries the numeric severity label of the failure
        # event (6 = emergency/max under the default severity config)
        echo "$AGENT_JSON" | jq -e '.results.severity_level != null' > /dev/null
        rlAssert0 "severity_level is not null" $?
        echo "$AGENT_JSON" | jq -e '(.results.severity_level | type) == "number"' > /dev/null
        rlAssert0 "severity_level is a number" $?
        rlLog "Observed severity_level: $(echo "$AGENT_JSON" | jq -r '.results.severity_level')"
    rlPhaseEnd

    rlPhaseStartTest "Latest attestation exposes the coarse failure_reason via GET /v3.0"
        # The latest attestation must be a failed one: the agent keeps
        # attesting (and failing) while the poisoned policy is in place
        rlRun "wait_for_verifier_api v3.0/agents/${AGENT_ID}/attestations/latest '.data.attributes.evaluation == \"fail\"' $(( ATTESTATION_INTERVAL*3 ))" 0 "Wait for the latest attestation to be evaluated as fail"

        ATTESTATION_JSON=$(fetch_verifier_api "v3.0/agents/${AGENT_ID}/attestations/latest")
        rlLog "GET /v3.0/agents/${AGENT_ID}/attestations/latest: ${ATTESTATION_JSON}"

        echo "$ATTESTATION_JSON" | jq -e '.data.type == "attestation"' > /dev/null
        rlAssert0 "latest attestation resource type is attestation" $?
        echo "$ATTESTATION_JSON" | jq -e '.data.attributes.evaluation == "fail"' > /dev/null
        rlAssert0 "latest attestation evaluation is fail" $?
        echo "$ATTESTATION_JSON" | jq -e '.data.attributes.failure_reason == "policy_violation"' > /dev/null
        rlAssert0 "failure_reason is policy_violation (a PCR allowlist mismatch maps to policy_violation)" $?
    rlPhaseEnd

    rlPhaseStartCleanup "Cleanup push attestation test"
        # Stop push agent
        rlRun "limeStopPushAgent"

        # Stop keylime services
        rlRun "limeStopRegistrar"
        rlRun "limeStopVerifier"

        rlAssertNotGrep "Traceback" "$(limeRegistrarLogfile)"
        rlAssertNotGrep "Traceback" "$(limeVerifierLogfile)"

        # Stop TPM emulator if used
        if limeTPMEmulated; then
            rlRun "limeStopIMAEmulator"
            rlRun "limeStopTPMEmulator"
            rlRun "limeCondStopAbrmd"
        fi

        limeSubmitCommonLogs
        limeClearData
        limeRestoreConfig
    rlPhaseEnd
rlJournalEnd
