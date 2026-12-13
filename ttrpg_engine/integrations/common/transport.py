"""Bounded read policy around a trusted, separately supplied HTTPS driver."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from threading import Lock
from typing import Protocol
from urllib.parse import urlsplit

from .records import MAX_RECORD_BYTES


class Failure(Enum):
    DESTINATION = "destination"
    TIMEOUT = "timeout"
    RATE_LIMIT = "rate_limit"
    TOO_LARGE = "too_large"
    REMOTE_ERROR = "remote_error"


class TransportError(RuntimeError):
    def __init__(self, failure: Failure) -> None:
        self.failure = failure
        super().__init__(failure.value)


@dataclass(frozen=True)
class CredentialRef:
    """Server-configured reference to a read credential resolved only by the driver."""

    name: str = field(repr=False)

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("credential reference is required")


@dataclass(frozen=True)
class Response:
    status: int
    body: bytes = field(repr=False)
    retry_after_seconds: float | None = None


class ReadDriver(Protocol):
    def get(
        self, url: str, *, credential: CredentialRef | None, timeout: float, max_bytes: int
    ) -> Response:
        """Perform GET with redirects disabled and enforce timeout and streaming byte limit.

        Resolve any credential against the configured destination and read scope.
        Raise TimeoutError for elapsed time, TransportError with TOO_LARGE for a
        streaming overflow, or OSError for other connection failures.
        """


@dataclass(frozen=True)
class ReadLimits:
    timeout: float = 10.0
    max_bytes: int = MAX_RECORD_BYTES
    max_attempts: int = 3
    min_interval: float = 1.0

    def __post_init__(self) -> None:
        if not (
            math.isfinite(self.timeout) and self.timeout > 0
            and type(self.max_bytes) is int and 0 < self.max_bytes <= MAX_RECORD_BYTES
            and type(self.max_attempts) is int and 1 <= self.max_attempts <= 5
            and math.isfinite(self.min_interval) and self.min_interval >= 0
        ):
            raise ValueError("invalid read limits")


def _origin(url: str) -> tuple[str, int]:
    if (
        not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url)
        or any(char in url for char in "\\?#")
    ):
        raise TransportError(Failure.DESTINATION)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise TransportError(Failure.DESTINATION) from None
    if (
        parts.scheme != "https" or not parts.hostname or parts.username is not None
        or parts.password is not None or (port is not None and port == 0)
        or "%" in parts.netloc
    ):
        raise TransportError(Failure.DESTINATION)
    return parts.hostname, port if port is not None else 443


class BoundedReader:
    """One provider's GET policy, with per-instance attempt spacing and a total deadline."""

    def __init__(
        self, driver: ReadDriver, *, origin: str, limits: ReadLimits = ReadLimits(),
        credential: CredentialRef | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._origin = _origin(origin)
        if urlsplit(origin).path not in ("", "/"):
            raise TransportError(Failure.DESTINATION)
        self._driver = driver
        self._limits = limits
        self._credential = credential
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = Lock()
        self._next_attempt = float("-inf")

    def _defer(self, delay: float) -> None:
        self._next_attempt = max(self._next_attempt, self._monotonic() + delay)

    def get(self, url: str) -> bytes:
        if _origin(url) != self._origin:
            raise TransportError(Failure.DESTINATION)
        deadline = self._monotonic() + self._limits.timeout
        if not self._lock.acquire(timeout=self._limits.timeout):
            raise TransportError(Failure.TIMEOUT)
        try:
            return self._read(url, deadline)
        finally:
            self._lock.release()

    def _read(self, url: str, deadline: float) -> bytes:
        failure = Failure.TIMEOUT
        for _ in range(self._limits.max_attempts):
            now = self._monotonic()
            delay = max(0.0, self._next_attempt - now)
            if now + delay >= deadline:
                break
            if delay:
                self._sleep(delay)
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                break
            self._defer(self._limits.min_interval)
            try:
                response = self._driver.get(
                    url, credential=self._credential, timeout=remaining, max_bytes=self._limits.max_bytes
                )
            except TimeoutError:
                failure = Failure.TIMEOUT
                continue
            except OSError:
                raise TransportError(Failure.REMOTE_ERROR) from None
            if len(response.body) > self._limits.max_bytes:
                raise TransportError(Failure.TOO_LARGE)
            if response.status == 429:
                failure = Failure.RATE_LIMIT
                retry_after = response.retry_after_seconds
                if retry_after is not None and math.isfinite(retry_after) and retry_after >= 0:
                    self._defer(retry_after)
            elif self._monotonic() >= deadline:
                raise TransportError(Failure.TIMEOUT)
            elif response.status == 200:
                return response.body
            elif response.status in (502, 503, 504):
                failure = Failure.REMOTE_ERROR
            else:
                raise TransportError(Failure.REMOTE_ERROR)
        raise TransportError(failure)
