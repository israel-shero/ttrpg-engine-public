"""PF2e Remaster class features and exploration actions.

Implements campaign-critical features from verified rules:
- Fighter: Sudden Charge, Double Slice, Reactive Strike, shield actions
- Druid: order, familiar
- Exploration: Survival Track, Athletics Shove, Demoralize, stealth, Medicine

Mechanics reference Paizo's Pathfinder Player Core (first printing, Fall 2024
errata) and Pathfinder GM Core. No narrative assumptions; legal build context only.
"""

from ttrpg_engine.rulesets.pf2e.features.fighter import (
    DoubleSlice,
    FighterFeature,
    ReactiveStrike,
    ShieldBlock,
    ShieldRaise,
    SuddenCharge,
    double_slice_damage,
)
from ttrpg_engine.rulesets.pf2e.features.druid import (
    DruidFeature,
    DruidOrder,
    Familiar,
    HealLivingTarget,
    OrderType,
)
from ttrpg_engine.rulesets.pf2e.features.exploration import (
    AthleticsShove,
    Demoralize,
    ExplorationAction,
    MedicineAction,
    StealthAction,
    SurvivalTrack,
)

__all__ = [
    # Fighter
    "FighterFeature",
    "SuddenCharge",
    "DoubleSlice",
    "ReactiveStrike",
    "ShieldRaise",
    "ShieldBlock",
    "double_slice_damage",
    # Druid
    "DruidFeature",
    "DruidOrder",
    "OrderType",
    "Familiar",
    "HealLivingTarget",
    # Exploration
    "ExplorationAction",
    "SurvivalTrack",
    "AthleticsShove",
    "Demoralize",
    "StealthAction",
    "MedicineAction",
]