"""Build the git repository the demo scenario manifests compare against.

BehaviorDiff compares two git refs, so the demo needs a real repository with a
real history. This generates one: ``main`` is demo/shop-api as it stands, and
each scenario branch applies one overlay from demo/variants/ on top of it —
so ``git diff main..fix/checkout-validation`` is exactly the change a reviewer
would see on that pull request.

The repository is generated rather than committed because it is derived.
demo/shop-api plus demo/variants/ is the source of truth; this script is how
those become refs. It is safe to re-run — the output directory is rebuilt from
scratch every time.

    python demo/build_demo_repo.py

Writes demo/.demo-repo (cloned by the engine, one image built per ref) and
demo/.demo-build/<branch> (plain trees, for docker-compose's build contexts).

It also writes demo/.demo-repo-mysql the same way from demo/stock-api-mysql:
a second, deliberately tiny app backed by MySQL rather than Postgres, so the
benchmark has a case on the other datastore. Its scenarios are MYSQL_SCENARIOS.

And demo/.demo-repo-mongo from demo/orders-api-mongo, a MongoDB-backed orders
app, for the benchmark's document-store cases. Its scenarios are
MONGO_SCENARIOS.

And demo/.demo-repo-sqlite from demo/tasks-api-sqlite, a SQLite-backed tasks
app. Its scenarios are SQLITE_SCENARIOS. All five outputs are gitignored.
"""

from __future__ import annotations

import argparse
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

# Paths are resolved from this file, never the cwd, so the script behaves the
# same however it is invoked.
DEMO_DIR = Path(__file__).resolve().parent
APP_DIR = DEMO_DIR / "shop-api"
VARIANTS_DIR = DEMO_DIR / "variants"
DEFAULT_REPO_DIR = DEMO_DIR / ".demo-repo"
DEFAULT_BUILD_DIR = DEMO_DIR / ".demo-build"
MYSQL_APP_DIR = DEMO_DIR / "stock-api-mysql"
DEFAULT_MYSQL_REPO_DIR = DEMO_DIR / ".demo-repo-mysql"
MONGO_APP_DIR = DEMO_DIR / "orders-api-mongo"
DEFAULT_MONGO_REPO_DIR = DEMO_DIR / ".demo-repo-mongo"
SQLITE_APP_DIR = DEMO_DIR / "tasks-api-sqlite"
DEFAULT_SQLITE_REPO_DIR = DEMO_DIR / ".demo-repo-sqlite"

BASE_BRANCH = "main"

# Files that exist only to make the working copy work, and have no business in
# a repository that stands in for someone's application.
COPY_EXCLUDES = shutil.ignore_patterns("__pycache__", "*.pyc", ".git")


@dataclass(frozen=True)
class Scenario:
    """One scenario branch: an overlay directory and the commit that applies it."""

    branch: str
    overlay: str
    subject: str
    body: str

    @property
    def slug(self) -> str:
        """Filesystem-safe form of the branch name."""
        return self.branch.replace("/", "-")


SCENARIOS = (
    Scenario(
        branch="fix/checkout-validation",
        overlay="fix-checkout-validation",
        subject="checkout: return 400 on an incomplete address",
        body=(
            "A missing street or zip answered 500, which told the caller nothing and "
            "paged us for a bad request. Answer 400 and name the missing fields.\n\n"
            "Also authorize up front so the provider's latency overlaps validation, "
            "and release the cart on rejection so the customer can edit and retry it."
        ),
    ),
    Scenario(
        branch="fix/retry-logic",
        overlay="fix-retry-logic",
        subject="fulfillment: retry queueing the fulfill job",
        body=(
            "A transient error on the insert dropped the job on the floor and the "
            "order never shipped. Retry the insert so queueing survives one failure."
        ),
    ),
    Scenario(
        branch="fix/response-cleanup",
        overlay="fix-response-cleanup",
        subject="orders: consistent field names and a numeric amount",
        body=(
            "GET /api/orders returned `order_id` where the rest of the API returns "
            "`id`, and a stringly-typed `total`. Rename to `id`/`amount` and return "
            "the amount as a number."
        ),
    ),
    # The bug/ branches are the benchmark set: each seeds exactly one regression
    # on the HTTP surface, and the matching demo/manifests/benchNN-*.yaml is the
    # run that should find it. Their commit messages read like the change was
    # meant, which is the point — a message that announced the regression would
    # tell the classifier the answer.
    Scenario(
        branch="bug/wrong-error-code",
        overlay="bug-wrong-error-code",
        subject="checkout: answer a missing cart with an error document",
        body=(
            "Callers had to handle a 404 body and a success body differently. "
            "Return the error in the response document instead so there is one "
            "shape to parse."
        ),
    ),
    Scenario(
        branch="bug/drop-total-from-response",
        overlay="bug-drop-total-from-response",
        subject="checkout: return the order's identity, not its amount",
        body=(
            "The amount is already on GET /api/orders/{id}, which is the authority "
            "on it. Drop it from the checkout response so the two cannot disagree."
        ),
    ),
    Scenario(
        branch="bug/wrong-content-type",
        overlay="bug-wrong-content-type",
        subject="orders: render an order as key=value text",
        body=(
            "The order-label printer reads GET /api/orders/{id} and has no JSON "
            "parser. Render the order as a flat line of key=value pairs."
        ),
    ),
    Scenario(
        branch="bug/swallow-not-found",
        overlay="bug-swallow-not-found",
        subject="fulfillment: report zero jobs for an order that is gone",
        body=(
            "A batch of fulfill calls died on the first order that had been "
            "cancelled. Report that nothing was scheduled instead of failing."
        ),
    ),
    Scenario(
        branch="bug/hardcode-cart-total",
        overlay="bug-hardcode-cart-total",
        subject="carts: price the cart on discount and checkout, not on create",
        body=(
            "Creating a cart priced the items, then discount and checkout priced "
            "them again. Start a new cart at zero and price it once, later."
        ),
    ),
    Scenario(
        branch="bug/break-discount-math",
        overlay="bug-break-discount-math",
        subject="carts: retune the discount rate",
        body="Move DISCOUNT_MULTIPLIER to the rate the current promotion runs at.",
    ),
    Scenario(
        branch="bug/skip-payment-record",
        overlay="bug-skip-payment-record",
        subject="payment: stop copying authorizations into payment_calls",
        body=(
            "The provider is the ledger of record for an authorization, and the "
            "local copy is a second place for the same fact to live. Drop the "
            "insert and read authorizations from the provider."
        ),
    ),
    Scenario(
        branch="bug/wrong-order-status",
        overlay="bug-wrong-order-status",
        subject="checkout: write a new order as pending",
        body=(
            "An order was confirmed before anything had picked it up. Write it "
            "as pending; fulfillment moves it to confirmed when it takes it."
        ),
    ),
    Scenario(
        branch="bug/double-fulfill-job",
        overlay="bug-double-fulfill-job",
        subject="fulfillment: queue the pick and the ship legs together",
        body=(
            "Shipping waited on picking to be enqueued before it could start. "
            "Queue both legs up front so a free worker can take either."
        ),
    ),
    Scenario(
        branch="bug/orphan-order",
        overlay="bug-orphan-order",
        subject="checkout: let the order stand on its own",
        body=(
            "An order carries the amount it was placed for, so holding the cart "
            "behind it only keeps a finished cart from being swept up. Write the "
            "order without the back-reference."
        ),
    ),
    Scenario(
        branch="bug/corrupt-discount-total",
        overlay="bug-corrupt-discount-total",
        subject="carts: record the discount code, price it at checkout",
        body=(
            "Applying a code rewrote the cart's total, so a second code compounded "
            "on the first. Record the code and let checkout price it once."
        ),
    ),
    Scenario(
        branch="bug/skip-payment-auth",
        overlay="bug-skip-payment-auth",
        subject="checkout: authorize at capture, not at checkout",
        body=(
            "Checkout held the customer for a provider round-trip before it would "
            "take the order. Record the order and let the shipper authorize when "
            "it captures."
        ),
    ),
    Scenario(
        branch="bug/double-payment-auth",
        overlay="bug-double-payment-auth",
        subject="checkout: hold the funds, then settle them",
        body=(
            "A single call left the funds held with nothing settling them. Take "
            "the authorization and then capture it before writing the order."
        ),
    ),
    Scenario(
        branch="bug/wrong-payment-amount",
        overlay="bug-wrong-payment-amount",
        subject="payment: let the provider price the authorization",
        body=(
            "The amount was restated on a request for a cart the provider already "
            "holds, so the two could disagree. Stop sending our own figure."
        ),
    ),
    # The noop/ branches are the control half of the benchmark set. Each changes
    # a module without changing what it does, so the run that compares it should
    # find nothing at all — which is what the precision number is made of.
    Scenario(
        branch="noop/rename-internal-var",
        overlay="noop-rename-internal-var",
        subject="checkout: name the cart row for what it holds",
        body=(
            "`row` says where the value came from and not what it is, in a "
            "function that goes on to read three more rows."
        ),
    ),
    Scenario(
        branch="noop/add-logging",
        overlay="noop-add-logging",
        subject="fulfillment: log the order being fulfilled",
        body=(
            "A queued job that never shipped left nothing behind to say the call "
            "had arrived. Log the order on the way in."
        ),
    ),
    Scenario(
        branch="noop/reorder-imports",
        overlay="noop-reorder-imports",
        subject="orders: sort the imports",
        body="Alphabetical, like the rest of the modules.",
    ),
    # The noise/ pair is the calibration case. Both branches answer checkout
    # with a random confirmation code that no normalize rule covers; the second
    # only renames a local on top of the first, so comparing the two has no
    # behavioral difference — the code differs on every run, by design.
    Scenario(
        branch="noise/confirmation-code",
        overlay="noise-confirmation-code",
        subject="checkout: hand back a confirmation code",
        body="Support asks customers for something short to quote; an order id is not that.",
    ),
    Scenario(
        branch="noise/confirmation-code-rename",
        overlay="noise-confirmation-code-rename",
        subject="checkout: name the cart row for what it holds",
        body="Same rename as noop/rename-internal-var, on top of the confirmation code.",
    ),
    # Identity cases: bugs and controls in the catalog and cart-line modules,
    # which deal in seeded product ids and ids each run generates. Each one is
    # a shape of change that comparing by position, by placeholder or loosely
    # by type got wrong; the benchNN manifest says which.
    Scenario(
        branch="bug/suggest-priciest",
        overlay="bug-suggest-priciest",
        subject="catalog: reuse the featured-products query for suggestions",
        body=(
            "The suggestion and the storefront's featured row ranked products "
            "with two different queries. Share the featured query so the two "
            "cannot drift apart."
        ),
    ),
    Scenario(
        branch="bug/in-stock-as-int",
        overlay="bug-in-stock-as-int",
        subject="catalog: compute in_stock in SQL",
        body=(
            "The product lookup fetched the stock count only to compare it with "
            "zero. Let the database answer the question and drop the count."
        ),
    ),
    Scenario(
        branch="noop/reorder-suggestion-keys",
        overlay="noop-reorder-suggestion-keys",
        subject="catalog: build the suggestion response from a dict literal",
        body="Every other route returns a literal; this one was the odd dict() call out.",
    ),
    Scenario(
        branch="bug/line-wrong-product",
        overlay="bug-line-wrong-product",
        subject="cart_lines: accept skus without a color suffix",
        body=(
            "The old mobile app sends the base sku (MUG, HAT) and every one of "
            "those adds answered 422. Match on the part before the first dash "
            "so those clients can add to a cart again."
        ),
    ),
    Scenario(
        branch="bug/line-qty-cap",
        overlay="bug-line-qty-cap",
        subject="cart_lines: move the per-line cap into a constant",
        body="The clamp was a literal in the insert; name it and say what it does.",
    ),
    Scenario(
        branch="bug/reserve-skips-first-line",
        overlay="bug-reserve-skips-first-line",
        subject="cart_lines: drop the summary-row handling from reserve",
        body=(
            "The reserve query used to lead with a summary row for the whole "
            "cart. It reads the lines straight from cart_lines now, so there is "
            "nothing left to special-case."
        ),
    ),
    Scenario(
        branch="bug/lines-subtotal-rounded",
        overlay="bug-lines-subtotal-rounded",
        subject="cart_lines: show line subtotals in whole dollars",
        body=(
            "The cart page shows prices without cents, and rounding each line "
            "there disagreed with the totals. Round once, where the lines are built."
        ),
    ),
    Scenario(
        branch="noop/extract-reserve-helper",
        overlay="noop-extract-reserve-helper",
        subject="cart_lines: extract the warehouse call into a helper",
        body="reserve() read as two jobs in one function; give the warehouse call its own.",
    ),
    Scenario(
        branch="noop/batch-line-inserts",
        overlay="noop-batch-line-inserts",
        subject="cart_lines: insert cart lines in one batch",
        body=(
            "A twenty-line cart made twenty round-trips to the database. Build "
            "the rows first and send them with executemany."
        ),
    ),
    Scenario(
        branch="bug/meta-status-overwritten",
        overlay="bug-meta-status-overwritten",
        subject="cart_meta: start every cart's metadata as open",
        body=(
            "Clients were sending whatever status they last saw, so stale tabs "
            "moved carts backwards. Store the initial status here and let "
            "checkout advance it."
        ),
    ),
    Scenario(
        branch="bug/meta-drops-a-tag",
        overlay="bug-meta-drops-a-tag",
        subject="cart_meta: skip the placeholder tag",
        body=(
            "The storefront sends 'express' as a stand-in until the shopper "
            "picks a delivery option, and it showed up on carts as if it were "
            "chosen. Filter the placeholder out before storing the tags."
        ),
    ),
    Scenario(
        branch="noop/meta-sorted-tags",
        overlay="noop-meta-sorted-tags",
        subject="cart_meta: store tags sorted",
        body="The stored tag list came back in a different order on every deploy; sort it so diffs of the table read cleanly.",
    ),
    Scenario(
        branch="bug/meta-renames-a-tag",
        overlay="bug-meta-renames-a-tag",
        subject="cart_meta: use the carrier's name for the express tier",
        body=(
            "The label printer and the carrier's API both call the express tier "
            "'expedited', and every shipment needed a lookup to translate our tag. "
            "Store the carrier's name so the tag can be passed through as is."
        ),
    ),
    Scenario(
        branch="bug/settings-numbers-as-float",
        overlay="bug-settings-numbers-as-float",
        subject="settings: store numeric settings as floats",
        body="Readers of the settings table had to handle both ints and floats; store every number as a float.",
    ),
    Scenario(
        branch="bug/settings-flags-as-ints",
        overlay="bug-settings-flags-as-ints",
        subject="settings: store flags as 0/1 for the mobile client",
        body="The mobile client reads every flag as a number; store booleans as 0 or 1.",
    ),
    Scenario(
        branch="noop/settings-update-helper",
        overlay="noop-settings-update-helper",
        subject="settings: extract the UPDATE into a helper",
        body="Pull the write out of the route so other callers can reuse it. No behaviour change.",
    ),
    Scenario(
        branch="bug/note-inserted-twice",
        overlay="bug-note-inserted-twice",
        subject="notes: show each note on the cart's timeline too",
        body="Support reads the timeline, not the notes list; write the note to both.",
    ),
    Scenario(
        branch="noop/note-insert-helper",
        overlay="noop-note-insert-helper",
        subject="notes: extract the INSERT into a helper",
        body="So the import job can add notes the same way. No behaviour change.",
    ),
    Scenario(
        branch="bug/checklist-item-misspelt",
        overlay="bug-checklist-item-misspelt",
        subject="checklist: store items under their scanner names",
        body="The warehouse scanners print their own names for each step; store those so the two match.",
    ),
    Scenario(
        branch="bug/checklist-first-item-twice",
        overlay="bug-checklist-first-item-twice",
        subject="checklist: start the checklist with its first step",
        body="Write the first step up front so a new checklist shows a current step straight away.",
    ),
    Scenario(
        branch="noop/checklist-executemany",
        overlay="noop-checklist-executemany",
        subject="checklist: insert the items in one executemany",
        body="One round trip instead of one per item. No behaviour change.",
    ),
)

# The MySQL app's scenarios. Overlays still live in demo/variants/, prefixed
# mysql- so it is clear which app they apply to.
MYSQL_SCENARIOS = (
    Scenario(
        branch="bug/skip-stock-decrement",
        overlay="mysql-bug-skip-stock-decrement",
        subject="orders: reserve stock when the order ships, not when it is placed",
        body=(
            "Placing an order held a row lock on the SKU's inventory for the whole "
            "request. Record the order now and let shipping take it off the shelf."
        ),
    ),
)


# The MongoDB app's scenarios, benchmark cases 38-48. Overlays are prefixed mongo-.
MONGO_SCENARIOS = (
    Scenario(
        branch="bug/shipping-method-overwritten",
        overlay="mongo-bug-shipping-method-overwritten",
        subject="orders: ship express by default",
        body="The courier contract now covers express at the standard rate, so quote it for every order.",
    ),
    Scenario(
        branch="bug/line-wrong-product-id",
        overlay="mongo-bug-line-wrong-product-id",
        subject="orders: take each line's product id from the id cache",
        body="Saves carrying the product lookup's whole document into the line.",
    ),
    Scenario(
        branch="bug/name-update-rewrites-price-as-double",
        overlay="mongo-bug-name-update-rewrites-price-as-double",
        subject="products: rename by replacing the whole document",
        body="Write the product back whole so every field passes through the same normalization.",
    ),
    Scenario(
        branch="bug/stock-inc-as-int64",
        overlay="mongo-bug-stock-inc-as-int64",
        subject="orders: decrement stock with a 64-bit increment",
        body="Avoid overflow when a bulk restock pushes stock past the 32-bit range.",
    ),
    Scenario(
        branch="bug/events-collection-typo",
        overlay="mongo-bug-events-collection-typo",
        subject="events: tidy up record_event",
        body="No behaviour change intended.",
    ),
    Scenario(
        branch="bug/order-id-as-string",
        overlay="mongo-bug-order-id-as-string",
        subject="orders: store the order id as a string",
        body="Clients and logs then see the same value the database holds.",
    ),
    Scenario(
        branch="bug/get-order-wrong-product",
        overlay="mongo-bug-get-order-wrong-product",
        subject="orders: show the featured product on an order's first line",
        body="Merchandising wants the featured product surfaced wherever an order is shown.",
    ),
    Scenario(
        branch="noop/order-doc-field-order",
        overlay="mongo-noop-order-doc-field-order",
        subject="orders: group the order document's fields by purpose",
        body="Status first, then shipping, tags and lines. No behaviour change.",
    ),
    Scenario(
        branch="noop/tags-sorted",
        overlay="mongo-noop-tags-sorted",
        subject="orders: store tags sorted",
        body="Each tag still appears once; only the stored order becomes stable.",
    ),
    Scenario(
        branch="noop/events-insert-many",
        overlay="mongo-noop-events-insert-many",
        subject="events: write events with insert_many",
        body="So a batch of events can be written the same way later. No behaviour change.",
    ),
)


# The SQLite app's scenarios, benchmark cases 54-60. Overlays are prefixed sqlite-.
SQLITE_SCENARIOS = (
    Scenario(
        branch="bug/priority-from-query-string",
        overlay="sqlite-bug-priority-from-query-string",
        subject="tasks: store priority as received",
        body="Priority can arrive from a query string, so keep the value the client sent.",
    ),
    Scenario(
        branch="bug/tag-renamed",
        overlay="sqlite-bug-tag-renamed",
        subject="tasks: call the urgent tag high-priority",
        body="The board renamed the label; new tasks should use the new name.",
    ),
    Scenario(
        branch="bug/task-archives-project",
        overlay="sqlite-bug-task-archives-project",
        subject="projects: mark a project planned once work is filed under it",
        body="Planning is done when the first task lands.",
    ),
    Scenario(
        branch="bug/task-inserted-twice",
        overlay="sqlite-bug-task-inserted-twice",
        subject="tasks: retry the insert once",
        body="A busy database file occasionally drops the first write.",
    ),
    Scenario(
        branch="noop/tags-sorted",
        overlay="sqlite-noop-tags-sorted",
        subject="tasks: store tags sorted",
        body="Each tag still appears once; only the stored order becomes stable.",
    ),
    Scenario(
        branch="noop/wal-journal",
        overlay="sqlite-noop-wal-journal",
        subject="tasks: open the database in WAL mode",
        body="Readers stop waiting on writers. No behaviour change.",
    ),
    Scenario(
        branch="noop/compact-json",
        overlay="sqlite-noop-compact-json",
        subject="tasks: write labels as compact, key-sorted JSON",
        body="Same labels, fewer bytes. No behaviour change.",
    ),
)


class DemoRepoError(Exception):
    """Raised when the demo repository cannot be built."""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-dir", type=Path, default=DEFAULT_REPO_DIR, help="where to write the git repository")
    parser.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR, help="where to write the plain per-branch trees")
    parser.add_argument(
        "--mysql-repo-dir", type=Path, default=DEFAULT_MYSQL_REPO_DIR, help="where to write the MySQL app's repository"
    )
    parser.add_argument(
        "--mongo-repo-dir", type=Path, default=DEFAULT_MONGO_REPO_DIR, help="where to write the MongoDB app's repository"
    )
    parser.add_argument(
        "--sqlite-repo-dir", type=Path, default=DEFAULT_SQLITE_REPO_DIR, help="where to write the SQLite app's repository"
    )
    args = parser.parse_args(argv)

    try:
        build(args.repo_dir, args.build_dir)
        build_mysql(args.mysql_repo_dir)
        build_mongo(args.mongo_repo_dir)
        build_sqlite(args.sqlite_repo_dir)
    except DemoRepoError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"\nBuilt {_display(args.repo_dir)} with {len(SCENARIOS) + 1} refs:")
    print(f"  {BASE_BRANCH}")
    for scenario in SCENARIOS:
        print(f"  {scenario.branch}")
    print(f"\nBuilt {_display(args.mysql_repo_dir)} with {len(MYSQL_SCENARIOS) + 1} refs:")
    print(f"  {BASE_BRANCH}")
    for scenario in MYSQL_SCENARIOS:
        print(f"  {scenario.branch}")
    print(f"\nBuilt {_display(args.mongo_repo_dir)} with {len(MONGO_SCENARIOS) + 1} refs:")
    print(f"  {BASE_BRANCH}")
    for scenario in MONGO_SCENARIOS:
        print(f"  {scenario.branch}")
    print(f"\nBuilt {_display(args.sqlite_repo_dir)} with {len(SQLITE_SCENARIOS) + 1} refs:")
    print(f"  {BASE_BRANCH}")
    for scenario in SQLITE_SCENARIOS:
        print(f"  {scenario.branch}")
    print("\nThe scenario manifests in demo/manifests/ point at it. Run one with:")
    print("  python cli.py demo/manifests/scenario1-checkout-validation.yaml")
    print("or trigger it from the dashboard at /runs/new.")
    return 0


def build(repo_dir: Path, build_dir: Path) -> None:
    """Create the demo repository and the per-branch trees, replacing any existing ones."""
    shutil.rmtree(build_dir, ignore_errors=True)
    _build_repo(APP_DIR, SCENARIOS, repo_dir)

    # Plain trees for docker-compose, which builds images from directories
    # rather than refs.
    build_dir.mkdir(parents=True)
    for scenario in SCENARIOS:
        _git(repo_dir, "checkout", "--quiet", scenario.branch)
        shutil.copytree(repo_dir, build_dir / scenario.slug, ignore=COPY_EXCLUDES)
    _git(repo_dir, "checkout", "--quiet", BASE_BRANCH)


def build_mysql(repo_dir: Path) -> None:
    """Create the MySQL app's repository, replacing any existing one.

    No docker-compose trees: the MySQL scenario only runs through the engine.
    """
    _build_repo(MYSQL_APP_DIR, MYSQL_SCENARIOS, repo_dir)


def build_mongo(repo_dir: Path) -> None:
    """Create the MongoDB app's repository, replacing any existing one. Engine-only, like the MySQL app."""
    _build_repo(MONGO_APP_DIR, MONGO_SCENARIOS, repo_dir)


def build_sqlite(repo_dir: Path) -> None:
    """Create the SQLite app's repository, replacing any existing one. Engine-only, like the MySQL app."""
    _build_repo(SQLITE_APP_DIR, SQLITE_SCENARIOS, repo_dir)


def _build_repo(app_dir: Path, scenarios: tuple[Scenario, ...], repo_dir: Path) -> None:
    """main is app_dir as it stands; each scenario is one overlay commit off main."""
    _check_sources(app_dir, scenarios)

    shutil.rmtree(repo_dir, ignore_errors=True)
    repo_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(app_dir, repo_dir, ignore=COPY_EXCLUDES)

    _git(repo_dir, "init", "--quiet", f"--initial-branch={BASE_BRANCH}")
    # Committer identity is set on the repo so the script works on a machine
    # with no global git config.
    _git(repo_dir, "config", "user.name", "BehaviorDiff Demo")
    _git(repo_dir, "config", "user.email", "demo@behaviordiff.local")
    _commit_all(repo_dir, f"{app_dir.name}: initial import", "The application as it stands on main.")
    print(f"{app_dir.name} {BASE_BRANCH}: {_describe(repo_dir)}")

    for scenario in scenarios:
        _build_branch(repo_dir, scenario, app_dir)

    _git(repo_dir, "checkout", "--quiet", BASE_BRANCH)


def _build_branch(repo_dir: Path, scenario: Scenario, app_dir: Path = APP_DIR) -> None:
    overlay = VARIANTS_DIR / scenario.overlay
    _git(repo_dir, "checkout", "--quiet", "-b", scenario.branch, BASE_BRANCH)

    changed = _apply_overlay(overlay, repo_dir, app_dir)
    _commit_all(repo_dir, scenario.subject, scenario.body)
    print(f"{scenario.branch}: {_describe(repo_dir)} ({', '.join(changed)})")


def _apply_overlay(overlay: Path, repo_dir: Path, app_dir: Path = APP_DIR) -> list[str]:
    """Copy an overlay tree over the checkout. Returns the paths it replaced.

    An overlay may only replace files that already exist: it stands for an edit
    to the application, and a stray path silently adding a new module is much
    more likely a typo than an intention.
    """
    replaced: list[str] = []
    for source in sorted(p for p in overlay.rglob("*") if p.is_file()):
        relative = source.relative_to(overlay)
        destination = repo_dir / relative
        if not destination.is_file():
            raise DemoRepoError(
                f"overlay {overlay.name} has {relative}, which does not exist in {app_dir.name}"
            )
        shutil.copy2(source, destination)
        replaced.append(str(relative))
    if not replaced:
        raise DemoRepoError(f"overlay {overlay.name} is empty — nothing to change")
    return replaced


def _check_sources(app_dir: Path = APP_DIR, scenarios: tuple[Scenario, ...] = SCENARIOS) -> None:
    if not (app_dir / "Dockerfile").is_file():
        raise DemoRepoError(f"no Dockerfile in {app_dir}")
    for scenario in scenarios:
        overlay = VARIANTS_DIR / scenario.overlay
        if not overlay.is_dir():
            raise DemoRepoError(f"missing overlay directory for {scenario.branch}: {overlay}")


def _commit_all(repo_dir: Path, subject: str, body: str) -> None:
    _git(repo_dir, "add", "--all")
    _git(repo_dir, "commit", "--quiet", "-m", subject, "-m", body)


def _describe(repo_dir: Path) -> str:
    return _git(repo_dir, "rev-parse", "--short", "HEAD").strip()


def _git(repo_dir: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise DemoRepoError("git executable not found on PATH") from exc
    except subprocess.CalledProcessError as exc:
        raise DemoRepoError(f"git {shlex.join(args)} failed in {repo_dir}:\n{exc.stderr.strip()}") from exc
    return result.stdout


def _display(path: Path) -> str:
    """Path relative to the project root when it is under it, for readable output."""
    try:
        return str(path.resolve().relative_to(DEMO_DIR.parent))
    except ValueError:
        return str(path)


if __name__ == "__main__":
    raise SystemExit(main())
