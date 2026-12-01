import { describe, expect, it } from "vitest";
import {
  categoryBadgeLabel,
  databaseLabel,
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
