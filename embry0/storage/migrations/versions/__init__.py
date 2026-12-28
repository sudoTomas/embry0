"""Ordered PostgreSQL schema migrations split by version range (#901).

Add new migrations to the newest range module (or start a new range file and
append it to ``ALL_MIGRATIONS`` below). ``embry0.storage.migrations.runner``
re-exports ``MIGRATIONS`` from here.
"""

from __future__ import annotations

from embry0.storage.migrations.versions.m001_050 import MIGRATIONS_001_050
from embry0.storage.migrations.versions.m051_100 import MIGRATIONS_051_100
from embry0.storage.migrations.versions.m101_150 import MIGRATIONS_101_150
from embry0.storage.migrations.versions.m151_183 import MIGRATIONS_151_183
from embry0.storage.migrations.versions.m184_200 import MIGRATIONS_184_200

ALL_MIGRATIONS: list[tuple[int, str, str]] = [
    *MIGRATIONS_001_050,
    *MIGRATIONS_051_100,
    *MIGRATIONS_101_150,
    *MIGRATIONS_151_183,
    *MIGRATIONS_184_200,
]
