# Local observation commands

Run these commands from the installed repository with system Python. Use explicit
times with offsets or UTC dates. Intervals include the start and exclude the end.
The commands use no network client. All database inputs are opened in read-only
mode. Keep the output and cursors private.

## Reconcile usage and explain unusual cycles

    python3 -B -m prompt_history.cli usage-delta --check-sources --closed-only --explain-baseline

The active sync unit reads the publisher's private local exports under
~/.local/share/codex-usage/exports. Check all previous index IDs and test the
import on an isolated copy before moving an existing installation. Keep old
snapshots for historical rebuilds. A missing source is not an empty source.

The first live call seeds a private SQLite cursor under the user's XDG state
directory. It does not notify. A normal call returns new and revised counts,
confirmation evidence and a list of candidates. A replay has zero new alerts.
A corrected cycle is marked separately. A newly imported historical ID at
or before the previous latest end time does not trigger an alert. Pending IDs
present during seeding stay silent on confirmation. Later pending IDs can
qualify when confirmed. The command never sends a message.
Use --dry-run to leave the cursor unchanged, --check-sources to compare IDs in
both directions and --explain-cycle ID for a specific historical comparison.
--before and --explain-cycle imply a dry run. The default reporting window is
seven days. --after sets the reporting threshold. Baselines include all earlier
confirmed records in the export, including those before the reporting threshold.

Only confirmed completions are eligible. Unknown results require the same
native session and turn, a terminal completed state with a final reply and a
matching end time within two seconds. An automatic review must also have a
matching parent in its native session metadata. Incomplete evidence is kept
pending. Missing records or a partial snapshot cannot advance the cursor.

Input outside cache equals input minus cached tokens. Cohorts match on model,
effort, tool count (0, 1–5, 6+), output (up to 500 or higher) and duration
(up to 30 s, up to 300 s or longer). The comparable group gates a candidate.
The same-chat subset is independently labelled. Each needs ten prior samples
and a positive median. A candidate reaches three times the median and exceeds
it by at least the larger of 20,000 tokens and six scaled MADs (factor 1.4826).
These initial conservative thresholds flag outliers for review. They do not
establish costs or causes. The caller retains its notification rules.

## Prepare a clarification

    printf '%s\n' '{"component":"Trace viewer","selection":"Sampling","question":"A che serve?"}' |
      python3 -B -m prompt_history.cli chiarimento --stdin --max-chars 1200

Use stdin for private content. Accepted fields are component, selection,
before, after, question and needs_context. Plain questions and a single
Desktop selection block are also supported. Two adjacent sentences at most
are added. A question or selection is never silently cut off. Operations,
context dependencies, common sensitive patterns and over-budget previews
return NEEDS_CONTEXT. These heuristics cannot identify every dependency or
secret. Review the local preview before using it in an independent chat.
Nothing is sent or saved. The client controls the actual model context.

## Check the coverage of a period

    python3 -B -m prompt_history.cli coverage-window --from 2025-01-01 --to 2025-01-08

The Web check compares each workspace inventory, capture names and importer
file stamps. Missing inventory IDs belong to the full inventory unless dated
evidence narrows them. An import timestamp cannot replace a source inventory.
For native sessions the check compares visible message identities in the
selected interval and separates main, attached, technical and remote threads.
CONSISTENT means the known local sources agree. It cannot certify unseen
account history. Empty intervals can be consistent. PARTIAL identifies a gap
or unknown coverage. Timestamps for indexed changes are not service run times.

Exit codes are 0 for a valid observation or preview, 2 for an incomplete
observation or context fallback, and 3 for unavailable or invalid input.
