"""Pathbuilder online share client.

Retrieves character JSON via share ID. No hidden endpoints or enumeration.
"""

from __future__ import annotations

import hashlib
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from ttrpg_engine.integrations.pathbuilder_online.models import ShareConfig, ShareStatus


class ShareError(ValueError):
    """Raised for share retrieval errors."""

    def __init__(self, status: ShareStatus, message: str, retryable: bool = False) -> None:
        self.status = status
        self.message = message
        self.retryable = retryable
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ShareResult:
    """Result of a share retrieval."""

    share_id: str
    status: ShareStatus
    data: dict[str, Any] | None = None
    raw_json: str | None = None
    checksum: str | None = None
    error: str | None = None
    retrieved_at: str | None = None
    retryable: bool = False

    def __post_init__(self) -> None:
        if not self.share_id.strip():
            raise ValueError("share_id is required")
        if self.status == ShareStatus.SUCCESS and self.data is None:
            raise ValueError("successful retrieval requires data")

    @property
    def is_success(self) -> bool:
        return self.status == ShareStatus.SUCCESS

    @property
    def is_retryable(self) -> bool:
        return self.retryable


class PathbuilderOnlineClient:
    """Client for retrieving Pathbuilder share data.

    No ID enumeration, no hidden endpoints, no writeback.
    """

    def __init__(self, config: ShareConfig | None = None) -> None:
        self._config = config or ShareConfig()
        self._cache: dict[str, ShareResult] = {}

    def retrieve(self, share_id: str) -> ShareResult:
        """Retrieve character data by share ID.

        Returns ShareResult with status and data (or error).
        """
        if not share_id or not share_id.strip():
            return ShareResult(
                share_id="unknown",
                status=ShareStatus.NOT_FOUND,
                error="share_id is required",
            )

        # Check cache
        if share_id in self._cache:
            return self._cache[share_id]

        # Attempt retrieval
        result = self._fetch_share(share_id)
        self._cache[share_id] = result
        return result

    def _fetch_share(self, share_id: str) -> ShareResult:
        """Fetch share data from Pathbuilder.

        Uses documented/observed endpoint. Falls back to error on failure.
        """
        url = f"{self._config.base_url}/share/{share_id}.json"

        for attempt in range(self._config.max_retries):
            try:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": self._config.user_agent},
                )
                with urllib.request.urlopen(req, timeout=self._config.timeout_seconds) as resp:
                    content = resp.read()

                if len(content) > self._config.max_size_bytes:
                    return ShareResult(
                        share_id=share_id,
                        status=ShareStatus.UNSUPPORTED_FORMAT,
                        error=f"response exceeds {self._config.max_size_bytes} bytes",
                    )

                raw_json = content.decode("utf-8")
                data = json.loads(raw_json)
                checksum = hashlib.sha256(content).hexdigest()

                return ShareResult(
                    share_id=share_id,
                    status=ShareStatus.SUCCESS,
                    data=data,
                    raw_json=raw_json,
                    checksum=checksum,
                    retrieved_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                )

            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return ShareResult(
                        share_id=share_id,
                        status=ShareStatus.NOT_FOUND,
                        error="share not found or expired",
                    )
                if exc.code == 429:
                    if attempt < self._config.max_retries - 1:
                        retry_after = int(exc.headers.get("Retry-After", 60))
                        time.sleep(min(retry_after, 60))
                        continue
                    return ShareResult(
                        share_id=share_id,
                        status=ShareStatus.RATE_LIMITED,
                        error="rate limited, try again later",
                        )
                return ShareResult(
                    share_id=share_id,
                    status=ShareStatus.NETWORK_ERROR,
                    error=f"HTTP {exc.code}: {exc.reason}",
                    retryable=True,
                )

            except urllib.error.URLError as exc:
                if attempt < self._config.max_retries - 1:
                    time.sleep(2 ** attempt)
                    continue
                return ShareResult(
                    share_id=share_id,
                    status=ShareStatus.NETWORK_ERROR,
                    error=f"network error: {exc.reason}",
                    retryable=True,
                )

            except json.JSONDecodeError as exc:
                return ShareResult(
                    share_id=share_id,
                    status=ShareStatus.PARSE_ERROR,
                    error=f"invalid JSON: {exc}",
                )

            except Exception as exc:
                return ShareResult(
                    share_id=share_id,
                    status=ShareStatus.NETWORK_ERROR,
                    error=str(exc),
                    retryable=True,
                )

        return ShareResult(
            share_id=share_id,
            status=ShareStatus.NETWORK_ERROR,
            error="max retries exceeded",
            retryable=True,
        )

    def clear_cache(self) -> None:
        """Clear the retrieval cache."""
        self._cache.clear()

    def get_cached(self, share_id: str) -> ShareResult | None:
        """Get cached result without fetching."""
        return self._cache.get(share_id)