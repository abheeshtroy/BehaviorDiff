"""Onboarding patterns shared by more than one adapter (see DatastoreAdapter.onboarding).

How SQL source names its tables is the same for every SQL engine, so the
Postgres, MySQL and SQLite adapters all use SQL_DATASET_PATTERNS; and every
adapter whose location_hints looks for a literal location needs to know when
a line takes its value from an env var instead.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping

_IDENT = r"[`\"\[]?(?P<dataset>[A-Za-z_]\w*)[`\"\]]?"

# How source names a SQL table: raw SQL statements, then ORM and migration
# declarations. Each has a group named "dataset".
SQL_DATASET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"\bINSERT\s+(?:OR\s+\w+\s+)?INTO\s+{_IDENT}", re.IGNORECASE),
    re.compile(rf"\bUPDATE\s+{_IDENT}\s+SET\b", re.IGNORECASE),
    # Anchored on SELECT so a Python `from x import y` isn't read as a table.
    re.compile(rf"\bSELECT\b.*?\bFROM\s+{_IDENT}", re.IGNORECASE),
    re.compile(rf"\bDELETE\s+FROM\s+{_IDENT}", re.IGNORECASE),
    re.compile(
        rf"\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_IDENT}",
        re.IGNORECASE,
    ),
    re.compile(rf"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?{_IDENT}", re.IGNORECASE),
    # SQLAlchemy declarative: __tablename__ = "orders"
    re.compile(r"""__tablename__\s*=\s*['"](?P<dataset>[A-Za-z_]\w*)['"]"""),
    # Django: class Meta: db_table = "orders"
    re.compile(r"""\bdb_table\s*=\s*['"](?P<dataset>[A-Za-z_]\w*)['"]"""),
    # SQLAlchemy Core: Table("orders", metadata, ...)
    re.compile(r"""\bTable\s*\(\s*['"](?P<dataset>[A-Za-z_]\w*)['"]"""),
    # Alembic / Rails / Knex migrations: create_table("orders"), create_table :orders
    re.compile(r"""\bcreate_table\s*[(\s]\s*[:'"](?P<dataset>[A-Za-z_]\w*)['"]?"""),
    # Query builders: knex.table("orders"), db.table("orders")
    re.compile(r"""\.\s*table\s*\(\s*['"](?P<dataset>[A-Za-z_]\w*)['"]"""),
)

# A read of an environment variable, in the languages the scanner reads.
ENV_READ = re.compile(
    r"""(?:
        \bos\.environ\s*(?:\.get\s*\(|\[)\s*['"](?P<py>\w+)['"]       # os.environ.get("X") / os.environ["X"]
      | \bos\.getenv\s*\(\s*['"](?P<getenv>\w+)['"]                   # os.getenv("X")
      | \bprocess\.env(?:\.(?P<node>\w+)|\[\s*['"](?P<nodeb>\w+)['"]) # process.env.X / process.env["X"]
      | \bos\.(?:Getenv|LookupEnv)\s*\(\s*"(?P<go>\w+)"                # os.Getenv("X")
      | \bENV(?:\.fetch\s*\(|\[)\s*['"](?P<rb>\w+)['"]                 # ENV["X"] / ENV.fetch("X")
      | \bSystem\.getenv\s*\(\s*"(?P<java>\w+)"                        # System.getenv("X")
    )""",
    re.VERBOSE,
)


def env_reads(text: str) -> Iterator[str]:
    """The names of the env vars text reads."""
    for match in ENV_READ.finditer(text):
        yield next(value for value in match.groups() if value)


def reads_env(line: str) -> bool:
    """Whether line takes something from an env var (a literal on it is then only a default)."""
    return ENV_READ.search(line) is not None


def literal_hits(
    sources: Mapping[str, str], pattern: re.Pattern[str]
) -> Iterator[tuple[str, int, re.Match[str]]]:
    """(file, 1-based line, match) for each match of pattern on a line that reads no env var."""
    for path, text in sources.items():
        for number, line in enumerate(text.splitlines(), start=1):
            if reads_env(line):
                continue
            for match in pattern.finditer(line):
                yield path, number, match
