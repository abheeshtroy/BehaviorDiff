/**
 * Observation surfaces, and how a finding on one is labeled.
 *
 * The engine names the database surface neutrally — category "database", stage
 * "observing_database" — and records which engine backs it separately, in
 * `database_type`. So a finding's category says *where* it was observed and its
 * badge says *what* was observed: a MySQL row change is a "database" finding
 * badged "MySQL". Every place that badges a finding goes through here, so the
 * set of known engines lives in one map.
 */

/** Display name for each `database_type` the engine emits. */
export const DATABASE_LABELS = {
  postgres: "Postgres",
  mysql: "MySQL",
  mongodb: "MongoDB",
  sqlite: "SQLite",
};

/**
 * Each engine's native words for the datastore vocabulary.
 *
 * The engine and the API speak family-neutral terms — a *dataset* of
 * *records* — so the same payload fits SQL tables and document collections
 * alike. What a user reads should be their own engine's words, so displayed
 * text goes through here: a Postgres user sees "row modified in orders".
 * An engine missing from the map shows the neutral words.
 */
export const DATASTORE_VOCABULARY = {
  postgres: { dataset: "table", record: "row" },
  mysql: { dataset: "table", record: "row" },
  mongodb: { dataset: "collection", record: "document" },
  sqlite: { dataset: "table", record: "row" },
};

const NEUTRAL_VOCABULARY = { dataset: "dataset", record: "record" };

/** The words an engine uses for a dataset and a record. */
export function datastoreVocabulary(databaseType) {
  return DATASTORE_VOCABULARY[databaseType] ?? NEUTRAL_VOCABULARY;
}

/**
 * A finding's summary as the user should read it. The comparator writes
 * database summaries as "record inserted into orders"; this puts the
 * finding's own engine's word for a record in front. Everything else, and
 * any summary not in that grammar, is returned as written.
 */
export function findingSummary(finding) {
  const summary = finding?.summary ?? "";
  if (finding?.category !== "database") return summary;
  const { record } = datastoreVocabulary(finding.database_type);
  return summary.replace(/^record (inserted into|deleted from|modified in) /, `${record} $1 `);
}

/** Badge colour per category. */
export const CATEGORY_BADGE = {
  http: "badge-blue",
  database: "badge-purple",
  outbound: "badge-orange",
  latency: "badge-muted",
};

/** Card accent stripe per category. */
export const CATEGORY_ACCENT = {
  http: "accent-http",
  database: "accent-database",
  outbound: "accent-outbound",
  latency: "accent-latency",
};

/** The engine's display name, or null when there is none to show. */
export function databaseLabel(databaseType) {
  if (!databaseType) return null;
  return DATABASE_LABELS[databaseType] ?? databaseType;
}

/**
 * The text on a finding's badge: the concrete engine for a database finding
 * that names one, the category otherwise.
 */
export function categoryBadgeLabel(finding) {
  if (!finding) return "";
  if (finding.category === "database") {
    return databaseLabel(finding.database_type) ?? "database";
  }
  return finding.category ?? "";
}

/** Everything normalization suppressed, across surfaces. */
export function totalSuppressed(noise) {
  return (noise?.http_suppressed ?? 0) + (noise?.database_suppressed ?? 0);
}

/** The part of totalSuppressed that only calibration's measurement suppressed. */
export function measuredSuppressed(noise) {
  return (noise?.measured_http_suppressed ?? 0) + (noise?.measured_database_suppressed ?? 0);
}

/**
 * "3 by rule, 2 by measurement" — or "" when measurement suppressed nothing,
 * so a rules-only run (and every run stored before calibration) reads as before.
 */
export function suppressedBreakdown(noise) {
  const measured = measuredSuppressed(noise);
  if (measured === 0) return "";
  return `${totalSuppressed(noise) - measured} by rule, ${measured} by measurement`;
}
