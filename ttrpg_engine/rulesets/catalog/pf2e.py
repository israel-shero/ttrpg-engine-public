"""Publisher reference metadata for a pinned PF2e Remaster source."""

from . import RuleCatalog, RuleOrigin, RuleRecord

PF2E_REMASTER_CATALOG = RuleCatalog(
    [
        RuleRecord(
            rule_id="player-core",
            edition="pf2e-remaster",
            version="first-printing-fall-2024-errata",
            origin=RuleOrigin.EXTERNAL_REFERENCE,
            license="ORC for designated Licensed Material (reference metadata only)",
            source_url="https://store.paizo.com/pathfinder-player-core/",
            source_locator="Pathfinder Player Core, first printing",
            errata_date="2024-fall",
            errata_url="https://paizo.com/pathfinder/faq",
        )
    ]
)
