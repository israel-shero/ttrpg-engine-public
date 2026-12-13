# PF2e Remaster casting

MAG-01 uses the existing `pf2e-remaster-1.0` rules identifier. Rules references
are *Pathfinder Player Core*, first printing, pp. 297–303 (casting, targets,
heightening, focus, and spell defense), pp. 400–401 (checks and degrees), and
p. 415 (disrupted actions), using the Remaster errata policy in the project
catalog. See [Player Core](https://store.paizo.com/pathfinder-player-core/),
[Paizo errata](https://paizo.com/pathfinder/faq), and the
[publisher's Remaster preview](https://downloads.paizo.com/RemasterCorePreview.pdf).

## Installed effects

A backend supplies an allowlist of implemented `Spell` definitions using
`SpellKind`, `Tradition`, `Defense`, and `Damage`. Tests exercise
single-creature, fixed-action spell attacks, basic saves, and explicitly
specified damage-only saves, with interval-based heightening and one immediate
damage type. The tests use synthetic spells. The module has no imported spell
text or general spell catalog. Install a definition only when this model can
represent its full effect. Other spells and variants must be left unavailable.
A valid cast can result in zero damage, including a miss, an applicable save
degree, or disruption.

## Trusted integration

`service.cast_spell` accepts a campaign-scoped trusted GM command. Use
`pf2e.cast-spell` with secret visibility, one target ID, and parameters
`entry_id`, `spell_id`, and `slot_id` (null for a cantrip or focus spell).
The backend fixes action/intent IDs and expected campaign revision before
resolving the command. It must authorize the actor, determine the caster's
entry and target from authoritative state, verify turn permissions, and compute
effective distance, eligibility and modifiers. This includes line of effect,
spell-specific restrictions, and attack penalties such as multiple attack
penalty. Only the backend may provide the spell definitions and interruption
decision. The command accepts no roll values, stats, range or interruption data.

The backend loads a `CastingCheckpoint` inside the transaction. The resource
and action revisions respectively indicate the campaign sequence included in
the supplied casting resources and encounter action budget. The adapter applies
any subsequent committed casting expenditures before resolving. Use a single
actor focus pool across entries. After an authorized preparation or Refocus
changes resources, start replay from the resulting checkpoint. The domain
functions implement the resource changes, while the backend must enforce the
rest, day, qualifying activity and world-time requirements, persist these changes,
and serialize them with casts. The default Refocus restores one point after a
qualifying interval of at least ten world minutes. Class-specific preparation
restrictions, restoration feats, and generation of build-dependent slot,
repertoire and focus grants belong to authoritative character rules.

A successful transaction commits the action expenditure, resource expenditure
and raw spell damage as event data, along with any check or damage roll receipt
and the cached command result. An interrupted cast commits its action and
resource expenditure with empty roll fields. Encounters and health reducers
must consume the committed event's expenditure and damage in sequence.
Damage mitigation, HP mutation, timed effects, interruption trigger evaluation,
and public projections require their respective backend integrations. Access
to the SQLite prototype and its event/receipt data belongs to trusted backend
code. Replay uses recorded fields without new random draws.
