"""Tests for demo/build_demo_repo.py, the generator behind the demo scenarios.

The demo is only runnable if the repository it compares actually has the refs
the manifests name, and if each scenario branch differs from main by the one
module it claims to change. Both are cheap to check without Docker, so they are
checked here rather than discovered when someone triggers a run.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from engine.manifest import load_manifest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_DIR = PROJECT_ROOT / "demo" / "manifests"


def _load_builder():
    """Import demo/build_demo_repo.py by path — demo/ is not an importable package."""
    path = PROJECT_ROOT / "demo" / "build_demo_repo.py"
    spec = importlib.util.spec_from_file_location("build_demo_repo", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Registered before execution: @dataclass resolves annotations through
    # sys.modules and fails on a module that isn't there yet.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


builder = _load_builder()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """The demo repository, built once into a temporary directory."""
    root = tmp_path_factory.mktemp("demo")
    repo_dir, build_dir = root / "repo", root / "build"
    builder.build(repo_dir, build_dir)
    return repo_dir, build_dir


@pytest.fixture(scope="module")
def built_mysql(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The MySQL app's repository, built once into a temporary directory."""
    repo_dir = tmp_path_factory.mktemp("demo-mysql") / "repo"
    builder.build_mysql(repo_dir)
    return repo_dir


def _is_mysql(manifest_path: Path) -> bool:
    manifest = load_manifest(manifest_path)
    return manifest.database is not None and manifest.database.type == "mysql"


def _is_mongo(manifest_path: Path) -> bool:
    manifest = load_manifest(manifest_path)
    return manifest.database is not None and manifest.database.type == "mongodb"


def _is_sqlite(manifest_path: Path) -> bool:
    manifest = load_manifest(manifest_path)
    return manifest.database is not None and manifest.database.type == "sqlite"


def _app_of(manifest_path: Path) -> tuple[tuple, Path]:
    """The scenarios and the repository a manifest's run checks out, by its database type."""
    if _is_sqlite(manifest_path):
        return builder.SQLITE_SCENARIOS, builder.DEFAULT_SQLITE_REPO_DIR
    if _is_mysql(manifest_path):
        return builder.MYSQL_SCENARIOS, builder.DEFAULT_MYSQL_REPO_DIR
    if _is_mongo(manifest_path):
        return builder.MONGO_SCENARIOS, builder.DEFAULT_MONGO_REPO_DIR
    return builder.SCENARIOS, builder.DEFAULT_REPO_DIR


@pytest.fixture(scope="module")
def built_mongo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The MongoDB app's repository, built once into a temporary directory."""
    repo_dir = tmp_path_factory.mktemp("demo-mongo") / "repo"
    builder.build_mongo(repo_dir)
    return repo_dir


class TestGeneratedMongoRepo:
    def test_every_mongo_scenario_branch_changes_exactly_one_module_its_overlay(self, built_mongo: Path) -> None:
        for scenario in builder.MONGO_SCENARIOS:
            changed = set(_git(built_mongo, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines())
            overlay = builder.VARIANTS_DIR / scenario.overlay
            expected = {str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()}
            assert changed == expected, scenario.branch
            assert len(changed) == 1 and next(iter(changed)).startswith("app/"), scenario.branch

    def test_the_mongo_app_is_buildable_from_every_ref(self, built_mongo: Path) -> None:
        for ref in (builder.BASE_BRANCH, *(s.branch for s in builder.MONGO_SCENARIOS)):
            tracked = set(_git(built_mongo, "ls-tree", "-r", "--name-only", ref).splitlines())
            assert {"Dockerfile", "requirements.txt", "seed.json", "app/main.py"} <= tracked, ref

    def test_the_seed_holds_only_products_and_leaves_hat_red_to_the_engine(self, built_mongo: Path) -> None:
        import json

        seed = json.loads((built_mongo / "seed.json").read_text())
        products = seed["collections"]["products"]["documents"]
        assert list(seed["collections"]) == ["products"]
        assert [p["sku"] for p in products] == ["MUG-BLACK", "SHOE-42", "HAT-RED"]
        assert [("_id" in p) for p in products] == [True, True, False]
        assert all(type(p["price"]) is int and type(p["stock"]) is int for p in products)

    def test_mongo_manifests_discover_their_collections(self) -> None:
        manifests = [path for path in sorted(MANIFEST_DIR.glob("*.yaml")) if _is_mongo(path)]
        assert len(manifests) == 11
        for path in manifests:
            manifest = load_manifest(path)
            assert manifest.database.observe_datasets == [], path.name
            assert "*.created_at" in manifest.normalize.ignore_fields, path.name


@pytest.fixture(scope="module")
def built_sqlite(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The SQLite app's repository, built once into a temporary directory."""
    repo_dir = tmp_path_factory.mktemp("demo-sqlite") / "repo"
    builder.build_sqlite(repo_dir)
    return repo_dir


class TestGeneratedSqliteRepo:
    def test_every_sqlite_scenario_branch_changes_exactly_one_module_its_overlay(self, built_sqlite: Path) -> None:
        for scenario in builder.SQLITE_SCENARIOS:
            changed = set(_git(built_sqlite, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines())
            overlay = builder.VARIANTS_DIR / scenario.overlay
            expected = {str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()}
            assert changed == expected, scenario.branch
            assert len(changed) == 1 and next(iter(changed)).startswith("app/"), scenario.branch

    def test_only_the_archiving_branch_touches_projects(self, built_sqlite: Path) -> None:
        for scenario in builder.SQLITE_SCENARIOS:
            changed = _git(built_sqlite, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").split()
            assert changed == (["app/projects.py"] if scenario.branch == "bug/task-archives-project" else ["app/tasks.py"])

    def test_the_sqlite_app_is_buildable_from_every_ref(self, built_sqlite: Path) -> None:
        for ref in (builder.BASE_BRANCH, *(s.branch for s in builder.SQLITE_SCENARIOS)):
            tracked = set(_git(built_sqlite, "ls-tree", "-r", "--name-only", ref).splitlines())
            assert {"Dockerfile", "requirements.txt", "seed.sql", "app/main.py"} <= tracked, ref

    def test_the_seed_runs_and_leaves_priority_untyped_and_labels_json(self, built_sqlite: Path) -> None:
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.executescript((built_sqlite / "seed.sql").read_text())
        columns = {row[1]: row[2] for row in conn.execute("PRAGMA table_info(tasks)")}
        assert columns["priority"] == "" and columns["labels"] == "JSON"
        assert conn.execute("SELECT name, archived FROM projects ORDER BY name").fetchall() == [("Mobile", 0), ("Website", 0)]

    def test_the_duplicated_task_copies_each_read_their_own_clock(
        self, built_sqlite: Path, tmp_path: Path
    ) -> None:
        """Case 57: a retry builds its row afresh, so the copies differ only in their clocks and id."""
        import json
        import sqlite3

        branch = "bug/task-inserted-twice"
        for module in ("app/__init__.py", "app/db.py", "app/projects.py", "app/tasks.py"):
            target = tmp_path / module
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_git(built_sqlite, "show", f"{branch}:{module}"))
        database = tmp_path / "tasks.db"
        seed = sqlite3.connect(database)
        seed.executescript((built_sqlite / "seed.sql").read_text())
        seed.close()
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from app.tasks import add_task; "
                "add_task('3f6c2a10-7b1e-4c55-9d2a-1e8b4f0a6c01', 'Ship it', 2, ['frontend', 'urgent'])",
            ],
            cwd=tmp_path,
            env={"SQLITE_PATH": str(database), "PATH": os.environ.get("PATH", "")},
            check=True,
        )
        conn = sqlite3.connect(database)
        rows = conn.execute("SELECT id, project_id, title, priority, labels, created_at FROM tasks").fetchall()
        conn.close()
        assert len(rows) == 2
        (id_a, *stable_a, labels_a, created_a), (id_b, *stable_b, labels_b, created_b) = rows
        assert id_a != id_b and stable_a == stable_b
        labels_a, labels_b = json.loads(labels_a), json.loads(labels_b)
        assert labels_a["tags"] == labels_b["tags"]
        assert labels_a["touched_at"] != labels_b["touched_at"]
        assert created_a != created_b

    def test_sqlite_manifests_discover_their_tables(self) -> None:
        manifests = [path for path in sorted(MANIFEST_DIR.glob("*.yaml")) if _is_sqlite(path)]
        assert len(manifests) == 7
        for path in manifests:
            manifest = load_manifest(path)
            assert manifest.database.observe_datasets == [], path.name
            assert "*.created_at" in manifest.normalize.ignore_fields, path.name


class TestGeneratedMySQLRepo:
    def test_every_mysql_scenario_branch_exists_and_changes_only_its_overlay(self, built_mysql: Path) -> None:
        for scenario in builder.MYSQL_SCENARIOS:
            changed = set(_git(built_mysql, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines())
            overlay = builder.VARIANTS_DIR / scenario.overlay
            expected = {str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()}
            assert changed == expected, scenario.branch

    def test_the_mysql_app_is_buildable_from_every_ref(self, built_mysql: Path) -> None:
        for ref in (builder.BASE_BRANCH, *(s.branch for s in builder.MYSQL_SCENARIOS)):
            tracked = set(_git(built_mysql, "ls-tree", "-r", "--name-only", ref).splitlines())
            assert {"Dockerfile", "requirements.txt", "seed.sql", "app/main.py"} <= tracked, ref


class TestGeneratedRepo:
    def test_every_scenario_branch_exists(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        branches = set(_git(repo_dir, "branch", "--format=%(refname:short)").splitlines())

        assert builder.BASE_BRANCH in branches
        assert {s.branch for s in builder.SCENARIOS} <= branches

    def test_each_branch_changes_only_its_own_overlay(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            changed = _git(
                repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}"
            ).splitlines()
            overlay = builder.VARIANTS_DIR / scenario.overlay
            expected = sorted(
                str(p.relative_to(overlay)) for p in overlay.rglob("*") if p.is_file()
            )
            assert sorted(changed) == expected, scenario.branch

    def test_each_branch_actually_differs_from_main(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            diff = _git(repo_dir, "diff", f"{builder.BASE_BRANCH}..{scenario.branch}")
            assert diff, f"{scenario.branch} is identical to {builder.BASE_BRANCH}"

    def test_the_app_is_buildable_from_every_ref(self, built: tuple[Path, Path]) -> None:
        # Not a Docker build — just that the pieces the Dockerfile and the
        # manifest's start command need are present on each ref.
        repo_dir, _ = built
        for ref in (builder.BASE_BRANCH, *(s.branch for s in builder.SCENARIOS)):
            tracked = set(_git(repo_dir, "ls-tree", "-r", "--name-only", ref).splitlines())
            assert {"Dockerfile", "requirements.txt", "seed.sql", "app/main.py"} <= tracked, ref

    def test_rebuilding_replaces_the_previous_repository(self, tmp_path: Path) -> None:
        repo_dir, build_dir = tmp_path / "repo", tmp_path / "build"
        builder.build(repo_dir, build_dir)
        stale = repo_dir / "stale.txt"
        stale.write_text("left over from an earlier build")

        builder.build(repo_dir, build_dir)

        assert not stale.exists()

    def test_compose_build_context_exists_for_every_scenario(self, built: tuple[Path, Path]) -> None:
        _, build_dir = built
        for scenario in builder.SCENARIOS:
            assert (build_dir / scenario.slug / "Dockerfile").is_file(), scenario.branch


class TestIdentityBranches:
    """The identity benchmark cases (20-28) live in two modules of their own.

    Every overlay replaces a whole file, so an identity branch that touched a
    module an older branch also overlays would quietly change what that older
    branch is compared against. These keep the two sets of modules apart.
    """

    NEW_MODULES = {"app/catalog.py", "app/cart_lines.py"}
    IDENTITY_BRANCHES = {
        "bug/suggest-priciest": "app/catalog.py",
        "bug/in-stock-as-int": "app/catalog.py",
        "noop/reorder-suggestion-keys": "app/catalog.py",
        "bug/line-wrong-product": "app/cart_lines.py",
        "bug/line-qty-cap": "app/cart_lines.py",
        "bug/reserve-skips-first-line": "app/cart_lines.py",
        "bug/lines-subtotal-rounded": "app/cart_lines.py",
        "noop/extract-reserve-helper": "app/cart_lines.py",
        "noop/batch-line-inserts": "app/cart_lines.py",
    }

    def test_each_identity_branch_changes_exactly_its_module(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for branch, module in self.IDENTITY_BRANCHES.items():
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{branch}").splitlines()
            assert changed == [module], branch

    def test_no_other_branch_touches_the_new_modules(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            if scenario.branch in self.IDENTITY_BRANCHES:
                continue
            changed = set(_git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines())
            assert not changed & self.NEW_MODULES, scenario.branch

    def test_main_registers_both_routers(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        main_py = (repo_dir / "app" / "main.py").read_text()
        assert "app.include_router(catalog.router)" in main_py
        assert "app.include_router(cart_lines.router)" in main_py

    def test_identity_manifests_observe_products_explicitly(self) -> None:
        manifests = [load_manifest(p) for p in sorted(MANIFEST_DIR.glob("bench2[0-8]-*.yaml"))]
        targets = {m.compare.target_ref for m in manifests}
        assert targets == set(self.IDENTITY_BRANCHES)
        for manifest in manifests:
            assert manifest.database is not None
            assert "products" in manifest.database.observe_datasets, manifest.compare.target_ref


class TestCartMetaBranches:
    """The JSON-column cases (29-32) live in app/cart_meta.py, which no other branch touches."""

    MODULE = "app/cart_meta.py"
    BRANCHES = {
        "bug/meta-status-overwritten",
        "bug/meta-drops-a-tag",
        "noop/meta-sorted-tags",
        "bug/meta-renames-a-tag",
    }

    def test_each_branch_changes_exactly_cart_meta(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for branch in self.BRANCHES:
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{branch}").splitlines()
            assert changed == [self.MODULE], branch

    def test_no_other_branch_touches_cart_meta(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            if scenario.branch in self.BRANCHES:
                continue
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines()
            assert self.MODULE not in changed, scenario.branch

    def test_main_registers_the_router(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        assert "app.include_router(cart_meta.router)" in (repo_dir / "app" / "main.py").read_text()

    def test_the_manifests_observe_carts_and_cart_meta(self) -> None:
        paths = [p for n in ("29", "30", "31", "32") for p in MANIFEST_DIR.glob(f"bench{n}-*.yaml")]
        manifests = [load_manifest(p) for p in paths]
        assert {m.compare.target_ref for m in manifests} == self.BRANCHES
        for manifest in manifests:
            assert manifest.database is not None
            assert manifest.database.observe_datasets == ["carts", "cart_meta"]

    def test_the_tag_dropping_branch_filters_a_named_tag_not_a_slice(self, built: tuple[Path, Path]) -> None:
        """Slicing the set would drop a different tag each run, and calibration would call it noise."""
        repo_dir, _ = built
        source = _git(repo_dir, "show", f"bug/meta-drops-a-tag:{self.MODULE}")
        assert 'PLACEHOLDER_TAG = "express"' in source
        assert "[1:]" not in source and "[:-1]" not in source


    def test_the_tag_renaming_branch_keeps_the_set_and_the_response(self, built: tuple[Path, Path]) -> None:
        """Order must still vary (a set), and only the stored tag may differ, not the response."""
        repo_dir, _ = built
        base = _git(repo_dir, "show", f"{builder.BASE_BRANCH}:{self.MODULE}")
        source = _git(repo_dir, "show", f"bug/meta-renames-a-tag:{self.MODULE}")
        assert 'CARRIER_TAG_NAMES = {"express": "expedited"}' in source
        assert "list(set(" in source and "sorted(" not in source
        assert source.split("return ")[-1] == base.split("return ")[-1]


class TestNotesBranches:
    """The duplicated-insert cases (49-50) live in app/notes.py, which no other branch touches."""

    MODULE = "app/notes.py"
    BRANCHES = {"bug/note-inserted-twice", "noop/note-insert-helper"}

    def test_each_branch_changes_exactly_notes(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for branch in self.BRANCHES:
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{branch}").splitlines()
            assert changed == [self.MODULE], branch

    def test_no_other_branch_touches_notes(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            if scenario.branch not in self.BRANCHES:
                changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines()
                assert self.MODULE not in changed, scenario.branch

    def test_main_registers_the_router(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        assert "app.include_router(notes.router)" in (repo_dir / "app" / "main.py").read_text()

    def test_the_manifests_observe_carts_and_notes(self) -> None:
        manifests = [load_manifest(p) for n in ("49", "50") for p in MANIFEST_DIR.glob(f"bench{n}-*.yaml")]
        assert {m.compare.target_ref for m in manifests} == self.BRANCHES
        for manifest in manifests:
            assert manifest.database is not None
            assert manifest.database.observe_datasets == ["carts", "notes"]

    def test_the_duplicating_branch_writes_two_copies_with_one_clock(self, built: tuple[Path, Path]) -> None:
        """The copies must be identical apart from their ids, and still differ from base by noted_at alone."""
        repo_dir, _ = built
        source = _git(repo_dir, "show", f"bug/note-inserted-twice:{self.MODULE}")
        assert source.count("datetime.now(") == 1 and source.count("uuid.uuid4()") == 1
        assert source.split("return ")[-1] == _git(repo_dir, "show", f"{builder.BASE_BRANCH}:{self.MODULE}").split("return ")[-1]


class TestChecklistBranches:
    """The noise-aware pairing cases (51-53) live in app/checklist.py, which no other branch touches."""

    MODULE = "app/checklist.py"
    BRANCHES = {"bug/checklist-item-misspelt", "bug/checklist-first-item-twice", "noop/checklist-executemany"}

    def test_each_branch_changes_exactly_checklist(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for branch in self.BRANCHES:
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{branch}").splitlines()
            assert changed == [self.MODULE], branch

    def test_no_other_branch_touches_checklist(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            if scenario.branch not in self.BRANCHES:
                changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines()
                assert self.MODULE not in changed, scenario.branch

    def test_main_registers_the_router(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        assert "app.include_router(checklist.router)" in (repo_dir / "app" / "main.py").read_text()

    def test_the_manifests_observe_carts_and_checklist(self) -> None:
        manifests = [load_manifest(p) for n in ("51", "52", "53") for p in MANIFEST_DIR.glob(f"bench{n}-*.yaml")]
        assert {m.compare.target_ref for m in manifests} == self.BRANCHES
        for manifest in manifests:
            assert manifest.database is not None
            assert manifest.database.observe_datasets == ["carts", "checklist"]

    def test_every_branch_reads_the_clock_once_per_row(self, built: tuple[Path, Path]) -> None:
        """added_at must differ from row to row, copies included: the clock is read where each row is made."""
        repo_dir, _ = built
        for branch in self.BRANCHES | {builder.BASE_BRANCH}:
            source = _git(repo_dir, "show", f"{branch}:{self.MODULE}")
            assert source.count("datetime.now(") == 1 and source.count("uuid.uuid4()") == 1, branch
            assert 'return {"added": len(req.items)}' in source, branch


class TestSettingsBranches:
    """The type-strict delta cases (35-37) live in app/settings.py, which no other branch touches."""

    MODULE = "app/settings.py"
    BRANCHES = {
        "bug/settings-numbers-as-float",
        "bug/settings-flags-as-ints",
        "noop/settings-update-helper",
    }

    def test_each_branch_changes_exactly_settings(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for branch in self.BRANCHES:
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{branch}").splitlines()
            assert changed == [self.MODULE], branch

    def test_no_other_branch_touches_settings(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        for scenario in builder.SCENARIOS:
            if scenario.branch in self.BRANCHES:
                continue
            changed = _git(repo_dir, "diff", "--name-only", f"{builder.BASE_BRANCH}..{scenario.branch}").splitlines()
            assert self.MODULE not in changed, scenario.branch

    def test_main_registers_the_router(self, built: tuple[Path, Path]) -> None:
        repo_dir, _ = built
        assert "app.include_router(settings.router)" in (repo_dir / "app" / "main.py").read_text()

    def test_the_manifests_observe_settings_only(self) -> None:
        paths = [p for n in ("35", "36", "37") for p in MANIFEST_DIR.glob(f"bench{n}-*.yaml")]
        manifests = [load_manifest(p) for p in paths]
        assert {m.compare.target_ref for m in manifests} == self.BRANCHES
        for manifest in manifests:
            assert manifest.database is not None
            assert manifest.database.observe_datasets == ["settings"]

    def test_the_float_branch_leaves_bools_alone(self, built: tuple[Path, Path]) -> None:
        """A bool is an int in Python: float(True) would turn the flag case into this one."""
        repo_dir, _ = built
        source = _git(repo_dir, "show", f"bug/settings-numbers-as-float:{self.MODULE}")
        assert "not isinstance(value, bool)" in source and "float(value)" in source

    def test_every_branch_answers_the_same(self, built: tuple[Path, Path]) -> None:
        """These cases test the database surface only: the response never changes."""
        repo_dir, _ = built
        base = _git(repo_dir, "show", f"{builder.BASE_BRANCH}:{self.MODULE}")
        for branch in self.BRANCHES:
            source = _git(repo_dir, "show", f"{branch}:{self.MODULE}")
            assert source.split("return ")[-1] == base.split("return ")[-1], branch


class TestOverlaySources:
    def test_overlay_touching_an_unknown_path_is_rejected(self, tmp_path: Path) -> None:
        overlay = tmp_path / "overlay"
        (overlay / "app").mkdir(parents=True)
        (overlay / "app" / "not_a_real_module.py").write_text("# nope\n")
        repo = tmp_path / "repo"
        (repo / "app").mkdir(parents=True)

        with pytest.raises(builder.DemoRepoError, match="does not exist"):
            builder._apply_overlay(overlay, repo)

    def test_empty_overlay_is_rejected(self, tmp_path: Path) -> None:
        overlay = tmp_path / "overlay"
        overlay.mkdir()

        with pytest.raises(builder.DemoRepoError, match="empty"):
            builder._apply_overlay(overlay, tmp_path / "repo")


class TestManifestsMatchTheRepo:
    """The manifests and the generator have to agree, or a run dies at checkout."""

    # MySQL manifests run against the MySQL app's repository, MongoDB
    # manifests against the MongoDB app's, SQLite manifests against the SQLite
    # app's; every other manifest runs against shop-api's.

    def test_every_manifest_target_ref_is_a_generated_branch(self, built: tuple[Path, Path]) -> None:
        manifests = sorted(MANIFEST_DIR.glob("*.yaml"))
        assert manifests, f"no manifests found in {MANIFEST_DIR}"
        for path in manifests:
            scenarios, _ = _app_of(path)
            generated = {builder.BASE_BRANCH} | {s.branch for s in scenarios}
            manifest = load_manifest(path)
            assert manifest.compare.base_ref in generated, path.name
            assert manifest.compare.target_ref in generated, path.name

    def test_every_manifest_points_at_the_generated_repository(self) -> None:
        for path in sorted(MANIFEST_DIR.glob("*.yaml")):
            _, expected = _app_of(path)
            assert load_manifest(path).app_dir == expected.resolve(), path.name

    def test_there_is_a_mysql_manifest(self) -> None:
        assert any(_is_mysql(path) for path in MANIFEST_DIR.glob("*.yaml"))

    def test_observed_tables_all_exist_in_the_seed(self, built: tuple[Path, Path], built_mysql: Path) -> None:
        repo_dir, _ = built
        seeds = {
            False: (repo_dir / "seed.sql").read_text().lower(),
            True: (built_mysql / "seed.sql").read_text().lower(),
        }
        for path in sorted(MANIFEST_DIR.glob("*.yaml")):
            manifest = load_manifest(path)
            if manifest.database is None or _is_mongo(path) or _is_sqlite(path):
                continue  # the MongoDB and SQLite manifests name no datasets
            seed_sql = seeds[_is_mysql(path)]
            for table in manifest.database.observe_datasets:
                assert f"create table if not exists {table}" in seed_sql, f"{path.name}: {table}"
