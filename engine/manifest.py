"""Manifest parser: reads and validates the BehaviorDiff manifest YAML.

The manifest is the single source of truth the engine reads to know how to
build, run, and observe an app under test. Nothing about a specific app is
hardcoded here — every detail comes from the parsed manifest.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import structlog
import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from engine.datastores.base import DEFAULT_DATABASE_NAME
from engine.datastores.registry import adapter_names, get_adapter

_HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}

log = structlog.get_logger(__name__)


class ManifestError(Exception):
    """Raised when a manifest fails to load or validate."""


# The engine's field-path syntax, for ignore_fields, uuid_fields and the
# unordered_lists of normalize and database: dot-joined key names relative to
# the document (a response body, a record), "[*]" for every element of a list
# or "[N]" for one, and "*" for any run of characters ("*.id", "meta.tags",
# "lines[*].codes"). Not JSONPath, not SQL JSON operators.
_SQL_JSON_OPERATOR = re.compile(r"\s*->>?\s*(?:'([^']*)'|([^.\s'>-]*))")


def corrected_path(path: str) -> str:
    """path rewritten in the engine's dotted star form: no "$", no "->"/"->>", no empty segments."""
    fixed = _SQL_JSON_OPERATOR.sub(lambda m: "." + (m.group(1) if m.group(1) is not None else m.group(2)), path.strip())
    if fixed.startswith("$.."):
        fixed = "*." + fixed[3:]  # JSONPath's descent to any depth: what "*." matches
    elif fixed.startswith("$"):
        fixed = fixed[1:]
    segments = [segment for segment in fixed.split(".") if segment]
    return ".".join(segments)


def check_path(path: str) -> str:
    """Return path if it is in the engine's dotted star form; raise ValueError showing the corrected form."""
    stripped = path.strip()
    if stripped == "$" or stripped.startswith(("$.", "$[")):
        problem = "is JSONPath"
    elif "->" in stripped:
        problem = "uses a SQL JSON operator"
    elif any(not segment for segment in stripped.split(".")):
        problem = "has an empty segment"
    else:
        return path
    corrected = corrected_path(stripped)
    if not corrected:
        raise ValueError(
            f"{path!r} {problem}: the engine's paths are relative to the document, so the whole "
            "document has no path; name the fields inside it (\"*.id\", \"items\")"
        )
    raise ValueError(
        f"{path!r} {problem}; the engine's paths are dotted and relative to the document, with "
        f'"[*]" for list elements and "*" for any run of characters: use "{corrected}"'
    )


class StrictModel(BaseModel):
    """Base model that rejects unknown fields so typos fail loudly."""

    model_config = ConfigDict(extra="forbid")


class AppConfig(StrictModel):
    name: str
    start: str
    port: StrictInt = Field(gt=0, le=65535)
    healthcheck: str
    dockerfile: str = "Dockerfile"

    @field_validator("name", "start", "healthcheck")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("healthcheck")
    @classmethod
    def healthcheck_is_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError(f"must start with '/', got {value!r}")
        return value


# A database.type: the name of a datastore adapter in engine.datastores.registry,
# which is the only place that lists them (see CONTRIBUTING.md). Kept as a name
# for importers; it is a plain string, validated against the registry.
DatabaseType = str


class DatabaseConfig(StrictModel):
    # The supported names are also given to the JSON schema, so a generated
    # manifest (ai/manifest_gen.py) knows them.
    type: DatabaseType = Field(json_schema_extra={"enum": adapter_names()})
    seed: str
    # The database the app and the engine use inside each version's server.
    # Only an adapter that can run a database of another name accepts one
    # (DatastoreAdapter.validate_database_name); the rest take only the default.
    name: str = DEFAULT_DATABASE_NAME
    # The image the database runs from; absent uses the adapter's default
    # image. Other images of the same database may work; the README lists the
    # ones each adapter is tested with.
    image: str | None = None
    # Datasets (tables, for a SQL engine) to snapshot. Absent or empty observes
    # every keyed user dataset in the connected database/schema (see
    # DatastoreObserver.discover_datasets).
    observe_datasets: list[str] = Field(default_factory=list)
    # Before each after-snapshot, the observed datasets are read repeatedly until
    # two consecutive reads match, so writes an app makes after answering (a
    # background task, a queue consumer) have landed. settle_interval is the
    # wait between reads — a write that comes later than that after the
    # previous change is not waited for. settle_timeout caps the whole wait; 0
    # takes a single snapshot, as before settling existed.
    settle_timeout: float = Field(default=5.0, ge=0)
    settle_interval: float = Field(default=0.25, gt=0)
    # Record lists whose order carries no meaning: dataset name -> paths
    # relative to a record, in star form ("tags", "meta.tags",
    # "lines[*].codes"). Their elements are always matched as a bag. The
    # database counterpart of normalize.unordered_lists: calibration finds such
    # lists on its own when their order varies across identical runs; declare
    # the ones it can't see vary (calibration_runs of 1, say). A mapping rather
    # than "dataset.path" strings, because a dataset name may itself contain
    # dots (a document store's collection, say).
    unordered_lists: dict[str, list[str]] = Field(default_factory=dict)

    @field_validator("type")
    @classmethod
    def type_has_an_adapter(cls, value: str) -> str:
        supported = adapter_names()
        if value not in supported:
            raise ValueError(
                f"unsupported database type {value!r}; supported types: {', '.join(supported)}"
            )
        return value

    @field_validator("image")
    @classmethod
    def image_not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("image must not be blank; omit it to use the default image")
        return value

    @field_validator("observe_datasets")
    @classmethod
    def datasets_not_blank(cls, value: list[str]) -> list[str]:
        for dataset in value:
            if not dataset.strip():
                raise ValueError("observe_datasets entries must not be blank")
        return value

    @field_validator("unordered_lists")
    @classmethod
    def unordered_lists_not_blank(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        for dataset, paths in value.items():
            if not dataset.strip():
                raise ValueError("unordered_lists dataset names must not be blank")
            for path in paths:
                if not path.strip():
                    raise ValueError(f"unordered_lists[{dataset!r}] entries must not be blank")
                try:
                    check_path(path)
                except ValueError as exc:
                    raise ValueError(f"unordered_lists[{dataset!r}]: {exc}") from None
        return value

    @model_validator(mode="after")
    def name_is_one_the_adapter_runs(self) -> "DatabaseConfig":
        get_adapter(self.type).validate_database_name(self.name)
        return self

    @model_validator(mode="after")
    def unordered_lists_name_observed_datasets(self) -> "DatabaseConfig":
        """A dataset named in unordered_lists must be observed.

        With observe_datasets set that is known now, so an unknown name is an
        error. Without it the datasets are discovered at run time, and the
        pipeline warns about any name discovery didn't find.
        """
        if self.observe_datasets:
            unknown = sorted(set(self.unordered_lists) - set(self.observe_datasets))
            if unknown:
                raise ValueError(
                    f"unordered_lists names datasets that observe_datasets does not list: {unknown}"
                )
        return self


class MockResponse(StrictModel):
    status: StrictInt = Field(ge=100, le=599)
    body: Any = None


class OutboundService(StrictModel):
    name: str
    base_url: str
    # The env var this app already reads for the service's URL — PAYMENT_URL,
    # STRIPE_BASE, whatever it happens to be. Left unset, the orchestrator
    # falls back to a name derived from the service name, which only an app
    # written against BehaviorDiff would read.
    env_var: str | None = None
    mock_responses: dict[str, MockResponse] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("base_url")
    @classmethod
    def base_url_has_scheme(cls, value: str) -> str:
        if not (value.startswith("http://") or value.startswith("https://")):
            raise ValueError(f"must start with http:// or https://, got {value!r}")
        return value

    @field_validator("mock_responses")
    @classmethod
    def mock_response_keys_are_method_and_path(
        cls, value: dict[str, MockResponse]
    ) -> dict[str, MockResponse]:
        for key in value:
            parts = key.split(" ", 1)
            if len(parts) != 2:
                raise ValueError(
                    f"mock_responses key {key!r} must be in the form 'METHOD /path'"
                )
            method, path = parts
            if method.upper() not in _HTTP_METHODS:
                raise ValueError(
                    f"mock_responses key {key!r} has unknown HTTP method {method!r}"
                )
            if not path.startswith("/"):
                raise ValueError(
                    f"mock_responses key {key!r} must have a path starting with '/'"
                )
        return value


class OutboundConfig(StrictModel):
    services: list[OutboundService] = Field(min_length=1)


class CompareConfig(StrictModel):
    base_ref: str
    target_ref: str
    repo: str = "."

    @field_validator("base_ref", "target_ref", "repo")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class WorkflowStep(StrictModel):
    method: str
    path: str
    body: Any = None
    capture: dict[str, str] | None = None

    @field_validator("method")
    @classmethod
    def method_is_known_verb(cls, value: str) -> str:
        upper = value.upper()
        if upper not in _HTTP_METHODS:
            raise ValueError(
                f"unknown HTTP method {value!r}, expected one of {sorted(_HTTP_METHODS)}"
            )
        return upper

    @field_validator("path")
    @classmethod
    def path_is_absolute(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError(f"must start with '/', got {value!r}")
        return value


class Workflow(StrictModel):
    name: str
    steps: list[WorkflowStep] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def name_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value


class NormalizeConfig(StrictModel):
    ignore_fields: list[str] = Field(default_factory=list)
    # Paths of identifier fields: values each version may generate for itself,
    # compared through a one-to-one mapping rather than literally. Values that
    # look like UUIDs are identifiers wherever they sit; list a field here when
    # its ids don't look like UUIDs ("ord_8f3k2").
    uuid_fields: list[str] = Field(default_factory=list)
    numeric_tolerance: StrictFloat = Field(default=0.0, ge=0.0)
    # Response lists whose order carries no meaning, as body-relative paths in
    # star form ("orders", "data.items[*].tags"). Their elements are matched as
    # a bag. Calibration finds such lists on its own when their order varies
    # across identical runs; declare the ones it can't see vary.
    unordered_lists: list[str] = Field(default_factory=list)
    # Deprecated: records are matched by identity, never by position, so their
    # order never matters. Still accepted so existing manifests load; ignored.
    ignore_record_order: list[str] = Field(default_factory=list)
    # How many times the workflows run against each version, counting the
    # comparison run itself. Fields that vary across those identical runs are
    # nondeterministic and are suppressed alongside ignore_fields. 1 turns
    # calibration off: one run per version, rules only.
    calibration_runs: StrictInt = Field(default=3, ge=1)

    # The run's datastore adapter's identifier shape (identifier_pattern), set
    # from database.type when the manifest is validated. Not a manifest field:
    # recognizing more shapes as identifiers widens what a one-run comparison
    # can bind away, so only the adapter whose ids have that shape adds it.
    _identifier_pattern: re.Pattern[str] | None = PrivateAttr(default=None)

    @property
    def identifier_pattern(self) -> re.Pattern[str] | None:
        """Plain strings of this shape are identifiers in this run, besides UUIDs and uuid_fields."""
        return self._identifier_pattern

    @field_validator("ignore_fields", "uuid_fields", "unordered_lists")
    @classmethod
    def paths_in_the_engine_s_syntax(cls, value: list[str]) -> list[str]:
        for path in value:
            check_path(path)
        return value

    @field_validator("ignore_record_order")
    @classmethod
    def ignore_record_order_is_deprecated(cls, value: list[str]) -> list[str]:
        if value:
            log.warning(
                "normalize.ignore_record_order is deprecated and has no effect: records are matched "
                "by identity, so their order never matters; remove it from the manifest",
                datasets=value,
            )
        return value


class Manifest(StrictModel):
    app: AppConfig
    database: DatabaseConfig | None = None
    outbound: OutboundConfig | None = None
    compare: CompareConfig
    workflows: list[Workflow] = Field(min_length=1)
    normalize: NormalizeConfig = Field(default_factory=NormalizeConfig)

    # Where this manifest was read from, when it came from a file. Private so
    # it stays out of the YAML surface (a `source_path:` key in a manifest is
    # still an unknown field) and out of model_dump.
    _source_path: Path | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def identifiers_take_the_adapter_s_shape(self) -> "Manifest":
        """The run's adapter says which plain strings, if any, are identifiers besides UUIDs."""
        if self.database is not None:
            self.normalize._identifier_pattern = get_adapter(self.database.type).identifier_pattern()
        return self

    @model_validator(mode="after")
    def workflow_names_are_unique(self) -> "Manifest":
        seen: set[str] = set()
        for workflow in self.workflows:
            if workflow.name in seen:
                raise ValueError(f"duplicate workflow name: {workflow.name!r}")
            seen.add(workflow.name)
        return self

    @property
    def source_path(self) -> Path | None:
        """The file this manifest was loaded from, or None if parsed from a dict."""
        return self._source_path

    @property
    def base_dir(self) -> Path:
        """Anchor for the relative paths written inside this manifest.

        A path in a manifest describes where something sits relative to the
        manifest, not relative to whoever invoked the engine — otherwise a run
        succeeds or fails based on the caller's working directory. A manifest
        parsed from a dict has no location to anchor to, so it falls back to the
        cwd, which is all it ever had.
        """
        return self._source_path.parent if self._source_path is not None else Path.cwd()

    @property
    def app_dir(self) -> Path:
        """The directory holding the app's own files: its Dockerfile, its seed SQL.

        That is compare.repo, which is where app.dockerfile is resolved from
        (inside a checkout of it). A remote repo URL has no local directory, so
        the manifest's own directory is the only anchor available.
        """
        repo = self.compare.repo
        if _is_remote_repo(repo):
            return self.base_dir
        return (self.base_dir / repo).resolve()

    @property
    def seed_path(self) -> Path | None:
        """Absolute path to the database seed file, or None without a database.

        The seed belongs to the app it seeds and lives with it, alongside the
        Dockerfile — so it resolves against the app directory the same way
        app.dockerfile does.
        """
        if self.database is None:
            return None
        seed = Path(self.database.seed)
        return seed if seed.is_absolute() else (self.app_dir / seed).resolve()


def _is_remote_repo(repo: str) -> bool:
    """True when compare.repo names a remote git URL rather than a local path."""
    return "://" in repo or repo.startswith("git@")


def _format_validation_error(exc: Exception, source: str) -> str:
    from pydantic import ValidationError

    if not isinstance(exc, ValidationError):
        return f"{source}: {exc}"

    lines = [f"{source}: manifest validation failed with {exc.error_count()} error(s):"]
    for error in exc.errors():
        loc = ".".join(str(part) for part in error["loc"]) or "<root>"
        lines.append(f"  - {loc}: {error['msg']}")
    return "\n".join(lines)


def parse_manifest(
    data: dict[str, Any],
    source: str = "<manifest>",
    *,
    source_path: str | Path | None = None,
) -> Manifest:
    """Validate an already-parsed manifest dict into a Manifest model.

    source_path is the file the dict was read from, when there is one; it is
    what the manifest's relative paths are then anchored to.

    Raises ManifestError with a human-readable, field-level message on
    any missing/extra/malformed field.
    """
    if not isinstance(data, dict):
        raise ManifestError(
            f"{source}: expected a YAML mapping at the top level, got {type(data).__name__}"
        )
    try:
        manifest = Manifest.model_validate(data)
    except Exception as exc:  # pydantic.ValidationError
        raise ManifestError(_format_validation_error(exc, source)) from exc

    if source_path is not None:
        manifest._source_path = Path(source_path).resolve()
    return manifest


def load_manifest(path: str | Path) -> Manifest:
    """Load, parse, and validate a manifest YAML file from disk."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise ManifestError(f"manifest file not found: {manifest_path}")

    try:
        raw_text = manifest_path.read_text()
    except OSError as exc:
        raise ManifestError(f"could not read manifest file {manifest_path}: {exc}") from exc

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ManifestError(f"{manifest_path}: invalid YAML: {exc}") from exc

    if data is None:
        raise ManifestError(f"{manifest_path}: manifest file is empty")

    return parse_manifest(data, source=str(manifest_path), source_path=manifest_path)
