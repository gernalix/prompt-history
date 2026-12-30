# prompt-history

Derived, rebuildable evidence warehouse for ChatGPT and Codex prompts.

## Purpose

`prompt-history` normalizes prompt history from existing canonical systems without becoming a competing source of truth. It is designed to answer questions such as:

- Which model/reasoning level has worked best for comparable tasks?
- Which prompt patterns correlate with PASS, BLOCKED, FAIL or RETRY?
- Which blockers recur, and which later prompts actually resolved them?
- Which repositories/task types consume the most tokens, tool calls or wall-clock time?
- What prior ChatGPT prompt generated a Codex prompt, and what happened next?

The warehouse is **derived**. Canonical state remains in the systems that own it (for example `codex-roadmap/roadmap.sqlite`). The local `prompt_history.sqlite` can be deleted and rebuilt from source data.

## Design

Inputs are normalized into stable entities:

- `prompts`: one normalized ChatGPT/Codex prompt/message
- `executions`: model, reasoning, token/tool/duration and result data
- `relations`: generated-by, corrective-follow-up, resolves, supersedes and similar relationships
- `artifacts`: commits, PRs, CI runs, files and tests
- `source_records`: immutable provenance/deduplication ledger
- `prompt_fts`: FTS5 lexical search over normalized prompt text

No canonical source is mutated by this project.

## Supported ingestion

The initial implementation supports:

1. `codex-roadmap/roadmap.sqlite` (prompt materializations, relations, executions, analyses and artifacts)
2. `codex-usage/index/prompts.jsonl` plus per-cycle `metrics.json`
3. OpenAI/ChatGPT export `conversations.json`
4. audited `siraht/ChatGPTExporter` archives (`conversations/*/conversation.json`)
5. normalized Codex transcripts produced by `janole/session-bandit`
6. normalized JSONL records for additional adapters/exporters

ChatGPT messages containing literal `PROMPT_ID=<6 digits>` markers are linked deterministically to the corresponding Codex prompt. Assistant messages become `generated` relations, user messages become `references_prompt`, and literal `PARENT_PROMPT_ID` + `PROMPT_ID` pairs become Codex parent relations. No semantic/guess-based linking is performed.

## Quick start

```bash
python3 -m prompt_history.cli init --db ./prompt_history.sqlite

python3 -m prompt_history.cli ingest-roadmap \
  --db ./prompt_history.sqlite \
  --roadmap ~/projects/codex-roadmap/roadmap.sqlite

python3 -m prompt_history.cli ingest-codex-usage \
  --db ./prompt_history.sqlite \
  --repo ~/projects/codex-usage

python3 -m prompt_history.cli ingest-chatgpt \
  --db ./prompt_history.sqlite \
  --conversations ~/Downloads/chatgpt-export/conversations.json

python3 -m prompt_history.cli ingest-chatgpt-exporter \
  --db ./prompt_history.sqlite \
  --archive ~/Documents/ChatGPT/ChatGPTExport-workspace

python3 -m tools.publish_transcripts \
  ~/.local/share/prompt-history/session-bandit-codex.jsonl \
  node tools/session_bandit_dump.mjs \
  ~/.local/share/prompt-history/upstream/session-bandit/packages/core/dist/index.js \
  ~/.codex/sessions
python3 -m prompt_history.cli ingest-session-bandit \
  --db ./prompt_history.sqlite \
  --input ~/.local/share/prompt-history/session-bandit-codex.jsonl

python3 -m prompt_history.cli link --db ./prompt_history.sqlite

python3 -m prompt_history.cli ingest-jsonl \
  --db ./prompt_history.sqlite \
  --input /path/to/normalized.jsonl

python3 -m prompt_history.cli similar \
  --db ./prompt_history.sqlite \
  --text "fix Android navigation bug" \
  --limit 10

python3 -m prompt_history.cli model-stats \
  --db ./prompt_history.sqlite \
  --repo PersonalHub

python3 -m prompt_history.cli recommend \
  --db ./prompt_history.sqlite \
  --repo PersonalHub \
  --task-type Prompt \
  --min-samples 3
```

## Upstream-first extraction

`prompt-history` does not reimplement provider scraping/parsing when a suitable
audited open-source implementation exists. The supported upstream path is:

- ChatGPT Web capture: `siraht/ChatGPTExporter`, pinned and validated separately;
  this project reads its normalized `conversation.json` artifacts. The official
  OpenAI `conversations.json` export remains a fallback.
- Codex session parsing: `janole/session-bandit`; the small bridge under
  `tools/session_bandit_dump.mjs` delegates the three historical Codex rollout
  formats to Session Bandit's adapter. `codex-usage` remains authoritative for
  execution/token/tool-call metrics, so transcript ingestion does not create
  duplicate execution rows.

Exact revisions, licenses, trust boundaries and runtime setup are documented in
`docs/UPSTREAM_INTEGRATIONS.md`.

## Normalized JSONL contract

Each line is one object with `kind` equal to `prompt`, `execution`, `relation` or `artifact`. Example:

```json
{"kind":"prompt","source":"codex","source_key":"593872","prompt_id":"593872","prompt_text":"...","project_id":"49","repo":"PersonalHub","task_type":"android_localized_fix","created_at":"2026-09-21T20:00:00+02:00"}
{"kind":"execution","source":"codex-usage","source_key":"session-abc","prompt_id":"593872","model":"GPT-5.6","variant":"Terra","reasoning":"medium","input_tokens":12000,"output_tokens":2400,"tool_calls":19,"duration_seconds":820,"result":"BLOCKED","blocker_class":"claim_rejected"}
{"kind":"relation","source":"linker","source_key":"rel-1","from_prompt_id":"593872","to_prompt_id":"712491","relation_type":"resolved_by"}
{"kind":"artifact","source":"github","source_key":"pr-15","prompt_id":"712491","artifact_type":"pull_request","artifact_key":"gernalix/repo#15","status":"merged"}
```

## Rebuild policy

The database is not committed. To rebuild it:

```bash
rm -f prompt_history.sqlite
python3 -m prompt_history.cli init --db prompt_history.sqlite
# rerun the configured ingesters
```

Every ingested source row is deduplicated through `(source, source_key, payload_hash)`, so rerunning an ingester is safe.

## Fedora runtime

[Local cycle reconciliation, coverage by date and clarification previews](docs/LOCAL_OBSERVATIONS.md) use the local exports and private read-only inputs.

The derived database is installed at `~/.local/share/prompt-history/prompt_history.sqlite`.
Versioned units live under `systemd/` and split cheap/frequent work from expensive
transcript normalization:

- `prompt-history-sync.timer` runs about every 15 minutes and reads roadmap,
  codex-usage, all `ChatGPTExport-*` archives below `~/Documents/ChatGPT`, and
  the read-only switcher database. Importer checkpoints live in the derived DB.
  The exporter importer reads normalized JSON or Markdown-only archives.
  Markdown supplies message text and identity without inventing timestamps or
  graph edges. Previously imported JSON evidence retains priority.
  Unchanged files are skipped before parsing; file identity, size, nanosecond mtime
  and ctime are checked (SQLite inputs include their WAL). Changes invalidate the
  checkpoint, including replacements, schema changes and retroactive corrections.
  Exporter manifests alone cannot suppress conversation checks.
- `prompt-history-transcripts.timer` runs about hourly and refreshes the much
  heavier Session Bandit Codex transcript bridge and the native Codex item history.
  Native history checkpoints each conversation after its first import. Later runs
  read item updates from Codex's committed rollout position. A database replacement
  or schema change resets the checkpoints. Conversations without usable position
  metadata are read in full. Checkpoints and imported records commit together.
- The two import services share one local `flock` so they cannot write the derived SQLite
  database concurrently. An initialized warehouse checks queue and FTS trigger
  readiness without starting a write transaction. Missing setup still runs under
  the writer transaction. The derived writer waits up to 60 seconds per SQLite
  lock conflict with readers. A failed commit rolls back the owned transaction,
  including checkpoints, and reports failure to the service. The next scheduled
  run can safely reprocess the same inputs.
- `prompt-history-review.timer` runs the two optional analyses at 04:35 local time
  each day. A missed run catches up once when the user manager starts.

Passing the parent ChatGPT directory is intentional: the adapter discovers one or more
normalized exporter archives and deduplicates them by canonical source keys. A rebuild
removes only the derived database and reruns the configured ingesters; no upstream source
is changed.

## Analytics

Reusable SQL lives under `queries/`:

- `similar_prompts.sql`
- `model_performance.sql`
- `blocker_analysis.sql`
- `token_efficiency.sql`

The CLI exposes similarity search, model statistics, blocker summaries and a bounded model/reasoning recommender. Cost/model analytics use **one sample per canonical PROMPT_ID**, not one sample per Codex turn: raw cycle executions remain available for audit, but ranking uses only the authoritative `codex-usage` execution metrics, aggregates per-cycle token/tool/duration cost per prompt, ignores mirrored roadmap execution rows, and excludes prompts that changed model/reasoning mid-task. This prevents long `/goal` continuations and cumulative goal totals from being counted multiple times. The recommender returns no selection when the configured minimum sample count is not met. It ranks only observed combinations and always returns the evidence row used for the recommendation.

When a roadmap analysis names a fix prompt and that fix prompt has a recorded PASS execution, ingestion also materializes a `resolved_by` relation. A mere fix relation without PASS remains only `fix_prompt`.

## Repository boundaries

`prompt-history` owns normalization, provenance, linking and analytics. It does **not** own:

- Codex roadmap lifecycle
- Workflowy operational state
- browser tab state
- Codex raw session capture
- GitHub CI/PR state

Those remain in their existing repositories and are ingested read-only.

## Project release number

Root `NV.txt` owns the source/runtime release number. Interactive CLI invocations
show its derived value on stderr, keeping JSON/JSONL stdout unchanged. Services
and redirected commands emit no banner. Missing or invalid source shows
`NV unavailable` only interactively. Ordinary commits retain NV; explicit releases
increment once and reconcile their integrated SHA with MegaVault. Initial adoption
preserves version 1. The derived evidence database remains independently rebuildable
and is never an NV source.

## Incremental sync and SQLite maintenance

Schema 2 retains every provenance hash and tracks the current source payload,
so returning to an earlier payload reapplies that version. Importer records and
checkpoints share a `BEGIN IMMEDIATE` transaction; a changing input or incomplete
JSONL append rolls that importer back. Codex index appends verify the old prefix
before seeking from its previous byte offset. A rewrite/truncation/replacement
rescans the index; every metrics path is stat-checked independently to catch late
updates. Roadmap materializations stream through a join. ChatGPT linking consumes
a trigger-backed queue instead of searching all old message bodies on every run.
A changed SQLite source is still scanned in full: without an upstream change log,
a timestamp-only row watermark would miss retroactive corrections.

Existing per-conversation content hashes bootstrap the new file checkpoints after
one verification pass. Subsequent runs stat each conversation/metrics file; they
do not parse unchanged payloads. These local filesystem checkpoints assume normal
filesystem ctime/inode semantics; copies/restores and replacements invalidate them.
Full reconstruction remains explicit: create a separate empty derived DB and rerun
the same importers. Source deletion/truncation retains prior provenance and evidence;
it does not authorize erasing historical records. A fresh rebuild reflects only the
inputs still available, so reproducing historical versions requires those archives.

New databases use external-content FTS5 over `prompts`, with transactional triggers.
Existing databases keep their legacy FTS until this explicit maintenance command:

```bash
flock -w 120 ~/.local/state/prompt-history/sync.lock \
  python3 -m prompt_history.cli optimize-db \
    --db ~/.local/share/prompt-history/prompt_history.sqlite \
    --backup /absolute/private/existing-directory/pre-optimization.sqlite
```

The backup path must not exist. Maintenance checks free space, SQLite integrity
and foreign keys, makes a coherent mode-0600 SQLite backup and verifies it before
migration. It removes only the duplicate FTS content store, compacts the DB and
rebuilds/validates the external index (VACUUM can change rowids). An exclusive
SQLite lock covers the migration/compaction/readback; readers can wait during this
maintenance window. A durable pending marker blocks normal DB access after an
interrupted maintenance window; rerun `optimize-db` with a new backup path to
rebuild/check the index and clear that marker. No timer is enabled, disabled or restarted. Code rollback must retain support for schema 2 and external FTS; restoring a backup must be done offline under the same runtime lock,
after preserving any derived records ingested since that backup. Never restore any
upstream database. Inspect allocation with `db-stats --db PATH`; an empty freelist
alone is not evidence that message text or provenance may be deleted.

### SQLite test fixtures: connection lifetime

**Status:** verified locally on 2026-12-03. **Scope:** activity tests only.

A `sqlite3.Connection` context manager commits or rolls back; it does not
close the connection. For temporary fixture databases, put
`closing(sqlite3.connect(path))` outside the transaction context so the
transaction exits before the handle is closed. The reference is
[`tests/test_activity.py`](tests/test_activity.py).

Recheck with:
```bash
PYTHONDONTWRITEBYTECODE=1 python3 -W always::ResourceWarning -m unittest discover -s tests -p test_activity.py -v
```

Expected: six tests pass and standard error contains no `ResourceWarning`.
This check uses temporary fixtures, not the live derived database.

## Local conversation search

`search` finds original conversations using messages already in the warehouse.
It returns one best matching message per conversation, with a snippet, source,
conversation and message IDs, and a ChatGPT or Codex Desktop link when the ID
has the native UUID format. Included sources are ChatGPT exports, native Codex
history and Codex session transcripts. ChatGPT assistant rows require visibility
metadata or a selected-branch Markdown import. System messages, tool payloads
and hidden reasoning are outside the search. Coverage depends on the imports.

```bash
python3 -m prompt_history.cli search --mode lexical --text 'SQLITE_BUSY'
python3 -m prompt_history.cli semantic-index --per-source 8
python3 -m prompt_history.cli search --mode hybrid --text 'Come recuperare una copia precedente?' \
  --after 2026-11-01 --before 2026-12-03 --project example-repo
```

Use `--stdin` in place of `--text` for queries that should stay out of process
arguments and shell history. Dates are UTC, with an inclusive start and an
exclusive end. Undated rows are included when neither date is set. Project
matching uses recorded project IDs, repo and Codex project labels, or the local
read-only Codex thread index. ChatGPT rows lacking a recorded project are
searchable without the project filter. `--mode semantic` and `--mode lexical`
run each ranking independently. The hybrid result reports the count of indexed
messages available after filters, and uses FTS5 when that count is zero.

`semantic-index` maintains a bounded pilot sample in the same SQLite database.
It takes at most 512 candidates per source in descending source-key order,
limits each conversation to two messages per source and defaults to 16 messages
per source (maximum 128). It encodes up to three passages per message. The
optional date and project arguments restrict this candidate sample. Repeating
the command with the same arguments reuses valid vectors. Changed text or
visibility invalidates the vector during the warehouse write. A message deleted
from the warehouse loses its vector in the same transaction. The index respects
the archive retention policy described above. Re-run `semantic-index` after an
import to fill gaps or change the pilot sample. No new writer or timer is needed.

The optional Fedora runtime uses the CPU build of CrispEmbed v0.17.21 and
`multilingual-e5-small-q8_0.gguf` from the revision below (approximately 126 MiB on disk). Extract the release into a private directory,
keep `crispembed` next to its shared libraries, and use `--embedder` and `--model`
to select verified paths. The defaults are `embeddings/runtime/crispembed` and
`embeddings/e5-small-q8.gguf` under `~/.local/share/prompt-history/`. Verify these
SHA-256 hashes before using either asset.

| Asset | SHA-256 |
| --- | --- |
| [CrispEmbed CPU release](https://github.com/CrispStrobe/CrispEmbed/releases/tag/v0.17.21), `crispembed-linux-x86_64.tar.gz` | `23be24dc94ab00f34ca2e1f406c54ea477de4aeedf138a6c63460c609a92d09e` |
| [E5-small Q8 model revision](https://huggingface.co/cstr/multilingual-e5-small-GGUF/tree/178420da727e544c2689e89b6648b205ad176eda) | `0a34067a40f25d3149b36885faa62bee0e5284d0f9edc102acfc00e115d953e8` |

Inference uses the existing Bubblewrap isolation, with networking disabled and
only the runtime, model and system libraries mounted. Text goes through stdin.
The worker uses low CPU and I/O priority, up to two CPU threads and batches of
at most eight passages. It checks memory availability and pressure before each
batch. Search output contains private evidence, so it is available via the CLI.
The existing activity dashboard serves aggregate metrics over its Tailscale route.

Run the reproducible benchmark with the same verified model and runtime. It
compares expected-source recall and reciprocal rank at five, latency over three
passes, and peak RSS inside the inference sandbox. The fixture has 30 synthetic
messages and 12 labeled queries, including literal terms, cross-language and
paraphrase cases, and date/project filters. Metrics describe this fixture.

```bash
benchdir=$(mktemp -d)
for mode in prepare lexical semantic hybrid; do
  nice -n 10 ionice -c 3 python3 -m tools.benchmark_search "$mode" \
    --db "$benchdir/fixture.sqlite" --embedder /path/to/crispembed --model /path/to/model.gguf
done
```

## Private activity dashboard

Run `python3 -m prompt_history.activity_server` and open
`http://127.0.0.1:47831/`. Install `systemd/prompt-history-dashboard.service`
as a user service for automatic startup. It binds only to loopback. An existing
Tailscale Serve configuration can add a private route without replacing `/`:

```bash
tailscale serve --bg --set-path /activity http://127.0.0.1:47831
```

Open `https://HOST.TAILNET.ts.net/activity/` on a device in the same tailnet.
The trailing slash is required for relative assets. No Funnel/public exposure or
new database is needed. The host must be awake and online.

The dashboard reads the existing warehouse and the read-only Codex thread index;
it refreshes in memory every 15 minutes under the ingestion lock. Schema version 3
indexes the visible character counts and fields used for aggregation, alongside
the last ingestion timestamp. The existing timers own source refresh. The UI polls once per minute and reports refresh failures without
hiding cached data. It exposes aggregates only, never conversation bodies,
titles, private paths, or original thread IDs. No external scripts/fonts/CDNs.

Filters: 7/30/90 days or all history, user/AI/both, Unicode code-point characters,
nonempty visible messages, or distinct active conversations. Days use Copenhagen
civil time, including DST. Zero days are filled; the seven-day trailing mean
includes the six days before the selected range. Conversation totals are unique
across the period; daily bars count distinct active conversations that day.

ChatGPT IDs deduplicate shared Web/Desktop exports. Their actual interface cannot
be inferred from capture via a Web exporter: they share an explicitly unknown
origin series. Codex Desktop requires the `Codex Desktop` originator; CLI requires
`source=cli` or `codex-tui`. Other origins are unknown; recognized workers and
unattended automation are excluded. Desktop includes the visible activity of root
tasks only, not hidden worker conversations. Native public items are preferred
over Session Bandit mirrors using per-session/role/text-hash multiset matching,
so repeated identical messages remain repeated rather than being collapsed.

ChatGPT ingestion v3 records visible text/code lengths independently of full
archival evidence. Analysis channels, hidden messages, tool-directed messages,
reasoning summaries and tool output do not count. Existing normalized files are
revisited once through versioned checkpoints; until then, unverified messages
are excluded and shown as pending, rather than treating all assistant text as
visible. Missing dates are excluded and counted explicitly. Archive gaps remain
gaps; this dashboard does not establish archive completeness.

## Procedura per agenti

1. **Prepara.** Apri `AGENTS.md` e `project-capsule.yaml` nella radice; verifica con `git status --short --branch` e `git rev-parse HEAD` quale sorgente stai leggendo.
2. **Esegui.** Per un risultato mancante, verifica sorgente, chiave di provenienza, checkpoint d'importazione e riga della proiezione. Riproduci gli aggiornamenti incrementali con un corpus sintetico e controlla il secondo passaggio. Per indici semantici conferma versione e copertura del modello offline. Un rebuild è ammesso nella destinazione derivata prevista e va verificato con i conteggi della proiezione.
3. **Valida.** Per una modifica esegui `mv-workflow plan --base origin/<ramo-canonico>` e `mv-workflow check --mapped --base origin/<ramo-canonico>` da quel worktree. Sostituisci `<ramo-canonico>` con il ramo indicato dal progetto. Se il piano segnala un percorso senza verifica, esegui il controllo pertinente definito nella capsula e registra il motivo della scelta. Per una regressione generale usa `mv-workflow check --select test_full`.
4. **Registra.** Registra SHA, comando, exit code e prova osservata. Usa `PASS_LOCAL` per i controlli riusciti su Fedora. Riporta a parte il riscontro operativo eventualmente richiesto e il punto esatto da cui riprendere in caso di blocco.

## Local process review

Use the installed Fedora checkout. The daily review service runs the two
analyses in order, independently of the hourly transcript import. A failed
first step stops the review before it can compare stale observations. The miner is local. The downstream MegaVault review
can use isolated Codex for synthetic challenges under its own quota limits.
The first command takes the same writer lock as sync, even though its connection
is read-only. The second runs outside that lock.

```bash
export OPENBLAS_NUM_THREADS=1
flock -w 120 ~/.local/state/prompt-history/sync.lock python3 -B -m tools.process_review --limit 512
python3 -B ~/MegaVault/tools/skill_evaluation/conversation_review.py
```

The miner needs PM4Py outside the standard-library ingesters. The Fedora
3.15 x86-64 additions are pinned in `tools/process-requirements.txt`.
With the existing system dependencies present, use
`python3 -m pip install --user --only-binary=:all: --require-hashes -r tools/process-requirements.txt`.
The downstream [review procedure](https://github.com/gernalix/MegaVault/blob/master/tools/skill_evaluation/README.md#analisi-delle-conversazioni)
owns comparison with existing instructions and the experimental warning policy.
Install the updated transcript service and both review units under
`~/.config/systemd/user/`. Check that the transcript service is idle and preserve
the previous unit. Run `systemctl --user daemon-reload` and
`systemctl --user enable --now prompt-history-review.timer`. Check the next run
with `systemctl --user list-timers prompt-history-review.timer`.
For rollback disable the review timer with `--now`, wait for any active review
to finish, restore the previous transcript service and reload the user manager.
Keep historical evidence.

The private 0600 file `~/.local/state/prompt-history/process.json` contains
per-conversation statistics, current digests and evidence locators. A native
conversation wins over its entire Session Bandit mirror. This conservative
choice can omit legacy-only fragments. Visible Web messages use only explicit
parent relations. No paths cross branches or native turns. Unclassified clients
and automated threads are excluded. The process graph counts PM4Py directly
following activities in recorded order. It does not imply causality or serial
execution. Explicit turn interruptions come separately from read-only
`thread_turns`. A terminal state is not a judgment of task success.

Only adjacent command attempts with verified non-overlapping bounds contribute
to follow-up outcomes. Identity includes the complete command and working
directory in memory. An identical failure followed by another failure is a
review lead. Two such transitions extend a loop. A successful different
command can be unrelated. Status codes can also mean an expected negative
search. Slow calls use durationMs or the item's own start and end, with measured
counts and a 30-second threshold. Sums can overlap. Sleep is separate. Test
visibility before publication is a heuristic within one turn. Compound shell
commands, indirect scripts and checks elsewhere can be missed. The existing
model view is a separate warehouse-wide projection with its original denominators.

Native command analysis recognizes the exact Codex execution archive adapter
in the recorded Bash invocation. It reads the single original argument in memory.
Compound commands retain their full text for classification and their single
overall exit status. The projection neither runs shell text nor changes the archive,
warehouse, hook or its settings. Changes to the native projection invalidate only
native digests. The process-v2 interchange format remains stable.

Source heads invalidate the affected conversation, including corrections and
reversions. The scan also checks pre-checkpoint Bandit identities. Bump RECIPE
when classification changes. Atomic batches checkpoint progress. If pending is
positive, repeat the same command or let the next daily invocation continue.
The evaluator defers until complete. A rebuild requires only a fresh private
output directory. No source modification is needed. Verify JSON counters,
freshness of the source and journal results separately. An unchanged run leaves
the report untouched. Use `python3 -B -m tools.benchmark_process` under the same
lock for a deterministic sample of up to 48 per client. Baseline reads visible
rows and decodes native metadata. Both analysis passes include revision checks
over the index. RSS is the running process high-water mark. No chat identifiers
or contents are printed.

### Continuous improvement policy

MegaVault's existing evaluation registry owns the reviewed opportunity and the
activation decision. The daily reader consults it read-only. For the
`empty-search-v1` recipe an accepted, standalone rg/grep exit 1 with empty or absent output becomes `search.no_match`, rather than a failure. Compound
shell commands, contradictory diagnostics, real error codes and ambiguous flags retain
the original classification. This affects derived analytics only. The recipe
identity invalidates old analysis checkpoints on activation or rollback.
If the registry is missing or unreadable the baseline remains available.
The daily step also publishes its resource receipt for the next evaluation
step to ingest into the existing registry.

The autonomous evaluator may publish an additional outcome contract in
`prompt_history/outcome_rules.json` through the existing Git writer. The
manifest identifies eligible classifier versions. The existing evaluation
registry remains authoritative for activation. Both the exact code digest
and registered decision must match. Inactive service status is retained as a
distinct observed state. A failed service or mutating service command is never
reclassified by this contract. Negative process and executable discovery
queries are also distinct observations. Only native checkpoints are revisited
when the active set changes.

### Independent evidence for Codex improvements

The local reader records categorical command and terminal diagnostics, temporal
overlap of adjacent failures and successes, and changes in output between
identical successful commands. The private report never stores command
arguments, output bodies or output digests. Procedures and verification
signals remain observations. A successful test summary can support a visible
check only between the end of the last recorded edit and the start of
publication in that turn. It does not certify the particular commit.

The downstream evaluator can deliver finite-state analysis programs through
the existing writer in `prompt_history/review_programs.json`. Their alphabets
and decisions are closed. The reader executes only bounded table lookups.
Activation requires an exact program digest and matching engine source in
the evaluation registry. Missing data, deactivation or a version mismatch
uses the original behavior. A changed program or engine refreshes native
checkpoints. The original prediction pairs used for the prospective study
remain independent of refined diagnostics. The integrated evaluator owns
cost accounting, validation on independent examples and withdrawal.

### Verification of follow-ups and publication warnings

The daily review can consume the categorical projection in
`prompt_history/followup.py` from the downstream evaluator. It does not change
the frozen process graph, turn outcomes or prediction examples. A successful
operation from a different family alone is insufficient. Individual trials
compare the first identical retry, including the original working directory
for commands, in the same turn before another user request. Unknown times,
overlap and conflicting known repositories cannot support a claim of recovery.
The primary window includes eight subsequent operations. A separate longer
observation can explain missing matches without changing that cutoff.

The reviewed program in the existing manifest can only transition between
numbered states on eight public symbols. Its only possible positive results
distinguish an immediate or later retry and its first recorded outcome.
The downstream evaluator verifies the engine, the program, the independent
tests and the current support before using these distinctions to rank
investigations. No state authorizes a command or certifies causation.
A publication warning after new user input, an unsuccessful attempt, or
an unconfirmed time order remains visible separately from a completed,
ordered publication. A visible check still cannot certify a commit.

### Query recorded operation sequences (2026-12-30)

Use the same local derived warehouse, classifications and native thread index
as process review. Only bounded private locators, recorded timing, closed labels
and optional numeric evidence are returned. Do not publish the resulting JSON.

```bash
python3 -B -m prompt_history.cli sequences --path 'search.error,inspect.ok,test.*'
python3 -B -m prompt_history.cli sequences --path '*.ok,mcpToolCall.*' --mcp SERVER TOOL
python3 -B -m prompt_history.cli sequences retry-failed --repo PROJECT --cases 32
python3 -B -m prompt_history.cli sequences strategy-ok --tool search --failure missing
python3 -B -m prompt_history.cli sequences repeat-read --tool mcpToolCall --pm4py
python3 -B -m prompt_history.cli sequences change-test-publish --thread THREAD
python3 -B -m prompt_history.cli sequences costly --with-costs --parent PARENT
```

Use two to eight adjacent operations with `--path`. Wildcards match one
activity or outcome. Assistant comments remain in the mined path. The MCP
filter matches the recorded server and tool within the selected operations.

By default sample recent native threads, up to 512 per request. Use repeated
`--thread` arguments for an exact set. `--task` selects threads associated
with a recorded task type. Project and task filters describe thread scope,
not a causal link to a particular edit. Parent links come from native spawn
edges. No results cross a user boundary or turn. Overlap and unknown clocks
remain visible. An ordered change of strategy followed by a successful
operation does not prove a fix. A test requires a passing runner footer.
PM4Py counts the directly following activities of each matched window,
including intervening steps. Windows may overlap. Frequencies are observations,
not independent trials. No new history, model calls, index or background job.

The optional cost join reads at most 4,096 recent local cycle summaries through
the usage adapter. Require one confirmed closed cycle with exact thread and
turn, then compare uncached input with earlier members of the same model,
effort, tools, output and duration cohort. A flag concerns the whole turn.
For a pending cycle the existing native completion check requires a final
item and a matching clock. Unmeasured pending cycles, unconfirmed turns
and guardian calls are not assigned to a parent operation. See cost_coverage
for missing counters, confirmation sources and exclusions. A partial response
exits 2.

Compare read identity, context and recorded output within eight operations
and 30 seconds. Writes, failures, unclear ordering, unknown operations and
truncation invalidate reuse. Read-only MCP hints, mutable files and repeated
successful output alone do not prove safety. Even matched immutable Git
objects are evidence for review only. Never skip a retry, safety check,
verification or refresh based on a recorded sequence.

The scheduled process review also contributes additional matching reads
to its existing automation signals. Only actions missing from its adjacent
command counts are added. This projection runs on the same row stream.
Signals keep a closed quality label and the existing message locator. The
first review refreshes native cases once, then reuses unchanged digests.
It never dispatches, skips or authorizes a tool call.
