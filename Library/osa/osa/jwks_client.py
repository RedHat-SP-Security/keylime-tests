"""JWKS client: fetch, cache and refresh a JWK Set.

- Fetches over HTTPS (server certificate checked against a CA file) or
  plain HTTP; never presents a client certificate (the verifier's JWKS
  route is public).
- Caches according to the response's Cache-Control (max-age; no-store /
  no-cache disable caching). Without a usable header, `default_ttl`
  applies (0 = no caching).
- `get(force=False)` returns the cached set while fresh, else refetches.
  `refresh()` forces a fetch (used on an unknown kid); `min_refresh_interval`
  rate-limits forced refreshes.
- `add_refresh_hook(fn)` registers fn(old_jwks, new_jwks) called after each
  successful fetch (for key-rotation tests, SECENGSP-13192).
- `StaticJwks` serves a fixed set (air-gapped / file mode) with the same
  interface.

The clock is injectable (`clock=` returns seconds) so caching can be tested
without sleeping.
"""

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

RefreshHook = Callable[[Optional[Dict[str, Any]], Dict[str, Any]], None]

_MAX_AGE = re.compile(r"(?:^|,)\s*max-age\s*=\s*\"?(\d+)\"?\s*(?:,|$)", re.I)
_NO_CACHE = re.compile(r"(?:^|,)\s*(no-store|no-cache)\s*(?:,|$)", re.I)


class JwksError(Exception):
    """Fetching or parsing the JWKS failed."""


def parse_cache_ttl(cache_control: Optional[str], default_ttl: int) -> int:
    if not cache_control:
        return default_ttl
    if _NO_CACHE.search(cache_control):
        return 0
    m = _MAX_AGE.search(cache_control)
    return int(m.group(1)) if m else default_ttl


def parse_jwks(raw: bytes) -> Dict[str, Any]:
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as e:
        raise JwksError(f"JWKS is not JSON: {e}") from e
    if not isinstance(obj, dict) or not isinstance(obj.get("keys"), list):
        raise JwksError("JWKS has no 'keys' array")
    return obj


class JwksClient:
    def __init__(
        self,
        url: str,
        *,
        cafile: Optional[str] = None,
        insecure: bool = False,
        timeout: float = 10.0,
        default_ttl: int = 0,
        min_refresh_interval: float = 0.0,
        clock: Callable[[], float] = time.time,
    ):
        self.url = url
        self.timeout = timeout
        self.default_ttl = default_ttl
        self.min_refresh_interval = min_refresh_interval
        self.clock = clock
        self._jwks: Optional[Dict[str, Any]] = None
        self._expires_at = 0.0
        self._last_fetch: Optional[float] = None
        self._hooks: List[RefreshHook] = []
        self.fetch_count = 0
        self.last_headers: Dict[str, str] = {}
        self._ssl_context: Optional[ssl.SSLContext] = None
        if url.lower().startswith("https://"):
            ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=cafile)
            if insecure:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            self._ssl_context = ctx

    def add_refresh_hook(self, hook: RefreshHook) -> None:
        self._hooks.append(hook)

    def _fetch(self) -> Dict[str, Any]:
        req = urllib.request.Request(self.url, headers={"Accept": "application/jwk-set+json, application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_context) as resp:
                raw = resp.read()
                headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as e:
            raise JwksError(f"JWKS fetch from {self.url} failed: HTTP {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            raise JwksError(f"JWKS fetch from {self.url} failed: {e}") from e
        jwks = parse_jwks(raw)
        now = self.clock()
        self.fetch_count += 1
        self.last_headers = headers
        self._last_fetch = now
        self._expires_at = now + parse_cache_ttl(headers.get("cache-control"), self.default_ttl)
        old, self._jwks = self._jwks, jwks
        for hook in self._hooks:
            hook(old, jwks)
        return jwks

    def is_fresh(self) -> bool:
        return self._jwks is not None and self.clock() < self._expires_at

    def get(self, force: bool = False) -> Dict[str, Any]:
        if not force and self.is_fresh():
            assert self._jwks is not None
            return self._jwks
        return self._fetch()

    def refresh(self) -> Dict[str, Any]:
        """Force a fetch, unless the last fetch is newer than min_refresh_interval."""
        if (
            self._jwks is not None
            and self._last_fetch is not None
            and self.clock() - self._last_fetch < self.min_refresh_interval
        ):
            return self._jwks
        return self._fetch()


class StaticJwks:
    """A fixed JWK Set with the JwksClient interface (no network)."""

    def __init__(self, jwks: Dict[str, Any]):
        self._jwks = jwks
        self.fetch_count = 0

    @classmethod
    def from_file(cls, path: str) -> "StaticJwks":
        with open(path, "rb") as f:
            return cls(parse_jwks(f.read()))

    def add_refresh_hook(self, hook: RefreshHook) -> None:  # pragma: no cover - nothing to refresh
        pass

    def get(self, force: bool = False) -> Dict[str, Any]:
        return self._jwks

    def refresh(self) -> Dict[str, Any]:
        return self._jwks
