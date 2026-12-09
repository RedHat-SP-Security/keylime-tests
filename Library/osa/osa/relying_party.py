"""Mock relying party: rp_validator + a JWKS source.

On an unknown kid the JWKS is refreshed once and the token re-validated
(design "Key rotation": relying parties refresh when they meet an unknown
kid). A kid that is still unknown after the refresh is rejected
(TC-INT-001/C8).
"""

import time
from typing import Any, Callable, Optional, Union

from osa import rp_validator
from osa.jwks_client import JwksError


class RelyingParty:
    def __init__(
        self,
        jwks_source: Any,
        *,
        clock: Callable[[], float] = time.time,
        leeway: int = 0,
        expected_issuer: Optional[str] = None,
        expected_profile: Optional[str] = None,
    ):
        """jwks_source: JwksClient or StaticJwks (anything with get()/refresh())."""
        self.jwks_source = jwks_source
        self.clock = clock
        self.leeway = leeway
        self.expected_issuer = expected_issuer
        self.expected_profile = expected_profile
        self.refreshed_on_unknown_kid = False

    def _validate(self, token: str, jwks: Any, nonce: Union[str, bytes]) -> rp_validator.Verdict:
        return rp_validator.validate_token(
            token,
            jwks,
            nonce,
            int(self.clock()),
            leeway=self.leeway,
            expected_issuer=self.expected_issuer,
            expected_profile=self.expected_profile,
        )

    def validate(self, token: str, nonce: Union[str, bytes]) -> rp_validator.Verdict:
        """Validate token against the current JWKS; raises JwksError if no JWKS can be fetched."""
        self.refreshed_on_unknown_kid = False
        verdict = self._validate(token, self.jwks_source.get(), nonce)
        if verdict.code == "unknown_kid":
            self.refreshed_on_unknown_kid = True
            try:
                jwks = self.jwks_source.refresh()
            except JwksError as e:
                return rp_validator.Verdict(
                    "unknown_kid", f"{verdict.reason}; JWKS refresh failed: {e}", header=verdict.header
                )
            verdict = self._validate(token, jwks, nonce)
            if verdict.code == "unknown_kid":
                verdict.reason += " (also after JWKS refresh)"
        return verdict
