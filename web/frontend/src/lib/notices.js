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
};

/** The notices on a run's result, each with a title and text; unknown codes are shown as they are. */
export function runNotices(result) {
  return (result?.notices ?? []).map((code) => ({
    code,
    ...(NOTICE_TEXT[code] ?? { title: "Notice", text: code }),
  }));
}
