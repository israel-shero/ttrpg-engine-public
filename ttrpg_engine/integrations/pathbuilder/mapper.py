"""Pathbuilder edition mapper to PF2e Remaster character structures.

Maps Pathbuilder JSON structures to internal CharacterChoices, Inventory, and CastingState.
Preserves unknown fields and reports ambiguous mappings.
"""

from __future__ import annotations

import json
import zlib
from collections.abc import Mapping
from typing import Any

from ttrpg_engine.characters import (
    Ancestry,
    Armor,
    Attribute,
    Background,
    CharacterChoices,
    CharacterClass,
    DefenseRanks,
    Feat,
    Proficiency,
    Skill,
)
from ttrpg_engine.integrations.common.records import (
    Edition,
    EditionMismatch,
    EditionMapper,
    Field,
    InvalidRecord,
    NormalizedRecord,
    RawRecord,
    parse_json_object,
)
from ttrpg_engine.integrations.pathbuilder.parser import PBEX_MAGIC, PBEX_VERSION, WEB_SAVE_NAMESPACE
from ttrpg_engine.inventory import Account, Inventory, Item, Placement
from ttrpg_engine.rulesets.pf2e.magic import (
    CastingMode,
    CastingState,
    Tradition,
)


PB2E_SOURCE = Edition("pathfinder2e", "player-core")
PB2E_TARGET = Edition("pf2e-remaster", "player-core")


class PathbuilderEditionMapper(EditionMapper):
    """Maps Pathbuilder records to PF2e Remaster character structures."""

    def __init__(self, spell_catalog: Mapping[str, Any]) -> None:
        self._spells = spell_catalog

    def normalize(self, raw: RawRecord, target: Edition) -> NormalizedRecord:
        if target != PB2E_TARGET:
            raise EditionMismatch(f"unsupported target edition: {target}")
        if raw.external_id.namespace == WEB_SAVE_NAMESPACE:
            raise InvalidRecord("native web saves require build mapping before normalization")
        # Handle PBEX payload by decompressing
        payload = raw.payload
        if payload.startswith(PBEX_MAGIC):
            # Decompress PBEX to get JSON
            if len(payload) < 9:
                raise InvalidRecord("PBEX payload too small")
            if payload[4] != PBEX_VERSION:
                raise InvalidRecord(f"unsupported PBEX version: {payload[4]}")
            uncompressed_size = int.from_bytes(payload[5:9], "little")
            if uncompressed_size > 10 * 1024 * 1024:
                raise InvalidRecord("uncompressed size exceeds limit")
            try:
                payload = zlib.decompress(payload[9:])
            except zlib.error as exc:
                raise InvalidRecord("PBEX decompression failed") from exc
            if len(payload) != uncompressed_size:
                raise InvalidRecord("decompressed size mismatch")
        data = parse_json_object(payload)
        build = data.get("build")
        if not isinstance(build, dict):
            build = data

        fields: dict[str, Field] = {}
        unmapped: list[str] = []
        ambiguous: list[str] = []

        # Extract character identity
        char_id = build.get("id")
        if isinstance(char_id, str):
            fields["character_id"] = Field.from_value(char_id, "/build/id")
        else:
            unmapped.append("build.id")

        # Extract basic info
        for key in ("name", "level", "class", "ancestry", "background", "alignment", "deity", "size", "gender", "age"):
            value = build.get(key)
            if value is not None:
                fields[key] = Field.from_value(value, f"/build/{key}")
            else:
                unmapped.append(f"build.{key}")

        # Extract ability scores
        ability_scores = build.get("abilities")
        if isinstance(ability_scores, dict):
            for attr, score in ability_scores.items():
                if isinstance(score, (int, float)):
                    fields[f"ability.{attr}"] = Field.from_value(int(score), f"/build/abilities/{attr}")
                else:
                    ambiguous.append(f"build.abilities.{attr}")
        else:
            unmapped.append("build.abilities")

        # Extract skills
        skills = build.get("skills")
        if isinstance(skills, dict):
            for skill_name, skill_data in skills.items():
                if isinstance(skill_data, dict):
                    rank = skill_data.get("rank")
                    if isinstance(rank, str):
                        try:
                            prof = Proficiency[rank.upper()]
                            fields[f"skill.{skill_name}.rank"] = Field.from_value(prof.value, f"/build/skills/{skill_name}/rank")
                        except KeyError:
                            ambiguous.append(f"build.skills.{skill_name}.rank")
                    else:
                        ambiguous.append(f"build.skills.{skill_name}.rank")
                else:
                    ambiguous.append(f"build.skills.{skill_name}")
        else:
            unmapped.append("build.skills")

        # Extract feats
        feats = build.get("feats")
        if isinstance(feats, list):
            feat_ids = []
            for i, feat in enumerate(feats):
                if isinstance(feat, dict):
                    feat_id = feat.get("id") or feat.get("name")
                    if isinstance(feat_id, str):
                        feat_ids.append(feat_id)
                        fields[f"feat.{i}.id"] = Field.from_value(feat_id, f"/build/feats/{i}/id")
                    else:
                        ambiguous.append(f"build.feats.{i}.id")
                else:
                    ambiguous.append(f"build.feats.{i}")
            fields["feat_count"] = Field.from_value(len(feat_ids), "/build/feat_count")
        else:
            unmapped.append("build.feats")

        # Extract spells
        spells = build.get("spells")
        if isinstance(spells, dict):
            spell_list = []
            for tradition, tradition_spells in spells.items():
                if isinstance(tradition_spells, dict):
                    for rank_str, rank_spells in tradition_spells.items():
                        if isinstance(rank_spells, list):
                            for spell in rank_spells:
                                if isinstance(spell, dict):
                                    spell_id = spell.get("id") or spell.get("name")
                                    if isinstance(spell_id, str):
                                        spell_list.append(f"{tradition}:{rank_str}:{spell_id}")
            fields["spell_count"] = Field.from_value(len(spell_list), "/build/spell_count")
        else:
            unmapped.append("build.spells")

        # Extract inventory
        inventory = build.get("inventory")
        if isinstance(inventory, list):
            item_ids = []
            for i, item in enumerate(inventory):
                if isinstance(item, dict):
                    item_id = item.get("id") or item.get("name")
                    if isinstance(item_id, str):
                        item_ids.append(item_id)
                        fields[f"item.{i}.id"] = Field.from_value(item_id, f"/build/inventory/{i}/id")
            fields["item_count"] = Field.from_value(len(item_ids), "/build/item_count")
        else:
            unmapped.append("build.inventory")

        # Extract languages
        languages = build.get("languages")
        if isinstance(languages, list):
            fields["languages"] = Field.from_value(languages, "/build/languages")
        else:
            unmapped.append("build.languages")

        # Extract senses
        senses = build.get("senses")
        if isinstance(senses, list):
            fields["senses"] = Field.from_value(senses, "/build/senses")
        else:
            unmapped.append("build.senses")

        # Extract speed
        speed = build.get("speed")
        if isinstance(speed, dict):
            for speed_type, speed_value in speed.items():
                if isinstance(speed_value, (int, float)):
                    fields[f"speed.{speed_type}"] = Field.from_value(int(speed_value), f"/build/speed/{speed_type}")
                else:
                    ambiguous.append(f"build.speed.{speed_type}")
        else:
            unmapped.append("build.speed")

        # Extract AC
        ac = build.get("ac")
        if isinstance(ac, dict):
            fields["ac"] = Field.from_value(ac, "/build/ac")
        else:
            unmapped.append("build.ac")

        # Extract saves
        saves = build.get("saves")
        if isinstance(saves, dict):
            for save_name, save_data in saves.items():
                if isinstance(save_data, dict):
                    rank = save_data.get("rank")
                    if isinstance(rank, str):
                        fields[f"save.{save_name}.rank"] = Field.from_value(rank, f"/build/saves/{save_name}/rank")
                    else:
                        ambiguous.append(f"build.saves.{save_name}.rank")
                else:
                    ambiguous.append(f"build.saves.{save_name}")
        else:
            unmapped.append("build.saves")

        # Extract HP
        hp = build.get("hp")
        if isinstance(hp, dict):
            fields["hp"] = Field.from_value(hp, "/build/hp")
        else:
            unmapped.append("build.hp")

        # Extract resources (focus points, hero points, etc.)
        resources = build.get("resources")
        if isinstance(resources, dict):
            fields["resources"] = Field.from_value(resources, "/build/resources")
        else:
            unmapped.append("build.resources")

        # Extract custom notes
        notes = build.get("notes")
        if isinstance(notes, str) and notes:
            fields["notes"] = Field.from_value(notes, "/build/notes")
        elif notes is not None:
            ambiguous.append("build.notes")

        return NormalizedRecord(
            raw=raw,
            edition=target,
            fields=fields,
            unmapped=tuple(sorted(unmapped)),
            ambiguous=tuple(sorted(ambiguous)),
        )

    def to_character_choices(self, record: NormalizedRecord) -> CharacterChoices:
        """Convert normalized record to CharacterChoices (best-effort, may be incomplete)."""
        fields = record.fields

        # Get level
        level = 1
        if "level" in fields:
            try:
                level = int(json.loads(fields["level"].value_json))
            except (ValueError, TypeError):
                pass

        # Build ancestry (minimal)
        ancestry_id = "human"  # default
        if "ancestry" in fields:
            try:
                ancestry_id = json.loads(fields["ancestry"].value_json).lower()
            except (ValueError, TypeError):
                pass

        ancestry = Ancestry(
            option_id=ancestry_id,
            boosts=(frozenset({Attribute.STRENGTH, Attribute.DEXTERITY}), frozenset({Attribute.CONSTITUTION, Attribute.INTELLIGENCE})),
            flaws=(),
            hit_points=8,
            land_speed=25,
            senses=(),
            languages=("Common",),
        )

        # Build background
        background_id = "acolyte"
        if "background" in fields:
            try:
                background_id = json.loads(fields["background"].value_json).lower()
            except (ValueError, TypeError):
                pass

        background = Background(
            option_id=background_id,
            restricted_boost=frozenset({Attribute.WISDOM, Attribute.CHARISMA}),
        )

        # Build class
        class_id = "fighter"
        if "class" in fields:
            try:
                class_id = json.loads(fields["class"].value_json).lower()
            except (ValueError, TypeError):
                pass

        character_class = CharacterClass(
            option_id=class_id,
            key_attributes=frozenset({Attribute.STRENGTH, Attribute.DEXTERITY}),
            hit_points_per_level=10,
            defenses=DefenseRanks(
                fortitude=Proficiency.TRAINED,
                reflex=Proficiency.TRAINED,
                will=Proficiency.TRAINED,
                perception=Proficiency.TRAINED,
            ),
        )

        # Extract ability boosts from ability scores
        ability_modifiers = {}
        for attr in Attribute:
            key = f"ability.{attr.value.lower()}"
            if key in fields:
                try:
                    score = int(json.loads(fields[key].value_json))
                    ability_modifiers[attr] = (score - 10) // 2
                except (ValueError, TypeError):
                    ability_modifiers[attr] = 0

        # For level 1, we need to reconstruct boost selections
        # This is a best-effort approximation
        ancestry_boosts = (Attribute.STRENGTH, Attribute.DEXTERITY)
        background_boosts = (Attribute.WISDOM, Attribute.CHARISMA)
        class_boost = Attribute.STRENGTH
        free_boosts = (Attribute.CONSTITUTION, Attribute.INTELLIGENCE, Attribute.WISDOM, Attribute.CHARISMA)

        # Build skills
        skills = []
        for attr in Attribute:
            skill_key = f"skill.{attr.value.lower()}.rank"
            if skill_key in fields:
                try:
                    prof_value = int(json.loads(fields[skill_key].value_json))
                    prof = Proficiency(prof_value)
                    skills.append(Skill(skill_id=attr.value.lower(), attribute=attr, rank=prof))
                except (ValueError, TypeError):
                    pass

        # Build armor
        armor = Armor(rank=Proficiency.TRAINED, item_bonus=0, dexterity_cap=None)

        # Build feats (minimal)
        feats = []
        if "feat_count" in fields:
            try:
                feat_count = int(json.loads(fields["feat_count"].value_json))
                for i in range(feat_count):
                    feat_key = f"feat.{i}.id"
                    if feat_key in fields:
                        try:
                            feat_id = json.loads(fields[feat_key].value_json)
                            feats.append(Feat(feat_id=feat_id, minimum_level=1))
                        except (ValueError, TypeError):
                            pass
            except (ValueError, TypeError):
                pass

        return CharacterChoices(
            level=level,
            ancestry=ancestry,
            background=background,
            character_class=character_class,
            ancestry_boosts=ancestry_boosts,
            background_boosts=background_boosts,
            class_boost=class_boost,
            free_boosts=free_boosts,
            skills=tuple(skills),
            armor=armor,
            feats=tuple(feats),
        )

    def to_inventory(self, record: NormalizedRecord, owner_id: str) -> Inventory:
        """Convert normalized record to Inventory (best-effort)."""
        fields = record.fields
        items = []
        accounts = [Account(owner_id=owner_id, copper=0, strength=10, hands=2)]

        if "item_count" in fields:
            try:
                item_count = int(json.loads(fields["item_count"].value_json))
                for i in range(item_count):
                    item_key = f"item.{i}.id"
                    if item_key in fields:
                        try:
                            item_id = json.loads(fields[item_key].value_json)
                            items.append(Item(
                                item_id=item_id,
                                owner_id=owner_id,
                                kind_id=item_id,
                                quantity=1,
                                bulk_tenths=10,
                                placement=Placement.CARRIED,
                                hold_hands=1,
                                wearable=False,
                            ))
                        except (ValueError, TypeError):
                            pass
            except (ValueError, TypeError):
                pass

        return Inventory(accounts=tuple(accounts), items=tuple(items))

    def to_casting_state(self, record: NormalizedRecord) -> CastingState:
        """Convert normalized record to CastingState (best-effort)."""
        fields = record.fields

        # Default to non-caster
        tradition = Tradition.ARCANE
        mode = CastingMode.SPONTANEOUS
        level = 1

        if "class" in fields:
            try:
                class_id = json.loads(fields["class"].value_json).lower()
                if "wizard" in class_id:
                    tradition = Tradition.ARCANE
                    mode = CastingMode.PREPARED
                elif "cleric" in class_id:
                    tradition = Tradition.DIVINE
                    mode = CastingMode.PREPARED
                elif "sorcerer" in class_id:
                    tradition = Tradition.ARCANE
                    mode = CastingMode.SPONTANEOUS
                elif "druid" in class_id:
                    tradition = Tradition.PRIMAL
                    mode = CastingMode.PREPARED
                elif "bard" in class_id:
                    tradition = Tradition.OCCULT
                    mode = CastingMode.SPONTANEOUS
                else:
                    # Non-caster classes like Fighter
                    tradition = Tradition.ARCANE
                    mode = CastingMode.SPONTANEOUS
            except (ValueError, TypeError):
                pass

        return CastingState(
            tradition=tradition,
            mode=mode,
            level=level,
            slots=(),
            cantrips=frozenset(),
            focus_spells=frozenset(),
            focus_points=0,
            focus_maximum=0,
            repertoire=(),
            prepared_access=frozenset(),
            cantrip_limit=0,
            preparation_day=-1,
            refocused_through=-1,
        )
