"""Thin client for the Big Pond Podcasts public API.

- The API key is read from Secret Manager at call time (see get_api_key) and is
  never logged, printed, or included in exception messages.
- JSON numbers with a decimal point are parsed as decimal.Decimal so revenue
  values reach BigQuery NUMERIC columns without float rounding.
- Handles the 300 req / 15 min rate limit: pauses proactively when
  RateLimit-Remaining gets low, and backs off + retries on 429 and 5xx.
"""

from __future__ import annotations

import logging
import time
from decimal import Decimal
from typing import Any, Iterator

import requests

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.bigpondpodcasts.com/api/v1"
USER_AGENT = "bigpond-bq-pipeline/1.0"


def get_api_key(project: str, secret_id: str, version: str = "latest") -> str:
    """Read the API key from Secret Manager. Uses Application Default Credentials."""
    from google.cloud import secretmanager  # imported lazily so the module imports without it

    client = secretmanager.SecretManagerServiceClient()
    name = f"projects/{project}/secrets/{secret_id}/versions/{version}"
    resp = client.access_secret_version(name=name)
    return resp.payload.data.decode("utf-8").strip()


class BigPondAPIError(Exception):
    """Non-retryable (or retries exhausted) API error. Never contains the key."""

    def __init__(self, status: int, code: str | None, message: str | None, path: str):
        self.status = status
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"Big Pond API {status} on {path}: {code or '-'}: {message or '-'}")


class BigPondClient:
    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        min_remaining: int = 10,
        max_retries: int = 5,
        timeout: tuple[float, float] = (10, 90),
    ):
        self._session = requests.Session()
        self._session.headers.update({"x-api-key": api_key, "User-Agent": USER_AGENT, "Accept": "application/json"})
        self.base_url = base_url.rstrip("/")
        self.min_remaining = min_remaining
        self.max_retries = max_retries
        self.timeout = timeout
        self.request_count = 0
        self.last_rate_limit: dict[str, str] = {}

    # ------------------------------------------------------------------ core
    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        url = f"{self.base_url}{path}"
        attempt = 0
        while True:
            attempt += 1
            try:
                resp = self._session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException as exc:  # network error; message has URL only, not headers
                if attempt > self.max_retries:
                    raise
                wait = min(2 ** attempt, 60)
                log.warning("Network error on %s (%s); retry %d in %ss", path, type(exc).__name__, attempt, wait)
                time.sleep(wait)
                continue

            self.request_count += 1
            self._record_rate_limit(resp)

            if resp.status_code == 200:
                self._maybe_pause()
                return resp.json(parse_float=Decimal)

            code, message = _error_body(resp)
            retryable = resp.status_code == 429 or resp.status_code >= 500
            if not retryable or attempt > self.max_retries:
                raise BigPondAPIError(resp.status_code, code, message, path)

            wait = self._retry_wait(resp, attempt)
            log.warning("HTTP %s on %s (%s); retry %d/%d in %ss",
                        resp.status_code, path, code, attempt, self.max_retries, wait)
            time.sleep(wait)

    def _record_rate_limit(self, resp: requests.Response) -> None:
        rl = {k: v for k, v in resp.headers.items() if k.lower().startswith("ratelimit") or k.lower() == "retry-after"}
        if rl:
            self.last_rate_limit = rl

    def _header_int(self, resp: requests.Response, name: str) -> int | None:
        val = resp.headers.get(name)
        if val is None:
            return None
        try:
            return int(float(val))
        except ValueError:
            return None

    def _reset_seconds(self, resp: requests.Response) -> int | None:
        reset = self._header_int(resp, "RateLimit-Reset")
        if reset is None:
            return None
        if reset > 1_000_000_000:  # epoch seconds rather than delta
            reset = int(reset - time.time())
        return max(0, min(reset, 900))

    def _maybe_pause(self) -> None:
        # Uses the last response's headers; called after a successful request.
        rl = {k.lower(): v for k, v in self.last_rate_limit.items()}
        try:
            remaining = int(float(rl.get("ratelimit-remaining", "")))
        except ValueError:
            return
        if remaining > self.min_remaining:
            return
        try:
            reset = int(float(rl.get("ratelimit-reset", "60")))
        except ValueError:
            reset = 60
        if reset > 1_000_000_000:
            reset = int(reset - time.time())
        wait = max(1, min(reset, 900)) + 1
        log.info("Rate limit low (remaining=%s); pausing %ss", remaining, wait)
        time.sleep(wait)

    def _retry_wait(self, resp: requests.Response, attempt: int) -> int:
        if resp.status_code == 429:
            ra = self._header_int(resp, "Retry-After")
            if ra is not None:
                return max(1, min(ra, 900)) + 1
            reset = self._reset_seconds(resp)
            if reset is not None:
                return reset + 1
            return min(30 * 2 ** (attempt - 1), 900)
        return min(5 * 2 ** (attempt - 1), 120)  # 5xx

    # -------------------------------------------------------------- paging
    def _page_numbered(self, path: str, params: dict[str, Any], limit: int = 1000) -> Iterator[dict]:
        page = 1
        while True:
            body = self._get(path, {**params, "page": page, "limit": limit})
            yield from body.get("data") or []
            info = body.get("page") or {}
            if not info.get("has_more"):
                return
            page += 1

    def _cursor(self, path: str, params: dict[str, Any], limit: int = 200) -> Iterator[dict]:
        cursor = None
        while True:
            body = self._get(path, {**params, "limit": limit, "cursor": cursor})
            yield from body.get("data") or []
            info = body.get("page") or {}
            cursor = info.get("next_cursor")
            if not info.get("has_more") or not cursor:
                return

    # ----------------------------------------------------------- endpoints
    def podcasts(self) -> list[dict]:
        return list(self._get("/public/podcasts").get("data") or [])

    def revenue_daily(self, start: str, end: str, podcast_id: str | None = None) -> list[dict]:
        return list(self._page_numbered("/public/revenue/daily", {"start": start, "end": end, "podcast_id": podcast_id}))

    def downloads_daily(self, start: str, end: str, podcast_id: str | None = None) -> list[dict]:
        return list(self._page_numbered("/public/podcasts/downloads", {"start": start, "end": end, "podcast_id": podcast_id}))

    def episodes(self, podcast_id: str | None = None, start: str | None = None, end: str | None = None) -> list[dict]:
        return list(self._cursor("/public/episodes", {"podcast_id": podcast_id, "start": start, "end": end}))

    def count(self, path: str, start: str, end: str) -> int:
        """Total rows in a date range for a page-numbered endpoint (one request)."""
        body = self._get(path, {"start": start, "end": end, "page": 1, "limit": 1})
        return int((body.get("page") or {}).get("total") or 0)


def _error_body(resp: requests.Response) -> tuple[str | None, str | None]:
    try:
        err = resp.json().get("error") or {}
        return err.get("code"), err.get("message")
    except Exception:
        return None, (resp.text or "")[:200]
