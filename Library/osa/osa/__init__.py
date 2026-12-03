"""Shared Python code for Keylime one-shot attestation (OSA) tests.

Modules:
  rp_validator   - pure relying-party token validator (TC-INT-001 C1-C8)
  jwks_client    - JWKS fetch/cache/refresh client
  relying_party  - validator + JWKS client (unknown-kid refresh)
  token_factory  - mints labelled EAR token fixtures
  stub_jwks      - stub JWKS HTTP(S) server
  v3_request     - TPM evidence collection and v3 request building
  cli            - command line entry point (python3 -m osa.cli)
"""

__all__ = ["rp_validator", "jwks_client", "relying_party", "token_factory", "stub_jwks", "v3_request"]
