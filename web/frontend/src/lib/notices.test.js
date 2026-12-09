import { describe, expect, it } from "vitest";
import { runNotices } from "./notices";

describe("runNotices", () => {
  it("explains each notice code in plain language", () => {
    const notices = runNotices({ notices: ["identity_unclassified", "matching_inconclusive"] });
    expect(notices.map((n) => n.code)).toEqual(["identity_unclassified", "matching_inconclusive"]);
    expect(notices[0].text).toMatch(/can't be told apart from an ID this run generated/);
    expect(notices[1].title).toBe("Some findings may not be real");
  });

  it("names the datasets or databases a notice is about", () => {
    const [notice] = runNotices({
      notices: ["unobserved_database_written"],
      notice_subjects: { unobserved_database_written: ["audit", "shop"] },
    });
    expect(notice.title).toBe("The app wrote to a database this run does not observe");
    expect(notice.text).toMatch(/\(audit, shop\)$/);
  });

  it("has words for every notice the engine raises about the database surface", () => {
    const codes = [
      "dataset_never_seen",
      "unobserved_collection",
      "unobserved_database_written",
      "unkeyed_dataset",
      "unobserved_view",
      "json_unparsed",
      "database_untouched",
    ];
    for (const notice of runNotices({ notices: codes })) {
      expect(notice.title).not.toBe("Notice");
    }
  });

  it("says no workflow changed the database and names the connection to check", () => {
    const [notice] = runNotices({
      notices: ["database_untouched"],
      notice_subjects: { database_untouched: ["open the file at SQLITE_PATH, not a path in the app's own code"] },
    });
    expect(notice.title).toBe("No workflow changed the database");
    expect(notice.text).toMatch(/check that it uses the connection the engine gives it/);
    expect(notice.text).toMatch(/\(open the file at SQLITE_PATH, not a path in the app's own code\)$/);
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
