"""Versioned provenance for rules. Catalog records contain metadata only."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
import json
import re
from urllib.parse import urlsplit


class RuleOrigin(StrEnum):
    EXTERNAL_REFERENCE = "external-reference"
    PROJECT_ORIGINAL = "project-original"
    HOUSE_RULE = "house-rule"


def _require_text(value: str, field: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{field} must be nonempty text without surrounding whitespace")


def _require_https_url(value: str | None, field: str) -> None:
    if not isinstance(value, str) or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError(f"{field} must be an HTTPS URL")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValueError(f"{field} must be an HTTPS URL without credentials")
    # Accessing the port also rejects malformed or out-of-range values.
    _ = url.port


@dataclass(frozen=True, slots=True)
class RuleRecord:
    rule_id: str
    edition: str
    version: str
    origin: RuleOrigin
    license: str
    source_url: str | None = None
    source_locator: str | None = None
    errata_date: str | None = None
    errata_url: str | None = None
    campaign_id: str | None = None
    interpretation_note: str | None = None

    def __post_init__(self) -> None:
        for field in ("rule_id", "edition", "version", "license"):
            _require_text(getattr(self, field), field)
        if not isinstance(self.origin, RuleOrigin):
            raise ValueError("origin must be a RuleOrigin")

        if self.origin is RuleOrigin.EXTERNAL_REFERENCE:
            _require_https_url(self.source_url, "source_url")
            if self.source_locator is None:
                raise ValueError("external references require a source locator")
        elif self.source_url is not None:
            _require_https_url(self.source_url, "source_url")

        for field in ("source_locator", "interpretation_note"):
            value = getattr(self, field)
            if value is not None:
                _require_text(value, field)

        if self.origin is RuleOrigin.HOUSE_RULE:
            if self.campaign_id is None:
                raise ValueError("house rules require a campaign_id")
            _require_text(self.campaign_id, "campaign_id")
        elif self.campaign_id is not None:
            raise ValueError("only house rules may have a campaign_id")

        if self.errata_date is None:
            if self.errata_url is not None:
                raise ValueError("errata_url requires an errata_date")
        else:
            _require_https_url(self.errata_url, "errata_url")
            _require_text(self.errata_date, "errata_date")
            if re.fullmatch(r"[0-9]{4}-(spring|summer|fall|winter)", self.errata_date):
                return
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", self.errata_date):
                date.fromisoformat(self.errata_date)
            else:
                raise ValueError("errata_date must be YYYY-MM-DD or YYYY-season")

    @property
    def metadata_sha256(self) -> str:
        """Fingerprint the versioned catalog metadata, using the v1 JSON format."""
        encoded = json.dumps(
            asdict(self), sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
        return sha256(b"ttrpg-rule-metadata-v1\n" + encoded).hexdigest()


class RuleCatalog:
    """Index immutable records by exact campaign scope, edition, ID and version."""

    def __init__(self, records: Iterable[RuleRecord]) -> None:
        self._records: dict[tuple[str | None, str, str, str], RuleRecord] = {}
        for record in records:
            key = (record.campaign_id, record.edition, record.rule_id, record.version)
            if key in self._records:
                raise ValueError(f"duplicate rule catalog entry: {key!r}")
            self._records[key] = record

    def get(
        self,
        edition: str,
        rule_id: str,
        version: str,
        *,
        campaign_id: str | None = None,
    ) -> RuleRecord:
        """Retrieve the exact version or raise KeyError."""
        return self._records[campaign_id, edition, rule_id, version]
