"""Unit tests for the `--init` CLI path.

Every test patches anthropic.Anthropic and sets ANTHROPIC_API_KEY on a
monkeypatched environment, so nothing here reaches the network. The manifest is
always written under tmp_path — no test touches the working directory.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import anthropic
import httpx
import pytest

import cli
from engine.comparator import ComparisonResult

DOCKERFILE = """\
FROM python:3.12-slim
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0"]
"""

APP_PY = '''\
@app.get("/health")
async def health(): ...


@app.post("/api/carts")
async def create_cart(payload: dict):
    await db.execute("INSERT INTO carts (id) VALUES ($1)", payload["id"])
'''

GENERATED = """\
app:
  name: shop-api
  start: uvicorn app:app --host 0.0.0.0 --port 8000
  port: 8000
  healthcheck: /health

compare:
  base_ref: main
  target_ref: HEAD
  repo: .

workflows:
  - name: create-cart
    steps:
      - method: POST
        path: /api/carts
        body: {"id": "abc"}
"""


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
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self._text)])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "Dockerfile").write_text(DOCKERFILE)
    (tmp_path / "app.py").write_text(APP_PY)
    return tmp_path


@pytest.fixture
def with_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")


def _run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["behaviordiff", *argv])
    return cli.main()


def _without_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _patch_client(stub: _StubClient):
    return patch("anthropic.Anthropic", return_value=stub)


def test_init_writes_behaviordiff_yaml(repo: Path, monkeypatch, with_api_key, capsys):
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(repo))

    assert code == 0
    written = repo / "behaviordiff.yaml"
    # Only the scan's TODO about the database is added (this repo shows none).
    assert _without_comments(written.read_text()) == _without_comments(GENERATED)
    assert "# TODO: no database was detected" in written.read_text()
    assert str(written) in capsys.readouterr().out


def test_init_defaults_to_the_current_directory(repo: Path, monkeypatch, with_api_key):
    monkeypatch.chdir(repo)
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init")

    assert code == 0
    assert (repo / "behaviordiff.yaml").exists()
    content = stub.calls[0]["messages"][0]["content"]
    assert "main" in content
    assert "HEAD" in content


def test_init_writes_generated_yaml_when_the_manifest_exists(
    repo: Path, monkeypatch, with_api_key, capsys
):
    existing = repo / "behaviordiff.yaml"
    existing.write_text("# hand-written, do not clobber\n")

    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(repo))

    assert code == 0
    # The existing manifest is left exactly as it was.
    assert existing.read_text() == "# hand-written, do not clobber\n"
    assert _without_comments((repo / "behaviordiff.generated.yaml").read_text()) == _without_comments(GENERATED)
    assert "already exists" in capsys.readouterr().out


def test_init_tells_the_user_to_fix_a_manifest_that_does_not_validate(
    repo: Path, monkeypatch, with_api_key, capsys
):
    reply = GENERATED + "\nnormalize:\n  unordered_lists:\n    - $.lines\n"
    stub = _StubClient(text=reply)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(repo))

    # Written for the user to fix, but exit 1: a script running --init then a
    # comparison must not carry on with a broken manifest.
    assert code == 1
    assert "$.lines" in (repo / "behaviordiff.yaml").read_text()  # written for the user to fix
    err = capsys.readouterr().err
    assert "does not validate yet. Fix behaviordiff.yaml before running" in err
    assert "'$.lines' is JSONPath" in err
    assert 'use "lines"' in err


def test_init_says_nothing_about_fixing_a_manifest_that_validates(repo: Path, monkeypatch, with_api_key, capsys):
    with _patch_client(_StubClient(text=GENERATED)):
        code = _run(monkeypatch, "--init", str(repo))
    assert code == 0
    assert "does not validate" not in capsys.readouterr().err


def test_init_exits_1_when_the_reply_is_not_even_yaml(repo: Path, monkeypatch, with_api_key, capsys):
    with _patch_client(_StubClient(text="app: [unclosed\n  - nope\n")):
        code = _run(monkeypatch, "--init", str(repo))
    assert code == 1
    assert (repo / "behaviordiff.yaml").exists()
    assert "does not validate yet" in capsys.readouterr().err


def test_init_without_api_key_exits_with_an_error(repo: Path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(repo))

    assert code == 1
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err
    assert not (repo / "behaviordiff.yaml").exists()
    # It fails before spending a call, not after.
    assert stub.calls == []


def test_init_on_a_missing_directory_exits_with_an_error(
    tmp_path: Path, monkeypatch, with_api_key, capsys
):
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(tmp_path / "nope"))

    assert code == 1
    assert "not a directory" in capsys.readouterr().err
    assert stub.calls == []


def test_init_reports_an_api_failure(repo: Path, monkeypatch, with_api_key, capsys):
    stub = _StubClient(
        error=anthropic.APIConnectionError(
            request=httpx.Request("POST", "https://api.anthropic.com")
        )
    )
    with _patch_client(stub):
        code = _run(monkeypatch, "--init", str(repo))

    assert code == 2
    assert "manifest generation failed" in capsys.readouterr().err
    assert not (repo / "behaviordiff.yaml").exists()


def test_init_prints_the_scan_before_generating(repo: Path, monkeypatch, with_api_key, capsys):
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        _run(monkeypatch, "--init", str(repo))

    out = capsys.readouterr().out
    assert "GET /health" in out
    assert "POST /api/carts" in out
    assert "carts" in out
    assert "8000" in out
    assert "uvicorn app:app" in out


def test_init_passes_refs_and_pr_description_through(repo: Path, monkeypatch, with_api_key):
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        code = _run(
            monkeypatch,
            "--init",
            str(repo),
            "--base-ref",
            "release/2.0",
            "--target-ref",
            "fix/checkout",
            "--pr-description",
            "Reject checkouts with no city.",
        )

    assert code == 0
    content = stub.calls[0]["messages"][0]["content"]
    assert "release/2.0" in content
    assert "fix/checkout" in content
    assert "Reject checkouts with no city." in content


def test_running_without_a_manifest_or_init_is_a_usage_error(monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch)

    assert exc.value.code == 2
    assert "manifest path is required" in capsys.readouterr().err


def test_invalid_manifest_exits_with_setup_failure(monkeypatch, tmp_path: Path, capsys):
    manifest_path = tmp_path / "behaviordiff.yaml"
    manifest_path.write_text("app: not-a-valid-manifest\n")

    assert _run(monkeypatch, str(manifest_path)) == 2
    captured = capsys.readouterr()
    assert "Manifest error:" in captured.err


def test_json_invalid_manifest_exits_two_with_diagnostics_only_on_stderr(
    monkeypatch, tmp_path: Path, capsys
):
    manifest_path = tmp_path / "behaviordiff.yaml"
    manifest_path.write_text("app: not-a-valid-manifest\n")

    assert _run(monkeypatch, str(manifest_path), "--json") == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Manifest error:" in captured.err


def test_runtime_refs_override_manifest_in_memory_without_rewriting(
    tmp_path: Path, monkeypatch
):
    manifest_path = tmp_path / "behaviordiff.yaml"
    original = """\
app:
  name: sample
  start: python -m http.server 8000
  port: 8000
  healthcheck: /
compare:
  base_ref: main
  target_ref: HEAD
workflows:
  - name: home
    steps:
      - method: GET
        path: /
"""
    manifest_path.write_text(original)
    seen = {}

    def fake_pipeline(manifest, **kwargs):
        seen["manifest"] = manifest
        yield cli.RunEvent(stage="done", message="done", timestamp=0, data={"run_id": "test"})

    monkeypatch.setattr(cli, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(cli, "_report_result", lambda event, args: 0)

    assert _run(
        monkeypatch,
        str(manifest_path),
        "--base-ref",
        "refs/pull/42/base",
        "--target-ref",
        "refs/pull/42/head",
    ) == 0
    assert seen["manifest"].compare.base_ref == "refs/pull/42/base"
    assert seen["manifest"].compare.target_ref == "refs/pull/42/head"
    assert manifest_path.read_text() == original


def test_json_output_shape_matches_action_summary_fields(capsys):
    result = ComparisonResult(
        metadata={"total_workflows": 2, "total_steps": 3, "duration_seconds": 0.1}
    )
    event = cli.RunEvent(
        stage="done",
        message="done",
        timestamp=0,
        data={
            "run_id": "test1234",
            "result": result.model_dump(mode="json"),
            "models": {
                "result": result,
                "intent": None,
                "classification": None,
                "proposal": None,
            },
        },
    )
    args = SimpleNamespace(json_output=True, verbose=False)

    assert cli._report_result(event, args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"] == []
    assert payload["metadata"]["total_workflows"] == 2


def _completed_event(result: ComparisonResult) -> cli.RunEvent:
    return cli.RunEvent(
        stage="done",
        message="done",
        timestamp=0,
        data={
            "run_id": "test1234",
            "result": result.model_dump(mode="json"),
            "models": {
                "result": result,
                "intent": None,
                "classification": None,
                "proposal": None,
            },
        },
    )


def _stub_completed_run(monkeypatch, result: ComparisonResult) -> None:
    monkeypatch.setattr(
        cli,
        "load_manifest",
        lambda path: SimpleNamespace(
            app=SimpleNamespace(name="sample"),
            workflows=[],
            compare=SimpleNamespace(base_ref="main", target_ref="HEAD"),
        ),
    )
    monkeypatch.setattr(cli, "run_pipeline", lambda *args, **kwargs: iter([_completed_event(result)]))


def test_main_json_stdout_is_a_single_document_and_logs_go_to_stderr(
    monkeypatch, capsys
):
    result = ComparisonResult(
        metadata={"total_workflows": 0, "total_steps": 0, "duration_seconds": 0}
    )
    _stub_completed_run(monkeypatch, result)
    monkeypatch.setattr("sys.argv", ["behaviordiff", "manifest.yaml", "--json"])

    assert cli.main() == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["findings"] == []
    assert "manifest_loaded" not in captured.out
    assert "manifest_loaded" in captured.err


def test_main_json_findings_keep_exit_code_one(monkeypatch, capsys):
    result = ComparisonResult(
        findings=[
            {
                "category": "http",
                "workflow_name": "checkout",
                "step_index": 0,
                "summary": "status 200 -> 500",
                "severity": "changed",
            }
        ],
        metadata={"total_workflows": 1, "total_steps": 1, "duration_seconds": 0},
    )
    _stub_completed_run(monkeypatch, result)
    monkeypatch.setattr("sys.argv", ["behaviordiff", "manifest.yaml", "--json"])

    assert cli.main() == 1
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["findings"]) == 1


def test_main_json_keeps_local_evidence_raw(monkeypatch, capsys):
    result = ComparisonResult(
        findings=[
            {
                "category": "http",
                "summary": "credentials observed",
                "severity": "changed",
                "evidence_base": {
                    "headers": {"Authorization": "Bearer top-secret"},
                    "url": "https://example.test/?api_key=key-secret",
                    "details": {"nested_token": "token-secret", "password": "password-secret"},
                },
            }
        ],
        metadata={"total_workflows": 1, "total_steps": 1, "duration_seconds": 0},
    )
    _stub_completed_run(monkeypatch, result)
    monkeypatch.setattr("sys.argv", ["behaviordiff", "manifest.yaml", "--json"])

    assert cli.main() == 1
    serialized = capsys.readouterr().out
    payload = json.loads(serialized)
    assert payload["findings"][0]["evidence_base"]["headers"]["Authorization"] == "Bearer top-secret"
    for secret in ("key-secret", "token-secret", "password-secret"):
        assert secret in serialized


def test_main_writes_a_report_from_the_same_completed_payload(monkeypatch, tmp_path):
    result = ComparisonResult(
        findings=[
            {
                "category": "http",
                "summary": "GET /quote: body changed",
                "severity": "changed",
                "evidence_base": {"body": {"currency": "USD"}},
                "evidence_target": {"body": {"currency": "EUR"}},
            }
        ],
        metadata={"total_workflows": 1, "total_steps": 1, "duration_seconds": 0},
    )
    _stub_completed_run(monkeypatch, result)
    report = tmp_path / "review.html"
    monkeypatch.setattr("sys.argv", ["behaviordiff", "manifest.yaml", "--report", str(report), "--json"])

    assert cli.main() == 1
    text = report.read_text()
    assert "BehaviorDiff Review" in text
    assert "USD" in text and "EUR" in text


# -- route source sent to the model ----------------------------------------------------

# Twelve route files, read alphabetically; checkout.py is the 6th. Its handler
# takes a body with a required address, which the model can only know from the source.
_ROUTE_FILES = {
    "cart_lines.py": '@router.post("/api/carts/{cart_id}/lines")\ndef add_line(body: LineRequest): ...\n',
    "cart_meta.py": '@router.patch("/api/carts/{cart_id}/meta")\ndef set_meta(body: MetaRequest): ...\n',
    "carts.py": '@router.post("/api/carts")\ndef create_cart(body: CartRequest): ...\n',
    "catalog.py": '@router.get("/api/products")\ndef products(): ...\n',
    "checklist.py": '@router.put("/api/checklist/{item}")\ndef tick(body: TickRequest): ...\n',
    "checkout.py": (
        "class Address(BaseModel):\n    city: str\n    zip: str\n\n\n"
        "class CheckoutRequest(BaseModel):\n    cart_id: str\n    address: Address\n\n\n"
        '@router.post("/api/checkout")\ndef checkout(body: CheckoutRequest): ...\n'
    ),
    "fulfillment.py": '@router.get("/api/fulfillment/{order_id}")\ndef status(order_id: str): ...\n',
    "notes.py": '@router.post("/api/notes")\ndef add_note(body: NoteRequest): ...\n',
    "orders.py": '@router.get("/api/orders/{order_id}")\ndef order(order_id: str): ...\n',
    "payment.py": '@router.post("/api/payments")\ndef pay(body: PaymentRequest): ...\n',
    "receipts.py": '@router.get("/api/receipts/{order_id}")\ndef receipt(order_id: str): ...\n',
    "settings.py": '@router.put("/api/settings")\ndef save(body: SettingsRequest): ...\n',
}


def _twelve_route_repo(root: Path, files: dict[str, str]) -> Path:
    (root / "Dockerfile").write_text(DOCKERFILE)
    (root / "app").mkdir()
    for name, source in files.items():
        (root / "app" / name).write_text(source)
    return root


def test_init_sends_the_source_of_every_route_file_that_fits(tmp_path: Path, monkeypatch, with_api_key, capsys):
    assert sorted(_ROUTE_FILES).index("checkout.py") == 5
    repo = _twelve_route_repo(tmp_path, _ROUTE_FILES)
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        _run(monkeypatch, "--init", str(repo))

    content = stub.calls[0]["messages"][0]["content"]
    assert "### app/checkout.py" in content
    assert "class CheckoutRequest(BaseModel):\n    cart_id: str\n    address: Address" in content
    assert "handler source was left out" not in content
    out = capsys.readouterr().out
    assert "Source sent: 12 of 12 route files\n" in out
    assert "left out" not in out


def _padded(source: str) -> str:
    """The same handler, padded to about a fifth of the byte budget: four fit, five don't."""
    from ai.manifest_gen import MAX_ROUTE_SOURCE_BYTES

    line = "# " + "x" * 47 + "\n"
    return source + line * (MAX_ROUTE_SOURCE_BYTES // 5 // len(line))


def test_init_over_the_budget_sends_body_files_first_and_names_the_rest(
    tmp_path: Path, monkeypatch, with_api_key, capsys
):
    repo = _twelve_route_repo(tmp_path, {name: _padded(src) for name, src in _ROUTE_FILES.items()})
    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        _run(monkeypatch, "--init", str(repo))

    # Body-taking files, alphabetically: cart_lines, cart_meta, carts, checklist
    # fit; checkout, notes, payment, settings and every GET-only file don't.
    sent = ["app/cart_lines.py", "app/cart_meta.py", "app/carts.py", "app/checklist.py"]
    left_out = [
        "app/catalog.py", "app/checkout.py", "app/fulfillment.py", "app/notes.py",
        "app/orders.py", "app/payment.py", "app/receipts.py", "app/settings.py",
    ]
    out = capsys.readouterr().out
    assert f"Source sent: 4 of 12 route files; left out: {', '.join(left_out)}\n" in out

    content = stub.calls[0]["messages"][0]["content"]
    for path in sent:
        assert f"### {path}" in content
    for path in left_out:
        assert f"### {path}" not in content
    section = content[content.index("## Routes whose handler source was left out"):]
    assert ", ".join(left_out) in section
    for route in ("POST /api/checkout", "POST /api/notes", "POST /api/payments", "PUT /api/settings",
                  "GET /api/products", "GET /api/orders/{order_id}"):
        assert f"- {route}\n" in section
    assert "- POST /api/carts\n" not in section
    assert "Do not include any of these routes in a workflow at all, because you cannot see what they accept." in section
    assert "request body" not in section
    assert "GET routes" not in section


def test_init_sends_part_of_one_file_when_no_route_file_fits_whole(
    tmp_path: Path, monkeypatch, with_api_key, capsys
):
    from ai.manifest_gen import MAX_ROUTE_SOURCE_BYTES, scan_repo

    # 500 lines of about 220 bytes each: every file is over the budget even
    # after the 500-line cut.
    wide = "# " + "y" * 217 + "\n"
    repo = _twelve_route_repo(tmp_path, {name: src + wide * 500 for name, src in _ROUTE_FILES.items()})

    context = scan_repo(str(repo))
    # The first body-taking file in scan order is sent, cut to the budget.
    assert list(context.route_source_files) == ["app/cart_lines.py"]
    assert context.route_source_cut == ["app/cart_lines.py"]
    assert "app/cart_lines.py" not in context.route_source_omitted
    assert len(context.route_source_omitted) == 11
    source = context.route_source_files["app/cart_lines.py"]
    assert len(source.encode()) <= MAX_ROUTE_SOURCE_BYTES
    assert source.startswith(_ROUTE_FILES["cart_lines.py"])
    assert source.splitlines()[-1].startswith("# ... truncated ")

    stub = _StubClient(text=GENERATED)
    with _patch_client(stub):
        _run(monkeypatch, "--init", str(repo))

    content = stub.calls[0]["messages"][0]["content"]
    assert "### app/cart_lines.py" in content
    assert "def add_line(body: LineRequest)" in content
    section = content[content.index("## Routes whose handler source was left out"):]
    assert "app/cart_lines.py" not in section
    out = capsys.readouterr().out
    assert "Source sent: 1 of 12 route files; left out: " in out
    assert "Warning:     no route file fit the 96 KB source budget whole; app/cart_lines.py was cut to fit" in out
