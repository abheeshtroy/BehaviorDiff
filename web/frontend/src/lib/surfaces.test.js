import { describe, expect, it } from "vitest";
import { categoryBadgeLabel, databaseLabel, totalSuppressed, CATEGORY_BADGE } from "./surfaces";

describe("categoryBadgeLabel", () => {
  it("badges a database finding with its concrete engine", () => {
    expect(categoryBadgeLabel({ category: "database", database_type: "mysql" })).toBe("MySQL");
    expect(categoryBadgeLabel({ category: "database", database_type: "postgres" })).toBe("Postgres");
  });

  it("falls back to the neutral surface when the engine is unknown or missing", () => {
    expect(categoryBadgeLabel({ category: "database" })).toBe("database");
    expect(categoryBadgeLabel({ category: "database", database_type: "sqlite" })).toBe("sqlite");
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
