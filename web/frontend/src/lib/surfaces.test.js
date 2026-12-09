import { describe, expect, it } from "vitest";
import {
  categoryBadgeLabel,
  databaseLabel,
  datastoreVocabulary,
  findingSummary,
  measuredSuppressed,
  suppressedBreakdown,
  totalSuppressed,
  CATEGORY_BADGE,
} from "./surfaces";

describe("categoryBadgeLabel", () => {
  it("badges a database finding with its concrete engine", () => {
    expect(categoryBadgeLabel({ category: "database", database_type: "mysql" })).toBe("MySQL");
    expect(categoryBadgeLabel({ category: "database", database_type: "postgres" })).toBe("Postgres");
  });

  it("falls back to the neutral surface when the engine is unknown or missing", () => {
    expect(categoryBadgeLabel({ category: "database" })).toBe("database");
    expect(categoryBadgeLabel({ category: "database", database_type: "cassandra" })).toBe("cassandra");
  });

  it("leaves other surfaces as their category", () => {
    expect(categoryBadgeLabel({ category: "http", database_type: "mysql" })).toBe("http");
    expect(categoryBadgeLabel({ category: "outbound" })).toBe("outbound");
  });
});

describe("databaseLabel", () => {
  it("is null without an engine", () => {
    expect(databaseLabel(undefined)).toBeNull();
  });
});

describe("totalSuppressed", () => {
  it("sums http and database suppression", () => {
    expect(totalSuppressed({ http_suppressed: 2, database_suppressed: 3 })).toBe(5);
    expect(totalSuppressed(undefined)).toBe(0);
  });

  it("colours the database surface", () => {
    expect(CATEGORY_BADGE.database).toBe("badge-purple");
  });
});

describe("suppressedBreakdown", () => {
  it("splits suppressed differences into rule and measurement", () => {
    const noise = {
      http_suppressed: 4,
      database_suppressed: 1,
      measured_http_suppressed: 2,
      measured_database_suppressed: 0,
    };
    expect(measuredSuppressed(noise)).toBe(2);
    expect(suppressedBreakdown(noise)).toBe("3 by rule, 2 by measurement");
  });

  it("says nothing extra when measurement suppressed nothing, as in runs stored before calibration", () => {
    expect(suppressedBreakdown({ http_suppressed: 2, database_suppressed: 0 })).toBe("");
    expect(suppressedBreakdown(null)).toBe("");
  });
});

describe("datastoreVocabulary", () => {
  it("gives the SQL engines their native table/row words", () => {
    expect(datastoreVocabulary("postgres")).toEqual({ dataset: "table", record: "row" });
    expect(datastoreVocabulary("mysql")).toEqual({ dataset: "table", record: "row" });
    expect(datastoreVocabulary("sqlite")).toEqual({ dataset: "table", record: "row" });
  });

  it("gives MongoDB its collection/document words", () => {
    expect(datastoreVocabulary("mongodb")).toEqual({ dataset: "collection", record: "document" });
  });

  it("falls back to the neutral words for an engine it does not know", () => {
    expect(datastoreVocabulary("mongo")).toEqual({ dataset: "dataset", record: "record" });
    expect(datastoreVocabulary(undefined)).toEqual({ dataset: "dataset", record: "record" });
  });
});

describe("findingSummary", () => {
  const database = (summary, database_type) => ({ category: "database", summary, database_type });

  it("shows a SQL engine's database findings in rows", () => {
    expect(findingSummary(database("record inserted into orders", "postgres"))).toBe("row inserted into orders");
    expect(findingSummary(database("record deleted from carts", "mysql"))).toBe("row deleted from carts");
    expect(findingSummary(database("record modified in orders (key={'id': 1})", "postgres")))
      .toBe("row modified in orders (key={'id': 1})");
  });

  it("shows MongoDB's database findings in documents, badged MongoDB", () => {
    expect(findingSummary(database("record inserted into orders_events", "mongodb")))
      .toBe("document inserted into orders_events");
    expect(categoryBadgeLabel({ category: "database", database_type: "mongodb" })).toBe("MongoDB");
  });

  it("shows SQLite's database findings in rows, badged SQLite", () => {
    expect(findingSummary(database("record modified in tasks (key={'id': 'a'})", "sqlite")))
      .toBe("row modified in tasks (key={'id': 'a'})");
    expect(categoryBadgeLabel({ category: "database", database_type: "sqlite" })).toBe("SQLite");
  });

  it("keeps the neutral word for an engine without a vocabulary entry", () => {
    expect(findingSummary(database("record inserted into orders", undefined))).toBe("record inserted into orders");
  });

  it("leaves other surfaces and unrecognized summaries as written", () => {
    expect(findingSummary({ category: "http", summary: "record inserted into nothing" }))
      .toBe("record inserted into nothing");
    expect(findingSummary(database("something else entirely", "postgres"))).toBe("something else entirely");
    expect(findingSummary(null)).toBe("");
  });
});
