# Operating the sequence reader

Follow [Fedora runtime](../README.md#fedora-runtime) and [local process
review](../README.md#local-process-review) for the installed jobs and
their existing locks. Run local queries in the active checkout. These
commands read private evidence and produce aggregate output only.

```bash
set -o pipefail
python3 -B -m prompt_history.cli sequences --cases 12 --limit 3 --pm4py |
  python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["status"],r["counts"])'
python3 -B -m prompt_history.cli sequences costly --with-costs --cases 20 |
  python3 -c 'import json,sys; r=json.load(sys.stdin); print(r["status"],r["cost_coverage"])'
```

Check the case count, ambiguous turns and available cost joins before
interpreting the result. If coverage is partial, compare the selected
threads and completed turns with the local source and warehouse checkpoints.
Do not start retired ingestion services to fill a gap. For a suspected
duplicate, inspect the two local locators, the intervening steps and
whether either result was truncated. Retain checks of mutable state.

For regression verification, use the [agent procedure](../README.md#procedura-per-agenti)
with synthetic fixtures. A daily report is consumable only after its
pending count reaches zero. Preserve the last complete report, canonical
sources and existing checkpoints when investigating a failed run. A
projection change requires no warehouse migration.
