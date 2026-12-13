"""Tests for Pathfinder reference source access and citation (INT-02)."""

from __future__ import annotations

import unittest

from ttrpg_engine.integrations.paizo_reference import (
    Citation,
    CitationBuilder,
    Edition,
    LicenseType,
    LicenseValidator,
    ReferenceRecord,
    SourceProvider,
    SourceRecord,
)
from ttrpg_engine.integrations.paizo_reference.license import LicenseError


class TestCitationBuilder(unittest.TestCase):
    def test_archives_of_nethys_citation(self) -> None:
        citation = CitationBuilder.archives_of_nethys(
            "Feats.aspx?ID=1234",
            "Power Attack",
        )
        self.assertEqual(citation.provider, SourceProvider.ARCHIVES_OF_NETHYS)
        self.assertEqual(citation.record_id, "aon:Feats.aspx?ID=1234")
        self.assertEqual(citation.title, "Power Attack")
        self.assertEqual(citation.edition, "PF2e")
        self.assertIn("archivesofnethys.com", citation.url or "")
        self.assertIn("ORC", citation.attribution)

    def test_paizo_product_citation(self) -> None:
        citation = CitationBuilder.paizo_product(
            "spell:5678",
            "Fireball",
            "Pathfinder Player Core",
            printing="Second Printing",
        )
        self.assertEqual(citation.provider, SourceProvider.PAIZO)
        self.assertEqual(citation.record_id, "paizo:spell:5678")
        self.assertIn("Second Printing", citation.source_version)
        self.assertIn("Paizo Inc.", citation.attribution)

    def test_manual_citation(self) -> None:
        citation = CitationBuilder.manual(
            "custom:001",
            "House Rule: Critical Hits",
            "Campaign Document v1.0",
            "GM Design",
        )
        self.assertEqual(citation.provider, SourceProvider.MANUAL)
        self.assertEqual(citation.record_id, "manual:custom:001")
        self.assertIsNone(citation.url)

    def test_citation_to_text(self) -> None:
        citation = CitationBuilder.archives_of_nethys(
            "Feats.aspx?ID=1234",
            "Power Attack",
        )
        text = citation.to_text()
        self.assertIn("Power Attack", text)
        self.assertIn("archivesofnethys.com", text)
        self.assertIn("Paizo Inc.", text)

    def test_citation_to_dict(self) -> None:
        citation = CitationBuilder.archives_of_nethys(
            "Feats.aspx?ID=1234",
            "Power Attack",
        )
        data = citation.to_dict()
        self.assertEqual(data["provider"], "archives_of_nethys")
        self.assertEqual(data["record_id"], "aon:Feats.aspx?ID=1234")
        self.assertEqual(data["edition"], "PF2e")

    def test_citation_requires_fields(self) -> None:
        with self.assertRaises(ValueError):
            Citation(
                provider=SourceProvider.MANUAL,
                record_id="",
                title="Test",
                source_version="v1",
                attribution="Author",
            )
        with self.assertRaises(ValueError):
            Citation(
                provider=SourceProvider.MANUAL,
                record_id="test:001",
                title="",
                source_version="v1",
                attribution="Author",
            )


class TestLicenseValidator(unittest.TestCase):
    def test_validate_orc_license(self) -> None:
        LicenseValidator.validate(
            LicenseType.ORC,
            "Paizo Inc., ORC License",
        )

    def test_validate_ogl_license(self) -> None:
        with self.assertRaises(LicenseError):
            LicenseValidator.validate(LicenseType.OGL, "Legacy reference fixture")

    def test_validate_user_content(self) -> None:
        LicenseValidator.validate(
            LicenseType.USER_CONTENT,
            "User-generated content",
        )

    def test_validate_reserved_requires_flag(self) -> None:
        with self.assertRaises(LicenseError):
            LicenseValidator.validate(
                LicenseType.RESERVED,
                "Product Identity",
                is_reserved=False,
            )
        # Should pass with is_reserved=True
        LicenseValidator.validate(
            LicenseType.RESERVED,
            "Product Identity",
            is_reserved=True,
        )

    def test_validate_unknown_rejected(self) -> None:
        with self.assertRaises(LicenseError) as cm:
            LicenseValidator.validate(
                LicenseType.UNKNOWN,
                "Unknown source",
            )
        self.assertIn("manual review", str(cm.exception))

    def test_validate_requires_attribution(self) -> None:
        with self.assertRaises(LicenseError):
            LicenseValidator.validate(
                LicenseType.ORC,
                "",
            )

    def test_detect_reserved(self) -> None:
        self.assertTrue(LicenseValidator.detect_reserved("Product Identity: Golarion"))
        self.assertTrue(LicenseValidator.detect_reserved("Reserved material"))
        self.assertFalse(LicenseValidator.detect_reserved("Paizo Inc., ORC License"))

    def test_requires_attribution(self) -> None:
        self.assertTrue(LicenseValidator.requires_attribution(LicenseType.ORC))
        self.assertTrue(LicenseValidator.requires_attribution(LicenseType.OGL))
        self.assertFalse(LicenseValidator.requires_attribution(LicenseType.USER_CONTENT))


class TestSourceRecord(unittest.TestCase):
    def test_create_source_record(self) -> None:
        record = SourceRecord(
            record_id="aon:Feats.aspx?ID=1234",
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            license_type=LicenseType.ORC,
            attribution="Paizo Inc., ORC License",
            edition=Edition.PF2E,
            content="Power Attack is a feat that...",
            source_url="https://www.archivesofnethys.com/Feats.aspx?ID=1234",
        )
        self.assertEqual(record.record_id, "aon:Feats.aspx?ID=1234")
        self.assertEqual(record.edition, Edition.PF2E)
        self.assertTrue(record.content_hash)  # Auto-computed
        self.assertIsNotNone(record.captured_at)

    def test_source_record_requires_content(self) -> None:
        with self.assertRaises(ValueError):
            SourceRecord(
                record_id="test:001",
                provider=SourceProvider.MANUAL,
                title="Test",
                source_version="v1",
                license_type=LicenseType.ORC,
                attribution="Author",
                edition=Edition.PF2E,
                content="",
            )

    def test_source_record_rejects_unknown_edition(self) -> None:
        with self.assertRaises(ValueError):
            SourceRecord(
                record_id="test:001",
                provider=SourceProvider.MANUAL,
                title="Test",
                source_version="v1",
                license_type=LicenseType.ORC,
                attribution="Author",
                edition=Edition.UNKNOWN,
                content="Content",
            )

    def test_source_record_to_citation(self) -> None:
        record = SourceRecord(
            record_id="aon:Feats.aspx?ID=1234",
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            license_type=LicenseType.ORC,
            attribution="Paizo Inc., ORC License",
            edition=Edition.PF2E,
            content="Content",
            source_url="https://www.archivesofnethys.com/Feats.aspx?ID=1234",
        )
        citation = record.to_citation()
        self.assertEqual(citation.record_id, record.record_id)
        self.assertEqual(citation.provider, record.provider)
        self.assertEqual(citation.title, record.title)

    def test_source_record_serialization(self) -> None:
        record = SourceRecord(
            record_id="aon:Feats.aspx?ID=1234",
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            license_type=LicenseType.ORC,
            attribution="Paizo Inc., ORC License",
            edition=Edition.PF2E,
            content="Content",
            source_url="https://www.archivesofnethys.com/Feats.aspx?ID=1234",
        )
        data = record.to_dict()
        self.assertEqual(data["record_id"], record.record_id)
        self.assertEqual(data["license_type"], "ORC")
        self.assertEqual(data["edition"], "PF2e")

        restored = SourceRecord.from_dict(data)
        self.assertEqual(restored.record_id, record.record_id)
        self.assertEqual(restored.content_hash, record.content_hash)


class TestReferenceRecord(unittest.TestCase):
    def test_create_reference_record(self) -> None:
        source = SourceRecord(
            record_id="aon:Feats.aspx?ID=1234",
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            license_type=LicenseType.ORC,
            attribution="Paizo Inc., ORC License",
            edition=Edition.PF2E,
            content="Content",
        )
        citation = source.to_citation()
        ref = ReferenceRecord(source=source, citation=citation)
        self.assertEqual(ref.source.record_id, ref.citation.record_id)
        self.assertFalse(ref.is_reserved)

    def test_reference_record_validates_consistency(self) -> None:
        source = SourceRecord(
            record_id="aon:Feats.aspx?ID=1234",
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            license_type=LicenseType.ORC,
            attribution="Paizo Inc., ORC License",
            edition=Edition.PF2E,
            content="Content",
        )
        # Mismatched edition
        bad_citation = Citation(
            provider=SourceProvider.ARCHIVES_OF_NETHYS,
            record_id="aon:Feats.aspx?ID=1234",
            title="Power Attack",
            source_version="Pathfinder Player Core (2023)",
            attribution="Paizo Inc.",
            edition="SF2e",
        )
        with self.assertRaises(ValueError):
            ReferenceRecord(source=source, citation=bad_citation)


if __name__ == "__main__":
    unittest.main()