"""License validation for Pathfinder and Starfinder reference sources."""

from __future__ import annotations

from enum import StrEnum


class LicenseType(StrEnum):
    """License types for reference content."""

    ORC = "ORC"
    OGL = "OGL"
    RESERVED = "reserved"
    USER_CONTENT = "user_content"
    UNKNOWN = "unknown"


class LicenseError(ValueError):
    """Raised when license validation fails."""

    def __init__(self, message: str) -> None:
        super().__init__(message)


class LicenseValidator:
    """Validates license metadata for reference records."""

    _VALID_LICENSES = frozenset({
        LicenseType.ORC,
        LicenseType.USER_CONTENT,
        LicenseType.UNKNOWN,
    })

    _RESERVED_KEYWORDS = frozenset({
        "product identity",
        "reserved",
        "proprietary",
        "cannot redistribute",
    })

    @staticmethod
    def validate(
        license_type: LicenseType,
        attribution: str,
        *,
        is_reserved: bool = False,
    ) -> None:
        """Validate license metadata.

        Raises LicenseError if:
        - license_type is RESERVED and is_reserved is False
        - license_type is UNKNOWN (requires manual review)
        - attribution is empty for non-reserved content
        """
        if license_type == LicenseType.RESERVED:
            if not is_reserved:
                raise LicenseError("RESERVED license requires is_reserved=True")
            return

        if license_type == LicenseType.UNKNOWN:
            raise LicenseError("UNKNOWN license requires manual review before use")

        if license_type not in LicenseValidator._VALID_LICENSES:
            raise LicenseError(f"unsupported license type: {license_type}")

        if not attribution.strip():
            raise LicenseError("attribution is required for licensed content")

    @staticmethod
    def detect_reserved(attribution: str) -> bool:
        """Detect if attribution contains reserved material indicators."""
        lower = attribution.lower()
        return any(keyword in lower for keyword in LicenseValidator._RESERVED_KEYWORDS)

    @staticmethod
    def requires_attribution(license_type: LicenseType) -> bool:
        """Check if license type requires attribution."""
        return license_type in (LicenseType.ORC, LicenseType.OGL)


def validate_record_license(
    license_type: LicenseType,
    attribution: str,
    *,
    is_reserved: bool = False,
) -> None:
    """Convenience function to validate record license."""
    LicenseValidator.validate(license_type, attribution, is_reserved=is_reserved)