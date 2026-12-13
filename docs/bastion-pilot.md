# Bastion pilot: Reactive Shield

This is a single opt-in dedication and reaction, not the full archetype
catalog. It adapts only [Bastion Dedication](https://2e.aonprd.com/Feats.aspx?ID=6262)
from **Player Core 2, p. 187**, and the dedication's
[Reactive Shield grant](https://2e.aonprd.com/Feats.aspx?ID=4772) from
**Player Core, p. 140**. The prerequisite is
[Shield Block](https://2e.aonprd.com/Feats.aspx?ID=5212), **Player Core, p. 262**.
No legacy feats or rules-text downloads are included. See the
[ORC notice](../THIRD_PARTY_NOTICES.md).

## Opt-in and timing

1. Add `BASTION_FEATURES` from `ttrpg_engine.rulesets.pf2e.progression.bastion`
   to a reviewed progression catalog. A build can satisfy Shield Block
   through an owned `shield-block` feature, or the trusted
   `SHIELD_BLOCK_ENTITLEMENT` tag for a separately reviewed class grant.
   The level-2 dedication can use an ordinary class feat slot or an
   enabled Free Archetype slot.
2. Project the validated selection into the defender's trusted opening
   combat profile with `apply_bastion(engine, progress, profile)`. This
   does not give the defender a shield or Shield Block; those must already
   be in the GM's reviewed profile as applicable.
3. In a GM-owned melee Strike, pre-authorize Reactive Shield by passing
   `reactive_shield_actor=command.target_id` to `strike`. The pilot
   requires two opposing sides, a usable unraised shield, and an
   available reaction. It never activates on a preliminary miss.
4. On a preliminary hit, the reaction raises the shield and re-evaluates
   the same roll against the updated AC. Cover and shield circumstance
   bonuses don't stack. Only the final outcome rolls damage. The shield
   stays raised until the defender's next turn begins; the reaction is
   spent even if it doesn't change the attack's final degree. This pilot
   does not combine Reactive Shield and Shield Block on one Strike.

The decision is made before the roll by the trusted caller. There is no
new player-facing prompt, API parameter, or interrupt from an untrusted
client. The stored receipt keeps the triggering and final check from the
same die. Exact retries and replay do not draw again. New reaction
Strikes use a distinct event type; older engines must not replay them as
ordinary Strikes. Ordinary Strike commands retain their previous receipt
shape and idempotency fingerprint.

Bastion follow-up feats are not included yet. Use other verified options
or leave this pilot scoped to the dedication; it is not a complete plan
for subsequent Free Archetype slots.
