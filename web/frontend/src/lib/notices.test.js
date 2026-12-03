import { describe, expect, it } from "vitest";
import { runNotices } from "./notices";

describe("runNotices", () => {
  it("explains each notice code in plain language", () => {
    const notices = runNotices({ notices: ["identity_unclassified", "matching_inconclusive"] });
    expect(notices.map((n) => n.code)).toEqual(["identity_unclassified", "matching_inconclusive"]);
    expect(notices[0].text).toMatch(/can't be told apart from an ID this run generated/);
    expect(notices[1].title).toBe("Some findings may not be real");
  });

  it("shows an unknown code as it is rather than dropping it", () => {
    expect(runNotices({ notices: ["something_new"] })).toEqual([
      { code: "something_new", title: "Notice", text: "something_new" },
    ]);
  });

  it("has nothing to say for a run stored before notices existed", () => {
    expect(runNotices({ findings: [] })).toEqual([]);
    expect(runNotices(null)).toEqual([]);
  });
});
