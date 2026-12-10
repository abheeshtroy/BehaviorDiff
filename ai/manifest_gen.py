"""Propose a starter manifest by reading a repository.

Writing the first manifest for an app is the slowest part of adopting
BehaviorDiff: you have to know the start command, the port, the health check,
which tables matter, and what workflows are worth running. All of that is
already in the repo. This module scans for it, hands the result to Claude, and
gets back a manifest a human can edit rather than write.

Two layers, deliberately split:

- `scan_repo` is pure text heuristics. No API, no network, no AI. It reads the
  Dockerfile, the routes, and the dataset references, and decides which
  database the app uses from the evidence each datastore adapter recognizes
  (DatastoreAdapter.onboarding), through the registry only.
- `generate_manifest` sends that context to Claude and returns YAML. The model
  proposes workflows, observed datasets and normalization; the database
  section's type, seed and name are then set by code from the scan, whatever
  the model wrote there. AI proposes, deterministic code decides.

The generated manifest is a draft, not a verdict. It is validated on the way
out, but a manifest that fails validation is still returned — the user is going
to open the file either way, and a near-miss they can fix beats an error that
leaves them with nothing. Nothing in the comparison path calls into this module.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import anthropic
import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field

from ai.scaffold import extract_routes_from_diff
from engine.datastores._onboarding import env_reads
from engine.datastores.base import LocationHint, OnboardingSignals
from engine.datastores.registry import adapter_names, get_adapter
from engine.manifest import Manifest, ManifestError, parse_manifest

log = structlog.get_logger(__name__)

MODEL = "claude-sonnet-4-6"
MAX_TOKENS = 4096

# Directories that never hold app source but do hold enough files to dominate a
# scan. Matched on the directory name at any depth.
SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        ".next",
        "target",
    }
)

# Route declarations are recognized per-language by ai.scaffold; these are the
# languages it knows how to read.
ROUTE_EXTENSIONS = frozenset({".py", ".js", ".ts", ".rb", ".go"})

# Source files read for database evidence, env var reads and dataset names.
SOURCE_EXTENSIONS = ROUTE_EXTENSIONS | {
    ".mjs", ".cjs", ".jsx", ".tsx", ".java", ".kt", ".php", ".rs", ".cs", ".ex", ".exs",
}
# Config files that may hold a connection URL, besides .env* files.
CONFIG_SUFFIXES = frozenset({".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".json", ".properties"})

# A file this large is generated, vendored, or a data dump — not something whose
# route declarations we need.
MAX_FILE_BYTES = 512_000

# Route-handler source is sent to Claude verbatim so it can read the real request
# schemas and DB queries. These caps keep that from blowing up the prompt: each
# file is truncated to MAX_ROUTE_SOURCE_LINES lines, and all of them together
# stay within MAX_ROUTE_SOURCE_BYTES (UTF-8, after truncation). When the budget
# can't fit every file, files that declare a body-taking route go first.
MAX_ROUTE_SOURCE_LINES = 500
MAX_ROUTE_SOURCE_BYTES = 96 * 1024
# Methods whose request body the model has to read from the handler source.
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
# The chosen seed file goes into the prompt so workflows can use values that
# exist in it (real SKUs, ids): its first SEED_EXCERPT_LINES lines or
# SEED_EXCERPT_BYTES bytes, whichever is smaller.
SEED_EXCERPT_LINES = 200
SEED_EXCERPT_BYTES = 16 * 1024

# Paths an app is likely to expose purely to say "I'm up". Matched as suffixes so
# a prefixed route like /api/health is recognized too.
HEALTH_SUFFIXES = (
    "/health",
    "/healthz",
    "/healthcheck",
    "/ready",
    "/readyz",
    "/live",
    "/livez",
    "/ping",
    "/status",
)

_EXPOSE = re.compile(r"^\s*EXPOSE\s+(?P<port>\d{1,5})", re.IGNORECASE | re.MULTILINE)
_DOCKER_ENTRY = re.compile(
    r"^\s*(?P<directive>CMD|ENTRYPOINT)\s+(?P<rest>.+?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)

# --port 8000 / --port=8000 / -p 8000, as passed to uvicorn, gunicorn, rails, etc.
_PORT_FLAG = re.compile(r"(?:--port|-p)[=\s]+(?P<port>\d{1,5})\b")
# PORT=8000, port: 8000, "port": 8000 — env files, compose, and config literals.
_PORT_ASSIGN = re.compile(r"""["']?\bport\b["']?\s*[=:]\s*["']?(?P<port>\d{1,5})\b""", re.IGNORECASE)
# app.listen(3000) — Express and friends.
_PORT_LISTEN = re.compile(r"\.listen\s*\(\s*(?P<port>\d{1,5})\b")

# Test code is never evidence of the app's database: an app's tests may well
# use another, lighter database. These directories, at any depth, and these
# file names.
_TEST_DIRS = frozenset({"tests", "test", "spec", "__tests__"})
_TEST_FILE = re.compile(r"^(?:test_.*\.py|.*_test\.py|.*_test\.go|conftest\.py|.*\.(?:test|spec)\.[^.]+)$")

# Where dependencies are declared. requirements files for development or
# tests are left out with the rest of the test code.
_REQUIREMENTS = re.compile(r"^requirements.*\.txt$")
_DEV_REQUIREMENTS = re.compile(r"dev|test", re.IGNORECASE)
# Dependency groups that are not the running app's: [dev-packages],
# devDependencies, poetry's dev/test groups, optional-dependencies.dev.
_DEV_GROUPS = frozenset({"dev", "test", "tests", "testing", "lint", "docs", "development"})
_COMPOSE_FILE = re.compile(r"^(?:docker-)?compose(?:\.[\w.-]+)?\.ya?ml$")
_COMPOSE_IMAGE = re.compile(r"""^\s*image\s*:\s*['"]?(?P<image>[^'"\s#]+)""")
# A requirement's name: "httpx[http2]>=0.27" -> "httpx".
_REQUIREMENT_NAME = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")
_GO_REQUIRE = re.compile(r"^\s*(?:require\s+)?(?P<name>[\w.-]+\.[\w.-]+/\S+)\s+v\S+")
_GEM = re.compile(r"""^\s*gem\s+['"](?P<name>[\w.-]+)['"]""")
_GEM_GROUP = re.compile(r"^\s*group\b(?P<groups>.*)\bdo\b")
_GEM_END = re.compile(r"^\s*end\b")

# A connection URL's text, from its scheme to the next quote or space.
_URL_TOKEN = re.compile(r"""[^\s'"`<>]*""")

# JSON files that are never a seed, whatever a seed's suffix.
_NOT_SEEDS = frozenset(
    {"package.json", "package-lock.json", "composer.json", "jsconfig.json", "app.json", "vercel.json",
     "renovate.json", "manifest.json", "behaviordiff.json"}
)

# Long TODO comments are wrapped to this width.
_TODO_WIDTH = 100


class ManifestGenerationError(RuntimeError):
    """Raised when the API call fails or returns nothing usable."""


class Evidence(BaseModel):
    """One thing in the repository that says an app uses a database."""

    model_config = ConfigDict(extra="forbid")

    file: str
    line: int
    # What was found: "dependency <name>", "image <name>", "URL <url>", or the
    # matching import or call for weak evidence.
    detail: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line} ({self.detail})"


class DatabaseCandidate(BaseModel):
    """A database.type with evidence for it. Strong evidence decides; weak only suggests."""

    model_config = ConfigDict(extra="forbid")

    type: str
    strong: list[Evidence] = Field(default_factory=list)
    weak: list[Evidence] = Field(default_factory=list)


class DatabaseDecision(BaseModel):
    """Which database the generated manifest uses, decided by code from the scan.

    type is None when the scan found no database or could not choose between
    several; the manifest then has no database section, and todos says why.
    """

    model_config = ConfigDict(extra="forbid")

    type: str | None = None
    # True when the type was chosen from strong evidence; False when only weak
    # evidence pointed at it (todos then asks to confirm it).
    confirmed: bool = False
    candidates: list[DatabaseCandidate] = Field(default_factory=list)
    seed: str | None = None
    # A literal database name the code uses, which database.name is set to.
    name: str | None = None
    location_hints: list[LocationHint] = Field(default_factory=list)
    # The env vars the engine sets for this database that the app reads.
    env_names_read: list[str] = Field(default_factory=list)
    # Written as "# TODO:" comments above the database section.
    todos: list[str] = Field(default_factory=list)


class RepoContext(BaseModel):
    """What a scan of the repository could determine without asking anyone.

    Every field is best-effort. An empty list or a None means "not found", never
    "not there" — a framework the heuristics don't recognize looks exactly like
    an app with no routes.
    """

    model_config = ConfigDict(extra="forbid")

    dockerfile: str | None = None
    routes: list[str] = Field(default_factory=list)
    # Dataset names (tables, collections) the source refers to, found through
    # the chosen database's dataset_patterns (every candidate's, when none was
    # chosen).
    datasets: list[str] = Field(default_factory=list)
    # Files in a seed format of the chosen database (of any, when none was chosen).
    seed_files: list[str] = Field(default_factory=list)
    database: DatabaseDecision = Field(default_factory=DatabaseDecision)
    app_port: int | None = None
    start_command: str | None = None
    healthcheck_candidates: list[str] = Field(default_factory=list)
    # The start of the chosen seed file (database.seed), capped at
    # SEED_EXCERPT_LINES lines or SEED_EXCERPT_BYTES bytes; None when there is
    # no seed file to read. seed_truncated says whether the cap cut it short.
    seed_excerpt: str | None = None
    seed_truncated: bool = False
    # filepath -> file contents, for files that declared at least one route.
    # Sent to Claude so it can read the actual request schemas and DB queries
    # rather than guess them from the route path alone.
    route_source_files: dict[str, str] = Field(default_factory=dict)
    # filepath -> the routes it declares, for route-declaring files whose source
    # did not fit MAX_ROUTE_SOURCE_BYTES. The model is told not to invent a
    # request body for those routes.
    route_source_omitted: dict[str, list[str]] = Field(default_factory=dict)
    # Files in route_source_files whose source was cut to fit
    # MAX_ROUTE_SOURCE_BYTES, because no route file fit whole. Their source is
    # partial, but they are not in route_source_omitted.
    route_source_cut: list[str] = Field(default_factory=list)


def _as_context_diff(text: str) -> str:
    """Reshape file contents into something the diff scanners will read whole.

    `ai.scaffold` parses diffs: it drops lines starting with `-` and strips the
    marker off lines starting with `+`. Prefixing every line with a space makes
    each one a context line, so the scanners see the file exactly as written
    instead of silently dropping any line that happens to start with a hyphen.
    """
    return "".join(f" {line}\n" for line in text.splitlines())


def _dedupe(values: list[str]) -> list[str]:
    """Drop duplicates, keeping first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _valid_port(raw: str) -> int | None:
    try:
        port = int(raw)
    except ValueError:
        return None
    return port if 0 < port <= 65535 else None


def _read_text(path: Path) -> str | None:
    """Read a source file, or return None if it isn't one we can scan.

    Oversized, binary, and unreadable files are skipped rather than raised on:
    this is a survey of a repo we know nothing about, and one unreadable file
    should not cost the user the other thousand.
    """
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            log.debug("scan_file_skipped", path=str(path), reason="too large")
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        log.debug("scan_file_skipped", path=str(path), reason=str(exc))
        return None


def _walk_source_files(repo: Path) -> list[Path]:
    """Collect scannable files under `repo`, skipping vendored directories."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        # Pruning dirnames in place is what stops os.walk from descending.
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for filename in sorted(filenames):
            found.append(Path(dirpath) / filename)
    return found


def _truncate_source(text: str, max_bytes: int | None = None) -> str:
    """Keep the first MAX_ROUTE_SOURCE_LINES lines, marking any that were dropped.

    With max_bytes, keep only as many of those lines as fit in max_bytes (UTF-8)
    together with the marker.
    """
    lines = text.splitlines()
    if len(lines) <= MAX_ROUTE_SOURCE_LINES and (
        max_bytes is None or len(text.encode("utf-8")) <= max_bytes
    ):
        return text
    kept = lines[:MAX_ROUTE_SOURCE_LINES]
    if max_bytes is not None:
        # The marker is longest when every line is dropped; reserving that much
        # keeps the result within max_bytes whatever is kept.
        room = max_bytes - len(f"\n# ... truncated {len(lines)} more line(s) ...".encode("utf-8"))
        used = 0
        fitting = 0
        for line in kept:
            size = len(line.encode("utf-8")) + (1 if fitting else 0)
            if used + size > room:
                break
            used += size
            fitting += 1
        kept = kept[:fitting]
    dropped = len(lines) - len(kept)
    kept.append(f"# ... truncated {dropped} more line(s) ...")
    return "\n".join(kept)


def _takes_body(route: str) -> bool:
    """Whether a "METHOD /path" route is one whose request body matters."""
    return route.split(" ", 1)[0].upper() in BODY_METHODS


def _select_route_sources(
    candidates: list[tuple[str, str, list[str]]],
) -> tuple[dict[str, str], dict[str, list[str]], list[str]]:
    """Fit route-file sources into MAX_ROUTE_SOURCE_BYTES.

    `candidates` is (filepath, full source, routes) in scan order; each source
    is cut to MAX_ROUTE_SOURCE_LINES lines first. Files with a POST, PUT or
    PATCH route are considered first, then the rest, each group in scan order;
    a file that doesn't fit the remaining budget is left out and later, smaller
    ones may still fit.

    Some source is always sent when there is a candidate: if no file fits whole,
    the first one in priority order is cut to fit the budget, so the model is
    never left with every route's source withheld.

    Returns the sent sources (in scan order), the left-out files with their
    routes (in scan order), and the files that were sent cut to the budget.
    """
    truncated = [_truncate_source(source) for _, source, _ in candidates]
    by_priority = sorted(
        range(len(candidates)),
        key=lambda i: (not any(_takes_body(r) for r in candidates[i][2]), i),
    )
    remaining = MAX_ROUTE_SOURCE_BYTES
    chosen: dict[int, str] = {}
    for i in by_priority:
        size = len(truncated[i].encode("utf-8"))
        if size <= remaining:
            chosen[i] = truncated[i]
            remaining -= size
    cut: list[str] = []
    if not chosen and by_priority:
        first = by_priority[0]
        chosen[first] = _truncate_source(candidates[first][1], MAX_ROUTE_SOURCE_BYTES)
        cut.append(candidates[first][0])
    sent = {path: chosen[i] for i, (path, _, _) in enumerate(candidates) if i in chosen}
    omitted = {path: routes for i, (path, _, routes) in enumerate(candidates) if i not in chosen}
    return sent, omitted, cut


def _seed_excerpt(path: Path) -> tuple[str, bool] | None:
    """The first SEED_EXCERPT_LINES lines or SEED_EXCERPT_BYTES bytes of a seed file, whichever is smaller.

    Returns (excerpt, truncated), or None when the file can't be read as text.
    A cut by size drops the partial line it ends in. Read straight from disk,
    so a seed too large for the scan (MAX_FILE_BYTES) still gives its start.
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(SEED_EXCERPT_BYTES + 1)
    except OSError as exc:
        log.debug("seed_excerpt_skipped", path=str(path), reason=str(exc))
        return None
    if b"\x00" in head:
        log.debug("seed_excerpt_skipped", path=str(path), reason="binary")
        return None
    cut_by_size = len(head) > SEED_EXCERPT_BYTES
    if cut_by_size:
        head = head[:SEED_EXCERPT_BYTES]
        head = head[: head.rfind(b"\n") + 1]  # drop the partial last line
    text = head.decode("utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    cut_by_lines = len(lines) > SEED_EXCERPT_LINES
    if cut_by_lines:
        text = "".join(lines[:SEED_EXCERPT_LINES])
    return text, cut_by_size or cut_by_lines


def _is_test_code(relative: str) -> bool:
    path = PurePosixPath(relative)
    return bool(_TEST_DIRS & set(path.parts[:-1])) or bool(_TEST_FILE.match(path.name))


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _first_line_naming(text: str, name: str) -> int:
    """The first line that mentions name, for a dependency read from a parsed file."""
    for number, line in enumerate(text.splitlines(), start=1):
        if name.lower() in line.lower():
            return number
    return 1


def _normalize_dependency(name: str) -> str:
    return name.split("[", 1)[0].strip().lower().replace("_", "-")


def _requirement_name(spec: str) -> str | None:
    match = _REQUIREMENT_NAME.match(spec)
    return match.group("name") if match else None


def _toml_dependencies(text: str, filename: str) -> list[str]:
    """Dependency names in a pyproject.toml or Pipfile, leaving out development groups."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        log.debug("scan_file_skipped", path=filename, reason=f"invalid TOML: {exc}")
        return []
    names: list[str] = []
    if filename == "Pipfile":
        names.extend(data.get("packages", {}))
        return names
    project = data.get("project", {})
    names.extend(filter(None, map(_requirement_name, project.get("dependencies", []))))
    for group, specs in project.get("optional-dependencies", {}).items():
        if group.lower() not in _DEV_GROUPS:
            names.extend(filter(None, map(_requirement_name, specs)))
    poetry = data.get("tool", {}).get("poetry", {})
    names.extend(name for name in poetry.get("dependencies", {}) if name.lower() != "python")
    for group, table in poetry.get("group", {}).items():
        if group.lower() not in _DEV_GROUPS:
            names.extend(table.get("dependencies", {}))
    return names


def _declared_dependencies(relative: str, text: str) -> list[tuple[str, int]]:
    """(dependency name, line) for each dependency a dependency file declares for the running app.

    An empty list for a file that declares none or is not a dependency file.
    """
    filename = PurePosixPath(relative).name
    found: list[tuple[str, int]] = []
    if _REQUIREMENTS.match(filename):
        if _DEV_REQUIREMENTS.search(filename):
            return []
        for number, line in enumerate(text.splitlines(), start=1):
            line = line.split("#", 1)[0]
            if line.strip().startswith("-"):
                continue
            if name := _requirement_name(line):
                found.append((name, number))
    elif filename in ("pyproject.toml", "Pipfile"):
        found = [(name, _first_line_naming(text, name)) for name in _toml_dependencies(text, filename)]
    elif filename == "package.json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            log.debug("scan_file_skipped", path=relative, reason=f"invalid JSON: {exc}")
            return []
        if not isinstance(data, dict):
            return []
        for section in ("dependencies", "peerDependencies", "optionalDependencies"):
            for name in data.get(section) or {}:
                found.append((name, _first_line_naming(text, f'"{name}"')))
    elif filename == "go.mod":
        for number, line in enumerate(text.splitlines(), start=1):
            if "// indirect" in line:
                continue
            if match := _GO_REQUIRE.match(line):
                found.append((match.group("name"), number))
    elif filename == "Gemfile":
        in_dev_group = False
        for number, line in enumerate(text.splitlines(), start=1):
            if match := _GEM_GROUP.match(line):
                in_dev_group = bool(re.search(r":(?:test|development)\b", match.group("groups")))
            elif _GEM_END.match(line):
                in_dev_group = False
            elif (match := _GEM.match(line)) and not in_dev_group:
                found.append((match.group("name"), number))
    return [(_normalize_dependency(name), number) for name, number in found]


def _compose_images(text: str) -> list[tuple[str, int]]:
    """(image without its tag or digest, line) for each image a compose file runs."""
    images: list[tuple[str, int]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if match := _COMPOSE_IMAGE.match(line):
            image = match.group("image").split("@", 1)[0]
            repository, _, tag = image.rpartition(":")
            if repository and "/" not in tag:
                image = repository
            images.append((image.lower(), number))
    return images


def _seed_suffixes() -> frozenset[str]:
    """Every seed format some adapter accepts."""
    return frozenset(
        suffix.lower() for name in adapter_names() for suffix in get_adapter(name).onboarding().seed_suffixes
    )


def _extract_datasets(texts: Iterable[str], patterns: Iterable[re.Pattern[str]]) -> list[str]:
    datasets: list[str] = []
    patterns = list(patterns)
    for text in texts:
        for pattern in patterns:
            for match in pattern.finditer(text):
                datasets.append(match.group("dataset"))
    return _dedupe(datasets)


def _extract_start_command(dockerfile: str) -> str | None:
    """Pull a runnable command out of a Dockerfile's CMD/ENTRYPOINT.

    Handles both exec form (`CMD ["uvicorn", "app:app"]`) and shell form
    (`CMD uvicorn app:app`). When a Dockerfile has both directives they are
    joined, which is what Docker does for an exec-form ENTRYPOINT. Line
    continuations are not followed — the result feeds a prompt, and a truncated
    command Claude can correct beats a parser per Dockerfile dialect.
    """
    entrypoint: str | None = None
    cmd: str | None = None

    for match in _DOCKER_ENTRY.finditer(dockerfile):
        rest = match.group("rest").strip()
        if rest.startswith("["):
            try:
                parts = json.loads(rest)
            except json.JSONDecodeError:
                continue
            if not isinstance(parts, list) or not all(isinstance(p, str) for p in parts):
                continue
            value = " ".join(parts).strip()
        else:
            value = rest

        if not value:
            continue
        # Later directives win, matching Docker's own last-one-wins behavior.
        if match.group("directive").upper() == "ENTRYPOINT":
            entrypoint = value
        else:
            cmd = value

    if entrypoint and cmd:
        return f"{entrypoint} {cmd}"
    return entrypoint or cmd


def _extract_port(dockerfile: str | None, start_command: str | None, sources: list[str]) -> int | None:
    """Find the port the app listens on, most trustworthy source first.

    EXPOSE is a declaration and beats everything. The start command is next: a
    `--port` flag is what actually gets passed. Config literals come last, since
    a `port:` key in some unrelated YAML is easy to mistake for the app's own.
    """
    if dockerfile:
        match = _EXPOSE.search(dockerfile)
        if match and (port := _valid_port(match.group("port"))):
            return port

    for text in (start_command, dockerfile):
        if text and (match := _PORT_FLAG.search(text)) and (port := _valid_port(match.group("port"))):
            return port

    for text in sources:
        for pattern in (_PORT_LISTEN, _PORT_ASSIGN):
            if (match := pattern.search(text)) and (port := _valid_port(match.group("port"))):
                return port

    return None


def _healthcheck_candidates(routes: list[str]) -> list[str]:
    """Pick out the routes that look like liveness endpoints.

    Routes arrive as "METHOD /path"; candidates come back as bare paths, which is
    what the manifest's `healthcheck` field takes.
    """
    candidates: list[str] = []
    for route in routes:
        _, _, path = route.partition(" ")
        path = path.strip()
        if not path:
            continue
        normalized = path.rstrip("/").lower() or "/"
        if any(normalized.endswith(suffix) for suffix in HEALTH_SUFFIXES):
            candidates.append(path)
    return _dedupe(candidates)


@dataclass
class _RepoFiles:
    """The files a scan reads, by role. Test code is in none of them."""

    sources: dict[str, str] = field(default_factory=dict)
    # .env* and config files, read for connection URLs.
    configs: dict[str, str] = field(default_factory=dict)
    dependencies: list[tuple[str, str, int]] = field(default_factory=list)  # (file, name, line)
    images: list[tuple[str, str, int]] = field(default_factory=list)  # (file, image, line)
    # Every file not in a skipped directory and not test code, in walk order.
    paths: list[str] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)


def _matches(patterns: Iterable[re.Pattern[str]], value: str) -> bool:
    return any(pattern.fullmatch(value) for pattern in patterns)


def _candidate(name: str, signals: OnboardingSignals, files: _RepoFiles) -> DatabaseCandidate:
    """Everything in the repository that says the app uses database.type name."""
    strong: list[Evidence] = []
    for path, dependency, line in files.dependencies:
        if _matches(signals.dependency_patterns, dependency):
            strong.append(Evidence(file=path, line=line, detail=f"dependency {dependency}"))
    for path, image, line in files.images:
        if _matches(signals.image_patterns, image):
            strong.append(Evidence(file=path, line=line, detail=f"image {image}"))
    for path, text in {**files.sources, **files.configs}.items():
        for pattern in signals.url_patterns:
            for match in pattern.finditer(text):
                url = match.group(0) + _URL_TOKEN.match(text, match.end()).group(0)
                if ":memory:" in url:
                    continue
                strong.append(Evidence(file=path, line=_line_of(text, match.start()), detail=f"URL {url}"))
    weak: list[Evidence] = []
    for path, text in files.sources.items():
        for pattern in signals.weak_patterns:
            for match in pattern.finditer(text):
                weak.append(Evidence(file=path, line=_line_of(text, match.start()), detail=match.group(0).strip()))
    strong.sort(key=lambda e: (e.file, e.line))
    weak.sort(key=lambda e: (e.file, e.line))
    return DatabaseCandidate(type=name, strong=strong, weak=weak)


def _seed_files(paths: Iterable[str], suffixes: Iterable[str]) -> list[str]:
    suffixes = tuple(suffix.lower() for suffix in suffixes)
    return [
        path
        for path in paths
        if path.lower().endswith(suffixes)
        and PurePosixPath(path).name not in _NOT_SEEDS
        and not PurePosixPath(path).name.startswith(("tsconfig", "."))
        and not _COMPOSE_FILE.match(PurePosixPath(path).name)
    ]


def _choose_seed(candidates: list[str]) -> str | None:
    """The seed among files of an accepted format: one named like a seed first, then the shallowest."""
    if not candidates:
        return None
    order = {path: index for index, path in enumerate(candidates)}
    return min(
        candidates,
        key=lambda path: ("seed" not in PurePosixPath(path).name.lower(), path.count("/"), order[path]),
    )


def _evidence_list(evidence: list[Evidence]) -> str:
    return ", ".join(str(item) for item in evidence)


def _decide_database(files: _RepoFiles) -> tuple[DatabaseDecision, list[re.Pattern[str]], list[str]]:
    """Choose database.type from the evidence every registered adapter recognizes.

    Exactly one database with strong evidence is chosen. With no strong
    evidence, exactly one with weak evidence is chosen, to be confirmed.
    Anything else (no evidence, or several databases) chooses none: the
    manifest gets no database section and a TODO naming every candidate.

    Also returns the dataset patterns and seed suffixes to scan with: the
    chosen database's, or every candidate's (every adapter's, with none).
    """
    candidates: list[DatabaseCandidate] = []
    for name in adapter_names():
        candidate = _candidate(name, get_adapter(name).onboarding(), files)
        if candidate.strong or candidate.weak:
            candidates.append(candidate)

    strong = [c for c in candidates if c.strong]
    weak = [c for c in candidates if c.weak]
    chosen: DatabaseCandidate | None = None
    confirmed = False
    if len(strong) == 1:
        chosen, confirmed = strong[0], True
    elif not strong and len(weak) == 1:
        chosen = weak[0]

    if chosen is None:
        todos: list[str] = []
        listed = strong or weak
        if not listed:
            todos.append(
                "no database was detected (no driver dependency, compose image or connection URL for any of: "
                f"{', '.join(adapter_names())}), so there is no database section. If the app keeps state in a "
                "database, add one."
            )
        else:
            kind = "strong" if strong else "only weak"
            todos.append(
                f"database.type not set: {len(listed)} databases have {kind} evidence, and the scan does not "
                "guess between them. Add a database section for the one the app keeps its state in."
            )
            for candidate in listed:
                evidence = candidate.strong or candidate.weak
                todos.append(f"candidate {candidate.type}: {_evidence_list(evidence)}")
        surveyed = [get_adapter(c.type).onboarding() for c in listed] or [
            get_adapter(name).onboarding() for name in adapter_names()
        ]
        patterns = [p for signals in surveyed for p in signals.dataset_patterns]
        suffixes = _dedupe([s for signals in surveyed for s in signals.seed_suffixes])
        return DatabaseDecision(candidates=candidates, todos=todos), patterns, suffixes

    adapter = get_adapter(chosen.type)
    signals = adapter.onboarding()
    todos = []
    if not confirmed:
        todos.append(
            f"confirm database.type {chosen.type}: it was chosen only from {_evidence_list(chosen.weak)}, "
            "which is common in apps that keep their state elsewhere (tests, caches, scripts)."
        )

    seed_candidates = _seed_files(files.paths, signals.seed_suffixes)
    seed = _choose_seed(seed_candidates)
    if seed is None:
        seed = signals.default_seed
        todos.append(
            f"no seed file ({', '.join(signals.seed_suffixes)}) was found; create {seed} with the data every "
            "run starts from."
        )
    elif "seed" not in PurePosixPath(seed).name.lower():
        others = [path for path in seed_candidates if path != seed]
        todos.append(
            f"confirm {seed} is the seed every run starts from"
            + (f" (other candidates: {', '.join(others)})" if others else "")
            + "."
        )

    hints = adapter.location_hints(files.sources)
    for hint in hints:
        todos.append(f"{hint.file}:{hint.line} {hint.message}.")
    names = _dedupe([hint.database_name for hint in hints if hint.database_name])
    name: str | None = None
    if len(names) == 1:
        name = names[0]
    elif len(names) > 1:
        todos.append(
            f"the code names several databases ({', '.join(names)}); set database.name to the one the "
            "workflows use, or make the app read the name from its env var."
        )

    reads = {env for text in files.sources.values() for env in env_reads(text)}
    env_names_read = [env for env in signals.env_names if env in reads]
    if signals.env_names and not env_names_read:
        todos.append(
            f"the app reads none of the env vars the engine sets for {adapter.label} "
            f"({', '.join(signals.env_names)}), so each version may not reach its own database. Read one "
            "of them, unless the app reads them in a way the scan can't see (a settings class, say)."
        )

    decision = DatabaseDecision(
        type=chosen.type,
        confirmed=confirmed,
        candidates=candidates,
        seed=seed,
        name=name,
        location_hints=hints,
        env_names_read=env_names_read,
        todos=todos,
    )
    return decision, list(signals.dataset_patterns), list(signals.seed_suffixes)


def scan_repo(repo_path: str) -> RepoContext:
    """Collect app context from a repository without calling any API.

    Walks the tree once, reading each file at most once, and reports the
    Dockerfile, routes, datasets, seed files, port, start command, health
    check candidates, and the database decision. A repo with nothing
    recognizable yields an empty RepoContext rather than an error.
    """
    repo = Path(repo_path)
    if not repo.is_dir():
        raise ManifestGenerationError(f"not a directory: {repo_path}")

    dockerfile: str | None = None
    routes: list[str] = []
    port_sources: list[str] = []
    route_candidates: list[tuple[str, str, list[str]]] = []
    files = _RepoFiles()

    for path in _walk_source_files(repo):
        relative = path.relative_to(repo).as_posix()
        suffix = path.suffix.lower()
        name = path.name
        is_dockerfile = name == "Dockerfile" or name.startswith("Dockerfile.")
        test_code = _is_test_code(relative)
        if not test_code:
            files.paths.append(relative)

        is_source = suffix in SOURCE_EXTENSIONS
        is_config = name.startswith(".env") or suffix in CONFIG_SUFFIXES
        is_dependency_file = bool(_REQUIREMENTS.match(name)) or name in (
            "pyproject.toml", "Pipfile", "package.json", "go.mod", "Gemfile",
        )
        # Seed files are read for dataset names.
        is_data = suffix in _seed_suffixes()
        if not (is_dockerfile or is_source or is_config or is_dependency_file or is_data):
            continue

        text = _read_text(path)
        if text is None:
            continue

        if is_dockerfile:
            # First one wins, and os.walk reaches the root before any subdirectory,
            # so a root Dockerfile beats a service-level one.
            if dockerfile is None:
                dockerfile = text
            continue

        if suffix in ROUTE_EXTENSIONS:
            file_routes = extract_routes_from_diff(_as_context_diff(text))
            routes.extend(file_routes)
            port_sources.append(text)
            # Keep the source of route-declaring files so the prompt can show
            # Claude the real request schemas, not just paths; which of them
            # fit the byte budget is decided once the walk is done.
            if file_routes:
                route_candidates.append((relative, text, file_routes))

        if test_code:
            continue
        files.texts[relative] = text
        if is_source:
            files.sources[relative] = text
        if is_config:
            files.configs[relative] = text
        if is_dependency_file:
            files.dependencies.extend((relative, dep, line) for dep, line in _declared_dependencies(relative, text))
        if _COMPOSE_FILE.match(name):
            files.images.extend((relative, image, line) for image, line in _compose_images(text))

    decision, dataset_patterns, seed_suffixes = _decide_database(files)
    seed_files = _seed_files(files.paths, seed_suffixes)
    dataset_texts = [files.texts[p] for p in files.paths if p in files.sources or p in seed_files]

    routes = _dedupe(routes)
    route_source_files, route_source_omitted, route_source_cut = _select_route_sources(route_candidates)
    start_command = _extract_start_command(dockerfile) if dockerfile else None
    seed = None
    if decision.seed is not None and (repo / decision.seed).is_file():
        seed = _seed_excerpt(repo / decision.seed)

    context = RepoContext(
        dockerfile=dockerfile,
        routes=routes,
        datasets=_extract_datasets(dataset_texts, dataset_patterns),
        seed_files=seed_files,
        database=decision,
        app_port=_extract_port(dockerfile, start_command, port_sources),
        start_command=start_command,
        healthcheck_candidates=_healthcheck_candidates(routes),
        route_source_files=route_source_files,
        route_source_omitted=route_source_omitted,
        route_source_cut=route_source_cut,
        seed_excerpt=seed[0] if seed else None,
        seed_truncated=seed[1] if seed else False,
    )
    log.info(
        "repo_scanned",
        repo=str(repo),
        has_dockerfile=context.dockerfile is not None,
        routes=len(context.routes),
        datasets=len(context.datasets),
        seed_files=len(context.seed_files),
        database_type=decision.type,
        database_confirmed=decision.confirmed,
        database_candidates=[c.type for c in decision.candidates],
        app_port=context.app_port,
        route_source_files=len(context.route_source_files),
        route_source_omitted=list(context.route_source_omitted),
        route_source_cut=context.route_source_cut,
        seed_excerpt=context.seed_excerpt is not None,
        seed_truncated=context.seed_truncated,
    )
    return context


def _system_prompt() -> str:
    schema = json.dumps(Manifest.model_json_schema(), indent=2)
    return (
        "You are the onboarding step of BehaviorDiff, a differential testing "
        "engine. BehaviorDiff runs two versions of an application under identical "
        "conditions, executes the same workflows against both, and compares what "
        "it observes: HTTP responses, database state, outbound HTTP "
        "calls, logs, and latency.\n\n"
        "Everything the engine knows about an app comes from its manifest. Your "
        "job is to read a scan of a repository and write a complete starter "
        "manifest for it, so the user edits YAML instead of writing it from "
        "scratch.\n\n"
        "The manifest is a YAML document that must validate against this JSON "
        "schema:\n\n"
        f"{schema}\n\n"
        "Section guidance:\n"
        "- app: name, start (the command that runs the server in the foreground, "
        "bound to 0.0.0.0), port, healthcheck (an absolute path that returns 200 "
        "when the app is up), and dockerfile. Use the scanned start command and "
        "port when they are given. If no health endpoint was found, choose the "
        "cheapest existing GET route rather than inventing one.\n"
        "- database: the code chooses the database, not you. After you answer, "
        "the scan sets database.type, seed and name from what it found in the "
        "repository, replacing whatever you wrote for them. When the user message "
        "names a database, include a database section and propose "
        "observe_datasets from the datasets given: the ones the app writes to, "
        "whose contents a behavioral change would show up in. Skip migration "
        "bookkeeping. When it names none, omit the database section.\n"
        "- outbound: include it only if the scan shows calls to an external HTTP "
        "service. Mock responses are keyed 'METHOD /path'.\n"
        "- compare: use the base_ref and target_ref you are given, and '.' for repo.\n"
        "- workflows: between 3 and 6, covering the app's main routes. Each is a "
        "name and an ordered list of HTTP steps. A step has method (uppercase "
        "verb), path (absolute, may contain {variable} placeholders), body (the "
        "JSON request body, omitted when there is none), and capture (a mapping "
        "of variable name to a JSONPath expression rooted at the response body, "
        'e.g. {"cart_id": "$.cart_id"}, omitted when the step captures nothing). '
        "A value captured by an earlier step is substituted into any later step "
        "by wrapping its name in braces, in the path or anywhere in the body. "
        "Only reference a variable an earlier step in the same workflow captured. "
        "Cover the happy path and at least one error path. Every workflow must "
        "run against a freshly seeded database, so start from whatever creation "
        "step it needs rather than assuming a record exists beyond the seed. When "
        "the user message shows the seed file, use values that exist in it (real "
        "SKUs, product ids, user names, discount codes) wherever a request names an "
        "existing record, never placeholders like 'SKU-123' or 'example'.\n"
        "- normalize: ignore_fields and uuid_fields take field-path patterns like "
        "'*.created_at'. Suppress the fields that will differ on every run — "
        "timestamps, generated ids — so real differences stand out.\n"
        "- Field paths: ignore_fields, uuid_fields, normalize.unordered_lists and "
        "database.unordered_lists use the engine's own path syntax, which is neither "
        "JSONPath nor SQL. A path is dot-joined key names relative to the document "
        "(a response body, a database record), with '[*]' for every element of a "
        "list and '*' for any run of characters: '*.created_at', 'order_id', "
        "'items[*].sku', 'meta.tags', 'lines'. Never start a path with '$': write "
        "'lines', not '$.lines'. Never use SQL JSON operators: write 'meta.tags', not "
        "'meta->tags' or \"meta->>'tags'\". No empty segments ('a..b', '.a'). Only "
        "capture selectors in workflow steps are JSONPath.\n\n"
        "Use only the routes you are given. Do not invent an endpoint that is not "
        "in the route list. Where the scan is silent, choose a conservative "
        "default and mark it with a YAML comment beginning '# TODO:' so the user "
        "knows what to check.\n\n"
        "Respond with the YAML document and nothing else — no prose, no markdown "
        "fences."
    )


def _user_message(
    context: RepoContext,
    base_ref: str,
    target_ref: str,
    pr_description: str | None,
) -> str:
    parts: list[str] = []
    if pr_description:
        parts.append(f"PR description:\n{pr_description}")

    parts.append(f"Git refs to compare:\n- base_ref: {base_ref}\n- target_ref: {target_ref}")

    if context.dockerfile:
        parts.append(f"Dockerfile:\n{context.dockerfile}")
    else:
        parts.append(
            "Dockerfile: none was found. Infer the app section from the routes "
            "below and mark each guess with a '# TODO:' comment."
        )

    if context.start_command:
        parts.append(f"Start command from the Dockerfile:\n{context.start_command}")
    if context.app_port is not None:
        parts.append(f"Detected port: {context.app_port}")

    if context.routes:
        parts.append("Routes found:\n" + "\n".join(f"- {r}" for r in context.routes))
    else:
        parts.append(
            "Routes: none were detected. The app may use a framework the scanner "
            "does not recognize. Propose a minimal manifest with placeholder "
            "workflows and mark them with '# TODO:' comments."
        )

    if context.healthcheck_candidates:
        parts.append(
            "Health endpoint candidates:\n"
            + "\n".join(f"- {p}" for p in context.healthcheck_candidates)
        )

    decision = context.database
    if decision.type is not None:
        adapter = get_adapter(decision.type)
        parts.append(
            f"Database (decided by the scan): {adapter.label}, database.type {decision.type}, "
            f"seed {decision.seed}. Include a database section."
        )
        if context.seed_excerpt is not None:
            note = (
                f"\n(Truncated: only the first {SEED_EXCERPT_LINES} lines or {SEED_EXCERPT_BYTES // 1024} KB, "
                "whichever is smaller, are shown.)"
                if context.seed_truncated else ""
            )
            parts.append(
                f"Seed file {decision.seed}: every workflow runs against a database seeded with it. "
                "Use values that exist in it (real SKUs, ids, names, codes) in request bodies and paths "
                f"instead of placeholders.{note}\n```\n{context.seed_excerpt.rstrip()}\n```"
            )
        if context.datasets:
            parts.append("Datasets referenced:\n" + "\n".join(f"- {d}" for d in context.datasets))
        else:
            parts.append(
                "Datasets: none were detected. Leave observe_datasets out, so every dataset "
                "is observed, and mark that with a '# TODO:' comment."
            )
    else:
        parts.append("Database: the scan decided on none. Omit the database section.")

    if context.route_source_files:
        blocks = [
            "## Source code of route handlers\n\n"
            "These files contain the route definitions. Use them to determine the "
            "exact request body schemas, response formats, and database "
            "interactions for each endpoint."
        ]
        for filepath, source in context.route_source_files.items():
            blocks.append(f"### {filepath}\n```python\n{source}\n```")
        parts.append("\n\n".join(blocks))

    if context.route_source_omitted:
        # A route also declared in a file that was sent has visible source.
        seen = {
            route
            for source in context.route_source_files.values()
            for route in extract_routes_from_diff(_as_context_diff(source))
        }
        unseen = _dedupe(
            [r for routes in context.route_source_omitted.values() for r in routes if r not in seen]
        )
        if unseen:
            parts.append(
                "## Routes whose handler source was left out\n\n"
                "The source of these files did not fit in this message: "
                + ", ".join(context.route_source_omitted)
                + ". They declare these routes:\n"
                + "\n".join(f"- {r}" for r in unseen)
                + "\n\nDo not include any of these routes in a workflow at all, because "
                "you cannot see what they accept."
            )

    return "\n\n".join(parts)


_TOP_LEVEL_KEY = re.compile(r"^[^\s#-]")
_DATABASE_KEY = re.compile(r"^database\s*:")
# Where the database section goes when the model wrote none: before the first of these.
_AFTER_DATABASE = ("outbound", "compare", "workflows", "normalize")


class _IndentedDumper(yaml.SafeDumper):
    """Indents a list under its key, as hand-written manifests do."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> None:
        return super().increase_indent(flow, False)


def _todo_lines(todos: list[str]) -> list[str]:
    lines: list[str] = []
    for todo in todos:
        wrapped = textwrap.wrap(todo, width=_TODO_WIDTH - len("# TODO: "), break_long_words=False, break_on_hyphens=False)
        lines.append(f"# TODO: {wrapped[0]}")
        lines.extend(f"#   {rest}" for rest in wrapped[1:])
    return lines


def _model_database(manifest_yaml: str) -> dict[str, Any]:
    """The model's database section, if its YAML parses and has one."""
    try:
        data = yaml.safe_load(manifest_yaml)
    except yaml.YAMLError:
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("database"), dict):
        return {}
    return data["database"]


def apply_database_decision(manifest_yaml: str, decision: DatabaseDecision) -> str:
    """Replace the model's database section with the one the scan decided.

    database.type, seed and name come from the decision; of what the model
    wrote, only its proposals are kept (observe_datasets, unordered_lists and
    the settle timings). With no decided type the section is removed. Either
    way the decision's TODOs are written as comments where the section is.
    Everything else in the document, comments included, is left as it was.
    """
    lines = manifest_yaml.splitlines()
    proposed = _model_database(manifest_yaml)

    start = next((i for i, line in enumerate(lines) if _DATABASE_KEY.match(line)), None)
    if start is not None:
        end = next((i for i in range(start + 1, len(lines)) if _TOP_LEVEL_KEY.match(lines[i])), len(lines))
        # Comments and blank lines at the end belong to whatever comes next.
        while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
            end -= 1
        # Comments right above it were the model's notes on its own database section.
        while start > 0 and lines[start - 1].startswith("#"):
            start -= 1
    else:
        start = next(
            (i for i, line in enumerate(lines) if any(re.match(rf"^{key}\s*:", line) for key in _AFTER_DATABASE)),
            len(lines),
        )
        end = start

    section = _todo_lines(decision.todos)
    if decision.type is not None:
        database: dict[str, Any] = {"type": decision.type}
        if decision.name is not None:
            database["name"] = decision.name
        database["seed"] = decision.seed
        for key in ("observe_datasets", "unordered_lists", "settle_timeout", "settle_interval"):
            if key in proposed:
                database[key] = proposed[key]
        section.extend(
            yaml.dump(
                {"database": database}, Dumper=_IndentedDumper, sort_keys=False, default_flow_style=False
            ).splitlines()
        )
    if section:
        if start > 0 and lines[start - 1].strip():
            section.insert(0, "")
        if end < len(lines) and lines[end].strip():
            section.append("")
    return "\n".join([*lines[:start], *section, *lines[end:]]) + "\n"


def _response_text(response: object) -> str:
    """Concatenate the text blocks of a Messages API response."""
    blocks = getattr(response, "content", None) or []
    text = "".join(
        block.text for block in blocks if getattr(block, "type", None) == "text"
    )
    if not text.strip():
        raise ManifestGenerationError(
            "Claude returned no text content; nothing to use as a manifest"
        )
    return text


def _strip_code_fence(text: str) -> str:
    """Tolerate a ```yaml fence around the document even though we asked for none."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines[1:]).strip()


def manifest_problem(manifest_yaml: str) -> tuple[str, str] | None:
    """Why a generated manifest doesn't validate, as (stage, error), or None when it does.

    stage is "yaml" (it doesn't parse) or "schema" (it parses but the manifest
    is invalid: a path in JSONPath rather than the engine's syntax, say).
    """
    try:
        data = yaml.safe_load(manifest_yaml)
    except yaml.YAMLError as exc:
        return "yaml", str(exc)
    if data is None:
        return "yaml", "document is empty"
    try:
        parse_manifest(data, source="<generated manifest>")
    except ManifestError as exc:
        return "schema", str(exc)
    return None


def _validate(manifest_yaml: str) -> None:
    """Parse the generated YAML, logging rather than raising on failure.

    The caller returns this YAML either way. A manifest that nearly validates is
    worth more to someone about to open it in an editor than an exception that
    leaves them with an empty file, so a failure here is reported, not fatal.
    """
    problem = manifest_problem(manifest_yaml)
    if problem is not None:
        stage, error = problem
        log.warning("generated_manifest_invalid", stage=stage, error=error)
        return

    manifest = parse_manifest(yaml.safe_load(manifest_yaml), source="<generated manifest>")
    log.info(
        "generated_manifest_valid",
        app=manifest.app.name,
        workflows=len(manifest.workflows),
    )


def generate_manifest(
    repo_path: str,
    base_ref: str = "main",
    target_ref: str = "HEAD",
    pr_description: str | None = None,
) -> str:
    """Scan a repository and return a starter manifest as YAML.

    The YAML is validated before it is returned, but an invalid document is
    still returned — with the failure logged — so the user gets a file to fix
    rather than nothing at all.

    Raises ManifestGenerationError if the repo can't be scanned or the API call
    fails.
    """
    context = scan_repo(repo_path)

    log.info(
        "manifest_generation_start",
        repo=repo_path,
        base_ref=base_ref,
        target_ref=target_ref,
        routes=len(context.routes),
        datasets=len(context.datasets),
        database_type=context.database.type,
        has_pr_description=pr_description is not None,
    )

    try:
        response = anthropic.Anthropic().messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=_system_prompt(),
            messages=[
                {
                    "role": "user",
                    "content": _user_message(context, base_ref, target_ref, pr_description),
                }
            ],
        )
    except anthropic.AnthropicError as exc:
        raise ManifestGenerationError(f"Anthropic API call failed: {exc}") from exc

    manifest_yaml = apply_database_decision(_strip_code_fence(_response_text(response)), context.database)
    _validate(manifest_yaml)
    log.info("manifest_generated", bytes=len(manifest_yaml))
    return manifest_yaml
