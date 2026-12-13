# Player Core 2: whole-book coverage

Use one book as the **scope**, not as one import or one pull request.
The coverage command is offline and does not enable any rules:

```sh
python -m ttrpg_engine.rulesets.catalog.player_core_2
```

It draws the five reviewed Player Core 2 feat records from their actual
Acrobat and Bastion modules. Both modules are partial; no class or full
archetype is marked complete. Reactive Shield is listed as a dependency
from **Player Core**, not a sixth Player Core 2 feat.

## What to track for the whole book

| Area | What we can reuse | What still requires work |
| --- | --- | --- |
| Ancestries, heritages, backgrounds | Reviewed character choices, attributes and skill ranks | Source-specific selections, grants and prerequisite checks |
| Eight classes | Character progression, action economy, combat, resources | Versioned class progression tables and actual class abilities |
| Archetypes and feats | Selection, ranked prerequisites, dedication lockout, Acrobat and Bastion pilots | Later feats, new effects, and explicitly scoped combat automation |
| Spells and rituals | Single-target damage, attack/basic-save spell resolution | Non-damage, multi-target, timed and ritual mechanics |
| Equipment and alchemy | Item inventory, durability, damage and shield primitives | Exact item data, activation and consumable/temporary effects |

The [Archives of Nethys source index](https://2e.aonprd.com/Sources.aspx?ID=227)
gives useful discovery counts by category. Those counts can overlap and
are not a denominator for automation coverage. An archetype page can link
to feats from other books or legacy editions; check the individual entry
instead of treating the whole page as one licensed source.

## Recommended release order

1. **Character options that the engine can already express.** Add reviewed
   options and feat prerequisites in small packs, keep manual handling
   explicit, and record which parts are not automated.
2. **One class played from start to finish at low level.** Barbarian is a
   good first candidate: verify the build and test Rage, its duration and
   expiry, and how temporary HP and damage behave. Extend to higher levels
   only after the first character works end to end.
3. **Expand by reusable subsystem.** Use the next archetypes and classes to
   improve reaction timing, spell resources, and eventually alchemy and
   rituals. Add named rules as their effects become representable, not just
   because an index lists them.

## Release gate

Every shipped rule needs its exact book, printing and page, a stable version,
a check against the [applicable Paizo errata](https://paizo.com/pathfinder/faq),
and a license disposition. [Paizo publishes Player Core 2 under ORC](https://store.paizo.com/pathfinder-player-core-2/),
which is not an authorization to copy the whole book or import other source
licenses. Exclude reserved material and unrelated legacy records. Keep
publisher prose and images out of the runtime.

Separate **reference-only**, **manual GM resolution**, **partial runtime support**,
and **automated and tested**. Only claim the last when legal, illegal, and
boundary cases pass, state changes are correct, and persisted results can
be retried and replayed with the same rule version. Keep prior versions
readable; do not silently update older campaign history when errata changes.
