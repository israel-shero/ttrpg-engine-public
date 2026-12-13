# Opt-in Acrobat pilot

The entry point is `ttrpg_engine.rulesets.pf2e.progression.acrobat`. Add
`ACROBAT_FEATURES` to a reviewed character progression catalog to opt in.
It does not add default feats, override a campaign's Free Archetype setting,
access the network, or migrate any saved character.

## A minimal example

```python
from ttrpg_engine.characters import Proficiency, RulesConfig
from ttrpg_engine.rulesets.pf2e.progression import (
    FREE_ARCHETYPE_SLOT, BuildFacts, LevelPlan, Progression, Selection,
)
from ttrpg_engine.rulesets.pf2e.progression.acrobat import (
    ACROBAT_DEDICATION, ACROBAT_FEATURES, acrobat_benefits,
)

facts = BuildFacts(skills=(("acrobatics", Proficiency.TRAINED),))
engine = Progression(
    ACROBAT_FEATURES, {1: LevelPlan(facts), 2: LevelPlan(facts)},
    RulesConfig(free_archetype=True),
)
progress = engine.advance(
    engine.start((), xp=1000),
    (Selection(FREE_ARCHETYPE_SLOT, ACROBAT_DEDICATION.ref),),
)
assert acrobat_benefits(engine, progress).acrobatics is Proficiency.EXPERT
```

For the demonstrated Free Archetype build, the pilot supports Acrobat
Dedication at level 2, Contortionist at 4, and Dodge Away at 6. Graceful Leaper
can use a regular skill feat slot from level 7. Later Free Archetype slots
still require legal choices in the caller's reviewed catalog; this is not a
complete 1–20 feat catalog. With Free Archetype disabled, the regular slot
kinds still apply. The Acrobatics rank progression, including master at 7
and legendary at 15, is computed from the current build without downgrading
higher reviewed ranks or modifying the base facts.

Another dedication remains locked until two distinct follow-up feats have
been acquired in the existing archetype. The pilot does not cover GM exceptions
to that requirement, shared archetype acquisitions, or class archetypes.
Derived abilities such as Quick Squeeze don't count as extra purchases.

## Using it at the table

`Progression.effective_facts` gives the projected Acrobatics rank to the
caller. `acrobat_benefits` exposes the four supported feat effects:
movement cost on a critical Tumble Through; Contortionist's Quick Squeeze,
full-speed qualification, and Escape opening; Dodge Away's typed AC bonus
and optional Step distance; and Graceful Leaper's skill choice.

These are small rules helpers, not automatic encounter handlers. The caller
still authorizes and spends actions/reactions, validates paths and jump
distances, tracks the target and expiration of an Escape opening, and
persists results if needed.

## Source and release boundary

The [Archives of Nethys archetype page](https://2e.aonprd.com/Archetypes.aspx?ID=236)
is useful for discovering options, but it includes both new and legacy
entries. The four included feat records are pinned to
[Player Core 2](https://store.paizo.com/pathfinder-player-core-2/), p. 183
(remastered first printing); each has its own reference URL and version.
The general dedication rules are from
[Player Core](https://2e.aonprd.com/Rules.aspx?ID=2127) and Free Archetype is
from [GM Core](https://2e.aonprd.com/Rules.aspx?ID=2751), p. 84. This pilot
does not copy the book text, any Archives of Nethys page, or feats from
legacy or mixed-license sources. See [notices](../THIRD_PARTY_NOTICES.md).
