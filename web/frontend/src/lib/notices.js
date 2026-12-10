/**
 * Notices a run carries: plain statements about what its comparison could not
 * establish. The engine sends codes (ComparisonResult.notices); these are the
 * words a reader sees. A run stored before notices existed has none.
 */

export const NOTICE_TEXT = {
  identity_unclassified: {
    title: "Some references could not be checked",
    text:
      "Calibration ran once and no database was observed, so a reference to an existing record " +
      "can't be told apart from an ID this run generated. A response that points at a different " +
      "existing record may go unreported. Run with calibration_runs of 2 or more to cover this.",
  },
  matching_inconclusive: {
    title: "Some findings may not be real",
    text:
      "Matching gave up on a very large, highly symmetric structure, so some of these findings " +
      "may not be real differences. Treat them as leads to check, not as fact.",
  },
  dataset_never_seen: {
    title: "Some named datasets were never there",
    text:
      "observe_datasets names datasets that neither version had at any point of the run, so " +
      "nothing was observed in them. Check the names for typos.",
  },
  unobserved_collection: {
    title: "Some collections are not observed",
    text:
      "The database holds views or time-series collections, which are not observed: a change " +
      "behind them shows only through the collections they read from, if those are observed.",
  },
  unobserved_database_written: {
    title: "The app wrote to a database this run does not observe",
    text:
      "After the workflows ran, databases other than the observed one held data, so changes " +
      "there are not compared.",
  },
  items_unpaired: {
    title: "Some items could not all be paired",
    text:
      "Some records, outbound calls or list elements could not all be paired between the " +
      "versions: a group was left with unpaired items on both sides. An item reported as added " +
      "and another reported as removed there may be the same item, changed.",
  },
  unkeyed_dataset: {
    title: "Some tables have no primary key",
    text:
      "These tables were not observed: a row is compared by its key, and nothing else identifies " +
      "it across snapshots (an implicit row id can be reassigned). Declare a primary key to observe them.",
  },
  unobserved_view: {
    title: "Some views are not observed",
    text:
      "The database holds views, which are not observed: a change behind them shows only through " +
      "the tables they read from, if those are observed.",
  },
  database_untouched: {
    title: "No workflow changed the database",
    text:
      "Every observed dataset held the same records before and after the workflows, in both " +
      "versions. That is expected if the workflows only read; if the app writes data, check that " +
      "it uses the connection the engine gives it.",
  },
  json_unparsed: {
    title: "Some JSON values were compared as text",
    text:
      "Some values in columns declared JSON are not valid JSON, so they were compared as text: " +
      "a change anywhere inside one is reported as a change of the whole value.",
  },
};

/**
 * The notices on a run's result, each with a title and text; unknown codes are
 * shown as they are. A notice about particular datasets or databases names them
 * (result.notice_subjects) at the end of its text.
 */
export function runNotices(result) {
  return (result?.notices ?? []).map((code) => {
    const { title, text } = NOTICE_TEXT[code] ?? { title: "Notice", text: code };
    const subjects = result?.notice_subjects?.[code] ?? [];
    return { code, title, text: subjects.length ? `${text} (${subjects.join(", ")})` : text };
  });
}
