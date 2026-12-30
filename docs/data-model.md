# Process evidence projection

The [warehouse schema](../schema/prompt_evidence.sql) and [identity,
precedence and provenance rules](DATA_MODEL.md) define persistent storage.
Sequence queries add no table. A result refers to existing native thread,
turn and message keys. Local keys can identify private activity and must
stay out of public logs and issue reports.

| Output | Meaning | Interpretation |
| --- | --- | --- |
| `counts` | Threads, ordered turns, matches and missing coverage | Empty coverage cannot establish absence |
| `matches[].steps` | Source ordinal, message locator, activity, outcome, error class and observed clocks | Gaps can contain intervening actions |
| `matches[].order` | Recorded order, overlap or clock uncertainty | Ordinal order alone cannot establish causal order |
| `matches[].evidence` | Strength of the observation | Equal mutable outputs or an MCP hint do not establish safe reuse |
| `recurring` | Counts by activity and outcome sequence | Windows may share steps |
| `matched_path_edges` | PM4Py direct-follow frequencies inside matched windows | An association does not establish a successful repair |
| `cost_coverage` | Availability and validation of optional cost joins | Unmeasured and unverified cycles remain separate |

For repeat reads the matching key incorporates the operating context.
Only an exact Git object specification and matching complete results can
qualify for the pinned-blob class. Other equivalent observations stay
diagnostic. Neither class suppresses a command, authorization step,
freshness check or retry.
