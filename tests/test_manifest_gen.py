"""Unit tests for repo scanning and manifest generation.

scan_repo is pure text heuristics against a temp directory — no API, no network.
Every generate_manifest test replaces anthropic.Anthropic with a stub, so nothing
here reaches the network or needs an API key.
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anthropic
import httpx
import pytest
import yaml
from structlog.testing import capture_logs

from ai.manifest_gen import (
    MAX_ROUTE_SOURCE_BYTES,
    ManifestGenerationError,
    RepoContext,
    generate_manifest,
    scan_repo,
)
from engine.datastores.base import DatastoreAdapter, OnboardingSignals
from engine.datastores.registry import register_adapter, unregister_adapter
from engine.manifest import parse_manifest

DOCKERFILE = """\
FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install -r requirements.txt
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0"]
"""

APP_PY = '''\
from fastapi import FastAPI

app = FastAPI()


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/api/carts")
async def create_cart(payload: dict):
    await db.execute("INSERT INTO carts (id) VALUES ($1)", payload["id"])
    return {"cart_id": payload["id"]}


@app.post("/api/checkout")
async def checkout(payload: dict):
    await db.execute("INSERT INTO orders (cart_id) VALUES ($1)", payload["cart_id"])
    return {"status": "ok"}
'''

REQUIREMENTS = """\
fastapi>=0.115
psycopg[binary]>=3.2
"""

SEED_SQL = """\
CREATE TABLE carts (id UUID PRIMARY KEY);
CREATE TABLE orders (id UUID PRIMARY KEY, cart_id UUID);
"""

VALID_MANIFEST = """\
app:
  name: shop-api
  start: uvicorn app:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health

database:
  type: postgres
  seed: seed.sql
  observe_datasets:
    - carts
    - orders

compare:
  base_ref: main
  target_ref: HEAD
  repo: .

workflows:
  - name: create-cart-and-checkout
    steps:
      - method: POST
        path: /api/carts
        body: {"id": "abc"}
        capture: {"cart_id": "$.cart_id"}
      - method: POST
        path: /api/checkout
        body: {"cart_id": "{cart_id}"}

normalize:
  ignore_fields:
    - "*.created_at"
"""


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.fixture
def sample_repo(tmp_path: Path) -> Path:
    _write(tmp_path, "Dockerfile", DOCKERFILE)
    _write(tmp_path, "app/main.py", APP_PY)
    _write(tmp_path, "seed.sql", SEED_SQL)
    _write(tmp_path, "requirements.txt", REQUIREMENTS)
    return tmp_path


class _StubClient:
    """Stands in for anthropic.Anthropic(); replays a canned reply or raises."""

    def __init__(self, *, text: str | None = None, error: Exception | None = None):
        self._text = text
        self._error = error
        self.calls: list[dict] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=self._text)]
        )


def _patch_client(stub: _StubClient):
    return patch("anthropic.Anthropic", return_value=stub)


def _events(logs: list[dict], event: str) -> list[dict]:
    return [entry for entry in logs if entry.get("event") == event]


def _without_comments(text: str) -> str:
    """The document with its comment lines (the scan's TODOs among them) and blank lines removed."""
    return "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


# --- scan_repo ----------------------------------------------------------------


def test_scan_repo_extracts_everything_from_a_populated_repo(sample_repo: Path):
    context = scan_repo(str(sample_repo))

    assert isinstance(context, RepoContext)
    assert context.dockerfile is not None
    assert "EXPOSE 8000" in context.dockerfile
    assert context.routes == [
        "GET /health",
        "POST /api/carts",
        "POST /api/checkout",
    ]
    assert set(context.datasets) == {"carts", "orders"}
    assert context.seed_files == ["seed.sql"]
    assert context.app_port == 8000
    assert context.start_command == "uvicorn app:app --host 0.0.0.0"
    assert context.healthcheck_candidates == ["/health"]
    # The one route-declaring file is captured verbatim; seed.sql declares no
    # routes and Dockerfile is not a route extension, so neither appears.
    assert set(context.route_source_files) == {"app/main.py"}
    assert context.route_source_files["app/main.py"] == APP_PY


def test_scan_repo_excludes_files_without_routes_from_source(tmp_path: Path):
    _write(tmp_path, "app/main.py", APP_PY)
    # A Python file with tables but no route declarations.
    _write(tmp_path, "app/models.py", 'class Order(Base):\n    __tablename__ = "orders"\n')

    context = scan_repo(str(tmp_path))

    assert set(context.route_source_files) == {"app/main.py"}
    assert "app/models.py" not in context.route_source_files


def test_scan_repo_sends_every_route_file_that_fits_the_budget(tmp_path: Path):
    for i in range(12):
        _write(tmp_path, f"routes/r{i:02d}.py", f'@app.get("/r{i}")\ndef r{i}(): ...\n')

    context = scan_repo(str(tmp_path))

    assert list(context.route_source_files) == [f"routes/r{i:02d}.py" for i in range(12)]
    assert context.route_source_omitted == {}


def _padded_route_file(decorator: str) -> str:
    """A route file of about a fifth of the byte budget: four fit, five don't."""
    line = "# " + "x" * 47 + "\n"
    lines = MAX_ROUTE_SOURCE_BYTES // 5 // len(line)
    return f"{decorator}\ndef handler(): ...\n" + line * lines


def test_scan_repo_over_budget_sends_body_taking_files_first(tmp_path: Path):
    # Alphabetically the GET-only files come first; the budget fits four files.
    for name in ("a_list", "b_show", "c_search", "d_export", "e_stats", "f_feed"):
        _write(tmp_path, f"app/{name}.py", _padded_route_file(f'@app.get("/{name}")'))
    body = {"g_create": "post", "h_replace": "put", "i_edit": "patch", "j_add": "post", "k_tag": "post", "l_move": "put"}
    for name, method in body.items():
        _write(tmp_path, f"app/{name}.py", _padded_route_file(f'@app.{method}("/{name}")'))

    context = scan_repo(str(tmp_path))

    assert list(context.route_source_files) == ["app/g_create.py", "app/h_replace.py", "app/i_edit.py", "app/j_add.py"]
    assert sum(len(s.encode()) for s in context.route_source_files.values()) <= MAX_ROUTE_SOURCE_BYTES
    assert context.route_source_omitted == {
        "app/a_list.py": ["GET /a_list"],
        "app/b_show.py": ["GET /b_show"],
        "app/c_search.py": ["GET /c_search"],
        "app/d_export.py": ["GET /d_export"],
        "app/e_stats.py": ["GET /e_stats"],
        "app/f_feed.py": ["GET /f_feed"],
        "app/k_tag.py": ["POST /k_tag"],
        "app/l_move.py": ["PUT /l_move"],
    }


def test_a_file_too_big_for_what_is_left_does_not_stop_smaller_ones(tmp_path: Path):
    _write(tmp_path, "app/a.py", _padded_route_file('@app.post("/a")'))
    _write(tmp_path, "app/b.py", _padded_route_file('@app.post("/b")'))
    _write(tmp_path, "app/c.py", _padded_route_file('@app.post("/c")'))
    _write(tmp_path, "app/d.py", _padded_route_file('@app.post("/d")'))
    _write(tmp_path, "app/e.py", _padded_route_file('@app.post("/e")'))
    _write(tmp_path, "app/f.py", '@app.get("/f")\ndef f(): ...\n')

    context = scan_repo(str(tmp_path))

    assert list(context.route_source_omitted) == ["app/e.py"]
    assert "app/f.py" in context.route_source_files


def test_scan_repo_truncates_source_over_500_lines(tmp_path: Path):
    body = "\n".join(f"    x{i} = {i}" for i in range(600))
    long_handler = f'@app.get("/big")\ndef big():\n{body}\n'
    _write(tmp_path, "app/main.py", long_handler)

    source = scan_repo(str(tmp_path)).route_source_files["app/main.py"]

    # 500 kept lines plus one truncation marker; the tail is gone.
    assert len(source.splitlines()) == 501
    assert "truncated" in source
    assert "x599 = 599" not in source
    assert "x400 = 400" in source


def test_scan_repo_on_empty_directory_returns_empty_context(tmp_path: Path):
    context = scan_repo(str(tmp_path))

    assert context.dockerfile is None
    assert context.routes == []
    assert context.datasets == []
    assert context.seed_files == []
    assert context.app_port is None
    assert context.start_command is None
    assert context.healthcheck_candidates == []


def test_scan_repo_skips_vendored_directories(sample_repo: Path):
    # Routes and tables that exist only inside skipped directories must not
    # appear — a dependency's routes are not the app's routes.
    _write(sample_repo, ".venv/lib/site-packages/dep/routes.py", '@app.get("/vendored")\n')
    _write(sample_repo, "node_modules/pkg/index.js", 'app.post("/from-node-modules", h)\n')
    _write(sample_repo, "__pycache__/cached.py", '@app.get("/cached")\n')
    _write(sample_repo, ".venv/dump.sql", "INSERT INTO vendored_table VALUES (1);")

    context = scan_repo(str(sample_repo))

    assert "GET /vendored" not in context.routes
    assert "POST /from-node-modules" not in context.routes
    assert "GET /cached" not in context.routes
    assert "vendored_table" not in context.datasets
    assert context.seed_files == ["seed.sql"]


def test_scan_repo_rejects_a_path_that_is_not_a_directory(tmp_path: Path):
    target = tmp_path / "not-a-dir.txt"
    target.write_text("hello")

    with pytest.raises(ManifestGenerationError, match="not a directory"):
        scan_repo(str(target))


def test_scan_repo_reads_lines_that_would_look_like_diff_removals(tmp_path: Path):
    # A route on a line beginning with "-" is ordinary source, but the diff
    # scanners this reuses would drop it as a removed line if it were handed
    # over raw.
    _write(tmp_path, "routes.rb", '-@app.get("/hyphen-leading")\n')

    assert scan_repo(str(tmp_path)).routes == ["GET /hyphen-leading"]


def test_scan_repo_finds_orm_table_declarations(tmp_path: Path):
    _write(
        tmp_path,
        "models.py",
        textwrap.dedent(
            '''\
            class Order(Base):
                __tablename__ = "orders"

            class Payment(models.Model):
                class Meta:
                    db_table = "payments"
            '''
        ),
    )
    _write(tmp_path, "migrate.py", 'op.create_table("refunds")\n')

    assert set(scan_repo(str(tmp_path)).datasets) == {"orders", "payments", "refunds"}


def test_scan_repo_finds_seed_files_in_subdirectories(tmp_path: Path):
    _write(tmp_path, "db/seed.sql", "CREATE TABLE carts (id INT);")
    _write(tmp_path, "db/fixtures/extra.sql", "CREATE TABLE orders (id INT);")

    context = scan_repo(str(tmp_path))

    # os.walk yields a directory's own files before descending into it.
    assert context.seed_files == ["db/seed.sql", "db/fixtures/extra.sql"]
    assert set(context.datasets) == {"carts", "orders"}


def test_scan_repo_falls_back_to_port_flag_when_expose_is_absent(tmp_path: Path):
    _write(tmp_path, "Dockerfile", 'CMD ["gunicorn", "app:app", "--port", "9001"]\n')

    context = scan_repo(str(tmp_path))

    assert context.app_port == 9001
    assert context.start_command == "gunicorn app:app --port 9001"


def test_scan_repo_falls_back_to_listen_call_when_dockerfile_is_absent(tmp_path: Path):
    _write(tmp_path, "server.js", 'app.get("/ping", h)\napp.listen(3000)\n')

    context = scan_repo(str(tmp_path))

    assert context.dockerfile is None
    assert context.app_port == 3000
    assert context.healthcheck_candidates == ["/ping"]


def test_scan_repo_reads_shell_form_cmd(tmp_path: Path):
    _write(tmp_path, "Dockerfile", "EXPOSE 5000\nCMD python -m app.server\n")

    assert scan_repo(str(tmp_path)).start_command == "python -m app.server"


def test_scan_repo_joins_entrypoint_and_cmd(tmp_path: Path):
    _write(
        tmp_path,
        "Dockerfile",
        'ENTRYPOINT ["uvicorn"]\nCMD ["app:app", "--host", "0.0.0.0"]\n',
    )

    assert scan_repo(str(tmp_path)).start_command == "uvicorn app:app --host 0.0.0.0"


def test_scan_repo_ignores_an_out_of_range_expose_port(tmp_path: Path):
    _write(tmp_path, "Dockerfile", "EXPOSE 99999\n")

    assert scan_repo(str(tmp_path)).app_port is None


# --- healthcheck candidates ---------------------------------------------------


def test_healthcheck_candidates_recognize_common_shapes(tmp_path: Path):
    _write(
        tmp_path,
        "app.py",
        textwrap.dedent(
            '''\
            @app.get("/health")
            def health(): ...

            @app.get("/healthz")
            def healthz(): ...

            @app.get("/api/health")
            def api_health(): ...

            @app.get("/ready")
            def ready(): ...

            @app.get("/ping")
            def ping(): ...

            @app.get("/api/carts")
            def carts(): ...
            '''
        ),
    )

    candidates = scan_repo(str(tmp_path)).healthcheck_candidates

    assert candidates == ["/health", "/healthz", "/api/health", "/ready", "/ping"]
    assert "/api/carts" not in candidates


def test_healthcheck_candidates_are_empty_when_no_route_looks_like_one(tmp_path: Path):
    _write(tmp_path, "app.py", '@app.post("/api/checkout")\ndef checkout(): ...\n')

    assert scan_repo(str(tmp_path)).healthcheck_candidates == []


# --- generate_manifest --------------------------------------------------------


def test_valid_manifest_yaml_is_returned(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        result = generate_manifest(str(sample_repo))

    # The scan rewrites the database section in its own layout; the content is the model's.
    assert yaml.safe_load(result) == yaml.safe_load(VALID_MANIFEST)


def test_generated_manifest_is_validated(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub), capture_logs() as logs:
        generate_manifest(str(sample_repo))

    # A manifest that validates leaves no complaint behind.
    assert not _events(logs, "generated_manifest_invalid")
    assert _events(logs, "generated_manifest_valid")


def test_invalid_manifest_is_still_returned_with_a_warning(tmp_path: Path):
    # Valid YAML, but `app` is missing every required field. The repo has no
    # database, so the scan adds only a TODO comment.
    broken = "app:\n  name: shop-api\ncompare:\n  base_ref: main\n"
    stub = _StubClient(text=broken)
    with _patch_client(stub), capture_logs() as logs:
        result = generate_manifest(str(tmp_path))

    assert _without_comments(result) == broken.strip()
    (warning,) = _events(logs, "generated_manifest_invalid")
    assert warning["stage"] == "schema"
    assert warning["log_level"] == "warning"


def test_unparseable_yaml_is_still_returned_with_a_warning(tmp_path: Path):
    broken = "app: [unclosed\n  - nope\n"
    stub = _StubClient(text=broken)
    with _patch_client(stub), capture_logs() as logs:
        result = generate_manifest(str(tmp_path))

    assert _without_comments(result) == broken.strip()
    (warning,) = _events(logs, "generated_manifest_invalid")
    assert warning["stage"] == "yaml"


def test_empty_yaml_document_is_still_returned_with_a_warning(tmp_path: Path):
    stub = _StubClient(text="# nothing but a comment\n")
    with _patch_client(stub), capture_logs() as logs:
        result = generate_manifest(str(tmp_path))

    assert result.startswith("# nothing but a comment\n")
    (warning,) = _events(logs, "generated_manifest_invalid")
    assert warning["stage"] == "yaml"


def test_code_fences_are_stripped(sample_repo: Path):
    stub = _StubClient(text=f"```yaml\n{VALID_MANIFEST}```")
    with _patch_client(stub):
        result = generate_manifest(str(sample_repo))

    assert result.startswith("app:")
    assert "```" not in result


def test_api_error_raises_manifest_generation_error(sample_repo: Path):
    stub = _StubClient(
        error=anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    )
    with _patch_client(stub):
        with pytest.raises(ManifestGenerationError, match="Anthropic API call failed"):
            generate_manifest(str(sample_repo))


def test_empty_response_raises_manifest_generation_error(sample_repo: Path):
    stub = _StubClient(text="   ")
    with _patch_client(stub):
        with pytest.raises(ManifestGenerationError, match="no text content"):
            generate_manifest(str(sample_repo))


def test_model_and_max_tokens_match_the_spec(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    (call,) = stub.calls
    assert call["model"] == "claude-sonnet-4-6"
    assert call["max_tokens"] == 4096


def test_system_prompt_carries_the_manifest_schema(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    (call,) = stub.calls
    system = call["system"]
    # The model is told the real schema, not a prose paraphrase of it.
    assert "observe_datasets" in system
    assert "healthcheck" in system
    assert "numeric_tolerance" in system


def test_system_prompt_states_the_engine_s_path_syntax_with_examples(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    system = stub.calls[0]["system"]
    for example in ("'items[*].sku'", "'meta.tags'", "not '$.lines'", "not\n'meta->tags'".replace("\n", " ")):
        assert example in system, example
    assert "neither JSONPath nor SQL" in system


def test_a_reply_using_jsonpath_for_a_list_path_is_logged_as_invalid(sample_repo: Path):
    reply = VALID_MANIFEST + "\nnormalize:\n  unordered_lists:\n    - $.lines\n"
    stub = _StubClient(text=reply)
    with _patch_client(stub), capture_logs() as logs:
        result = generate_manifest(str(sample_repo))

    assert "$.lines" in result  # returned for the user to fix, as any invalid manifest is
    (warning,) = _events(logs, "generated_manifest_invalid")
    assert warning["stage"] == "schema"
    assert "normalize.unordered_lists" in warning["error"]
    assert 'use "lines"' in warning["error"]


def test_scan_results_are_sent_as_the_user_message(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    (call,) = stub.calls
    (message,) = call["messages"]
    content = message["content"]

    assert message["role"] == "user"
    assert "POST /api/carts" in content
    assert "carts" in content
    assert "seed.sql" in content
    assert "8000" in content
    assert "uvicorn app:app" in content
    assert "/health" in content


def test_route_handler_source_reaches_the_prompt(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    content = stub.calls[0]["messages"][0]["content"]
    assert "## Source code of route handlers" in content
    assert "### app/main.py" in content
    # The real handler body — the reason to send source at all — is present.
    assert "async def create_cart(payload: dict):" in content


def test_refs_and_pr_description_reach_the_prompt(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(
            str(sample_repo),
            base_ref="release/2.0",
            target_ref="fix/checkout",
            pr_description="Reject checkouts with no city.",
        )

    content = stub.calls[0]["messages"][0]["content"]
    assert "release/2.0" in content
    assert "fix/checkout" in content
    assert "Reject checkouts with no city." in content


def test_default_refs_are_main_and_head(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    content = stub.calls[0]["messages"][0]["content"]
    assert "base_ref: main" in content
    assert "target_ref: HEAD" in content


def test_empty_repo_still_produces_a_prompt(tmp_path: Path):
    # Nothing to scan is a reason to say so in the prompt, not to fail before
    # asking — the user still wants a skeleton to edit.
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(tmp_path))

    content = stub.calls[0]["messages"][0]["content"]
    assert "none were detected" in content


def test_missing_repo_raises_before_calling_the_api(tmp_path: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        with pytest.raises(ManifestGenerationError, match="not a directory"):
            generate_manifest(str(tmp_path / "nope"))

    assert stub.calls == []


# --- database detection -------------------------------------------------------
#
# The scan, not the model, decides database.type, from the evidence each
# registered adapter recognizes (DatastoreAdapter.onboarding). Every test that
# generates a manifest checks that it parses.

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# What a model might answer, database section and all; the scan replaces that
# section's type, seed and name.
MODEL_REPLY = """\
app:
  name: some-api
  start: uvicorn app.main:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health

# TODO: the model's own note on the database section
database:
  type: postgres
  seed: seed.sql
  observe_datasets:
    - orders
  unordered_lists:
    orders: ["tags"]

compare:
  base_ref: main
  target_ref: HEAD
  repo: .

workflows:
  - name: health
    steps:
      - method: GET
        path: /health

normalize:
  ignore_fields:
    - "*.created_at"
"""

MODEL_REPLY_WITHOUT_DATABASE = """\
app:
  name: some-api
  start: uvicorn app.main:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health

compare:
  base_ref: main
  target_ref: HEAD
  repo: .

workflows:
  - name: health
    steps:
      - method: GET
        path: /health
"""


def _generate(repo: Path, reply: str = MODEL_REPLY) -> tuple[str, dict]:
    """generate_manifest against a mocked model; the result must parse as a manifest."""
    stub = _StubClient(text=reply)
    with _patch_client(stub):
        result = generate_manifest(str(repo))
    data = yaml.safe_load(result)
    parse_manifest(data, source="<generated manifest>")
    return result, data


def _todos(manifest_yaml: str) -> list[str]:
    """The TODO comments, each with its wrapped continuation lines joined back on."""
    todos: list[str] = []
    for line in manifest_yaml.splitlines():
        if line.startswith("# TODO: "):
            todos.append(line.removeprefix("# TODO: "))
        elif line.startswith("#   ") and todos:
            todos[-1] += " " + line.removeprefix("#   ")
    return todos


@pytest.mark.parametrize(
    ("app", "expected", "confirmed"),
    [
        ("shop-api", "postgres", True),
        ("stock-api-mysql", "mysql", True),
        ("orders-api-mongo", "mongodb", True),
        # Only the standard library's sqlite3 says so: chosen, to be confirmed.
        ("tasks-api-sqlite", "sqlite", False),
    ],
)
def test_each_demo_app_is_detected_as_its_own_database(app: str, expected: str, confirmed: bool):
    repo = PROJECT_ROOT / "demo" / app

    decision = scan_repo(str(repo)).database
    assert decision.type == expected
    assert decision.confirmed is confirmed
    # Each demo app reads the engine's env vars and names no location of its own.
    assert decision.location_hints == []
    assert decision.env_names_read

    result, data = _generate(repo)
    assert data["database"]["type"] == expected
    assert data["database"]["seed"] == ("seed.json" if expected == "mongodb" else "seed.sql")
    assert (repo / data["database"]["seed"]).is_file()
    todos = _todos(result)
    if confirmed:
        assert todos == []
    else:
        (todo,) = todos
        assert todo.startswith("confirm database.type sqlite")
        assert "app/db.py:14 (import sqlite3)" in todo


def test_a_test_only_database_is_not_evidence(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "fastapi\npsycopg[binary]>=3.2\n")
    _write(tmp_path, "app/db.py", 'import os\nDSN = os.environ["DATABASE_URL"]\n')
    # Every kind of test code, each using sqlite3.
    _write(tmp_path, "tests/test_db.py", 'import sqlite3\nsqlite3.connect("test.db")\n')
    _write(tmp_path, "app/spec/helpers.py", "import sqlite3\n")
    _write(tmp_path, "conftest.py", 'import sqlite3\nURL = "sqlite:///./test.db"\n')
    _write(tmp_path, "app/db_test.py", "import sqlite3\n")
    _write(tmp_path, "web/db.test.js", 'const url = "mongodb://localhost/test";\n')
    _write(tmp_path, "requirements-test.txt", "pymongo\n")
    _write(tmp_path, "seed.sql", "CREATE TABLE orders (id INT PRIMARY KEY);\n")

    decision = scan_repo(str(tmp_path)).database

    assert decision.type == "postgres"
    assert decision.confirmed
    assert [c.type for c in decision.candidates] == ["postgres"]
    _, data = _generate(tmp_path)
    assert data["database"]["type"] == "postgres"


def test_an_in_memory_database_url_is_not_evidence(tmp_path: Path):
    _write(tmp_path, "app/cache.py", 'CACHE = "sqlite:///:memory:"\n')

    assert scan_repo(str(tmp_path)).database.candidates == []


def test_two_databases_with_strong_evidence_are_never_guessed_between(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "psycopg[binary]\npymongo>=4.8\n")
    _write(tmp_path, "app/main.py", 'from fastapi import FastAPI\napp = FastAPI()\n')
    # Weak evidence for one of them doesn't break the tie.
    _write(tmp_path, "app/db.py", "import psycopg\n")

    result, data = _generate(tmp_path)

    assert "database" not in data
    assert scan_repo(str(tmp_path)).database.type is None
    todos = _todos(result)
    assert todos[0].startswith("database.type not set: 2 databases have strong evidence")
    assert "candidate postgres: requirements.txt:1 (dependency psycopg)" in todos
    assert "candidate mongodb: requirements.txt:2 (dependency pymongo)" in todos


def test_a_repo_with_no_database_gets_no_database_section(tmp_path: Path):
    _write(tmp_path, "app/main.py", '@app.get("/health")\ndef health(): ...\n')

    result, data = _generate(tmp_path)

    assert "database" not in data
    (todo,) = _todos(result)
    assert todo.startswith("no database was detected")
    # The model's own note on the section it wrote goes with that section.
    assert "the model's own note" not in result


def test_a_sqlite3_import_alone_chooses_sqlite_to_be_confirmed(tmp_path: Path):
    _write(
        tmp_path,
        "app/db.py",
        'import os\nimport sqlite3\n\nconn = sqlite3.connect(os.environ.get("SQLITE_PATH", "app.db"))\n',
    )
    _write(tmp_path, "schema.sql", "CREATE TABLE notes (id INTEGER PRIMARY KEY);\n")

    result, data = _generate(tmp_path)

    assert data["database"]["type"] == "sqlite"
    assert data["database"]["seed"] == "schema.sql"
    todos = _todos(result)
    assert todos[0] == (
        "confirm database.type sqlite: it was chosen only from app/db.py:2 (import sqlite3), which is common "
        "in apps that keep their state elsewhere (tests, caches, scripts)."
    )
    assert "confirm schema.sql is the seed every run starts from." in todos
    # It reads SQLITE_PATH, so no location hint and no env warning.
    assert len(todos) == 2


def test_a_mariadb_compose_image_chooses_mysql(tmp_path: Path):
    _write(
        tmp_path,
        "docker-compose.yml",
        "services:\n  db:\n    image: mariadb:11.4\n  app:\n    build: .\n",
    )
    _write(tmp_path, "app/db.py", 'import os\nHOST = os.getenv("MYSQL_HOST")\n')

    decision = scan_repo(str(tmp_path)).database

    assert decision.type == "mysql"
    assert decision.confirmed
    assert [str(e) for e in decision.candidates[0].strong] == ["docker-compose.yml:3 (image mariadb)"]
    result, data = _generate(tmp_path)
    assert data["database"]["type"] == "mysql"
    # No seed in the repo: the adapter's default, with a TODO to create it.
    assert data["database"]["seed"] == "seed.sql"
    assert any(todo.startswith("no seed file (.sql) was found; create seed.sql") for todo in _todos(result))


def test_dependencies_are_read_from_every_kind_of_dependency_file(tmp_path: Path):
    cases = {
        "pyproject.toml": ('[project]\ndependencies = ["asyncpg>=0.29"]\n', "postgres"),
        "Pipfile": ('[packages]\nmotor = "*"\n\n[dev-packages]\npsycopg2 = "*"\n', "mongodb"),
        "package.json": ('{"dependencies": {"mysql2": "^3"}, "devDependencies": {"pg": "^8"}}', "mysql"),
        "go.mod": ("module x\n\nrequire (\n\tgithub.com/mattn/go-sqlite3 v1.14.22\n)\n", "sqlite"),
        "Gemfile": ("gem 'pg'\ngroup :test do\n  gem 'sqlite3'\nend\n", "postgres"),
    }
    for filename, (content, expected) in cases.items():
        repo = tmp_path / filename.replace(".", "-")
        _write(repo, filename, content)
        decision = scan_repo(str(repo)).database
        assert (decision.type, decision.confirmed) == (expected, True), filename
        # Development and test dependencies are not evidence.
        assert [c.type for c in decision.candidates] == [expected], filename


def test_the_scan_overrides_the_database_the_model_wrote(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "pymongo>=4.8\n")
    _write(
        tmp_path,
        "app/db.py",
        'import os\nfrom pymongo import MongoClient\n\nclient = MongoClient(os.environ["MONGODB_URI"])\n'
        'db = client[os.environ.get("MONGODB_DB", "orders")]\n\n'
        'def add(order):\n    db.orders.insert_one(order)\n    db["order_events"].insert_one({"order": 1})\n',
    )
    _write(tmp_path, "seed.json", '{"collections": {}}\n')

    context = scan_repo(str(tmp_path))
    assert context.datasets == ["order_events", "orders"]

    # MODEL_REPLY says postgres and seed.sql.
    result, data = _generate(tmp_path)

    assert data["database"] == {
        "type": "mongodb",
        "seed": "seed.json",
        # The model's proposals are kept.
        "observe_datasets": ["orders"],
        "unordered_lists": {"orders": ["tags"]},
    }
    assert "the model's own note" not in result
    # The rest of the model's document is untouched.
    assert data["normalize"] == {"ignore_fields": ["*.created_at"]}
    assert _todos(result) == []


def test_the_scan_writes_a_database_section_the_model_left_out(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "psycopg\n")
    _write(tmp_path, "app/db.py", 'import os\nDSN = os.environ["DATABASE_URL"]\n')

    result, data = _generate(tmp_path, MODEL_REPLY_WITHOUT_DATABASE)

    assert data["database"] == {"type": "postgres", "seed": "seed.sql"}
    # Placed before compare, where a hand-written manifest has it.
    assert result.index("database:") < result.index("compare:")


def test_a_sqlite_app_that_names_its_own_file_is_told_to_read_the_env_var(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "aiosqlite\n")
    _write(tmp_path, "app/db.py", 'import sqlite3\n\n\ndef connect():\n    return sqlite3.connect("./app.db")\n')
    _write(tmp_path, "seed.sql", "CREATE TABLE notes (id INTEGER PRIMARY KEY);\n")

    result, data = _generate(tmp_path)

    assert data["database"]["type"] == "sqlite"
    todos = _todos(result)
    assert (
        "app/db.py:5 opens the database file './app.db' named in the code; read SQLITE_PATH (or "
        "DATABASE_URL) instead, which the engine sets to each version's own file (/data/app.db)."
    ) in todos
    assert any(todo.startswith("the app reads none of the env vars the engine sets for SQLite") for todo in todos)


def test_a_sqlite_app_reading_sqlite_path_gets_no_warning(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "aiosqlite\n")
    _write(
        tmp_path,
        "app/db.py",
        'import os\nimport sqlite3\n\nPATH = os.environ.get("SQLITE_PATH", "./app.db")\n'
        "conn = sqlite3.connect(PATH)\nother = sqlite3.connect(os.environ['SQLITE_PATH'])\n",
    )
    _write(tmp_path, "seed.sql", "CREATE TABLE notes (id INTEGER PRIMARY KEY);\n")

    result, _ = _generate(tmp_path)

    assert scan_repo(str(tmp_path)).database.location_hints == []
    assert _todos(result) == []


def test_a_mongodb_app_with_a_literal_database_name_gets_database_name(tmp_path: Path):
    _write(tmp_path, "requirements.txt", "pymongo\n")
    _write(
        tmp_path,
        "app/db.py",
        'import os\nfrom pymongo import MongoClient\n\nclient = MongoClient(os.environ["MONGODB_URI"])\n'
        'db = client["shop"]\n',
    )
    _write(tmp_path, "seed.json", '{"collections": {}}\n')

    result, data = _generate(tmp_path)

    assert data["database"]["type"] == "mongodb"
    assert data["database"]["name"] == "shop"
    assert (
        "app/db.py:5 uses the database 'shop' named in the code; database.name is set to it, or read "
        "MONGODB_DB, which the engine sets to database.name."
    ) in _todos(result)


def test_the_prompt_leaves_the_database_to_the_code(sample_repo: Path):
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    (call,) = stub.calls
    assert "the code chooses the database" in call["system"]
    assert "appears to use" not in call["system"]
    content = call["messages"][0]["content"]
    assert "Database (decided by the scan): Postgres, database.type postgres, seed seed.sql" in content
    assert "Datasets referenced:\n- carts\n- orders" in content


def test_the_prompt_says_when_no_database_was_decided(tmp_path: Path):
    stub = _StubClient(text=MODEL_REPLY_WITHOUT_DATABASE)
    with _patch_client(stub):
        generate_manifest(str(tmp_path))

    assert "Database: the scan decided on none. Omit the database section." in stub.calls[0]["messages"][0]["content"]


def test_an_adapter_without_onboarding_signals_is_never_detected(tmp_path: Path):
    class _Silent(DatastoreAdapter):
        name = "silentstore"
        label = "Silent"
        default_image = "silent:1"

        def provision(self, ctx, version_label): raise NotImplementedError
        def wait_ready(self, instance): raise NotImplementedError
        def seed(self, instance, seed_path): raise NotImplementedError
        def reset(self, instance): raise NotImplementedError
        def app_environment(self, instance): raise NotImplementedError
        def host_dsn(self, instance): raise NotImplementedError
        def observer(self, dsn): raise NotImplementedError
        def validate_dsn(self, dsn): raise NotImplementedError

    adapter = _Silent()
    assert adapter.onboarding() == OnboardingSignals()
    assert adapter.location_hints({"app.py": "silentstore://anything"}) == []

    register_adapter(adapter)
    try:
        _write(tmp_path, "requirements.txt", "silentstore\n")
        assert scan_repo(str(tmp_path)).database.candidates == []
    finally:
        unregister_adapter(adapter.name)


# -- the seed reaches the model --------------------------------------------------------


def _user_content(stub: _StubClient) -> str:
    return stub.calls[0]["messages"][0]["content"]


def test_the_seed_file_s_contents_reach_the_prompt(sample_repo: Path):
    _write(sample_repo, "seed.sql", SEED_SQL + "INSERT INTO products (sku, name) VALUES ('SHOE-42', 'Runner');\n")
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    content = _user_content(stub)
    assert "Seed file seed.sql" in content
    assert "INSERT INTO products (sku, name) VALUES ('SHOE-42', 'Runner');" in content
    assert "CREATE TABLE carts (id UUID PRIMARY KEY);" in content
    assert "Use values that exist in it" in content
    assert "Truncated" not in content
    assert "use values that exist in it" in stub.calls[0]["system"]


def test_a_long_seed_is_cut_at_200_lines_with_a_note(sample_repo: Path):
    lines = [f"INSERT INTO products (sku) VALUES ('SKU-{n:04d}');" for n in range(1, 501)]
    _write(sample_repo, "seed.sql", "\n".join(lines) + "\n")
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))

    content = _user_content(stub)
    assert "'SKU-0200'" in content
    assert "'SKU-0201'" not in content
    assert "Truncated: only the first 200 lines or 16 KB" in content


def test_a_seed_of_long_lines_is_cut_at_16_kb_on_a_line_boundary(sample_repo: Path):
    # 100 lines of about 400 bytes: under the line cap, over the byte cap.
    lines = [f"INSERT INTO notes (id, body) VALUES ({n}, '{'x' * 380}');" for n in range(1, 101)]
    _write(sample_repo, "seed.sql", "\n".join(lines) + "\n")

    context = scan_repo(str(sample_repo))

    assert context.seed_truncated
    excerpt = context.seed_excerpt
    assert excerpt is not None
    assert len(excerpt.encode()) <= 16 * 1024
    assert excerpt.endswith("');\n")  # no partial line
    kept = excerpt.splitlines()
    assert kept == lines[: len(kept)]
    assert 16 * 1024 - len(lines[0]) - 1 < len(excerpt.encode())


def test_a_seed_under_both_caps_is_sent_whole(sample_repo: Path):
    context = scan_repo(str(sample_repo))
    assert context.seed_excerpt == SEED_SQL
    assert not context.seed_truncated


def test_no_seed_file_means_no_seed_in_the_prompt(sample_repo: Path):
    (sample_repo / "seed.sql").unlink()
    stub = _StubClient(text=VALID_MANIFEST)
    with _patch_client(stub):
        generate_manifest(str(sample_repo))
    assert "Seed file" not in _user_content(stub)
