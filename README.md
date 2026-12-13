# TTRPG Engine — Remaster-only edition

A Python engine for auditable tabletop campaign mechanics.

This edition contains the runtime, migrations, and isolated tests. It does not
include hosted campaign data, operational runbooks, or agent dispatch tooling.

Requires Python 3.11 or later. To run the included tests in a Python environment
with pytest installed:

    python -m pytest -q

Original software is available under the Apache License 2.0. The Remaster
rules profile includes ORC Licensed Material; see [third-party notices](THIRD_PARTY_NOTICES.md).

This edition includes supported Remaster checks, ordinary melee combat,
magic, exploration and persistence, plus opt-in [Acrobat](docs/acrobat-pilot.md)
and [Bastion](docs/bastion-pilot.md) pilots. The [Player Core 2 coverage report](docs/player-core-2-coverage.md)
tracks reviewed mechanics and what is still missing.
Older rule modules and their matching
rehearsals are withheld. Start with a synthetic campaign; do not import a
private campaign database into this release preview.
