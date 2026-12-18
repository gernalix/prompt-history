# Prompt History task index

Read [AGENTS.md](../AGENTS.md) in full. This repository owns a private,
rebuildable **derived** warehouse, not capture or original history. Read
only the complete sections that apply, and check one current piece of evidence
before assuming a historical result still holds.

| Question | Read |
| --- | --- |
| A conversation is missing or stale | [Fedora import schedules](../README.md#fedora-runtime), then the relevant [upstream adapter](UPSTREAM_INTEGRATIONS.md). Compare source evidence and importer state; a healthy timer or a recent record is not proof of coverage. |
| Need to find a prior conversation | [Local search and coverage limits](../README.md#local-conversation-search). Keep sensitive queries out of shell history. |
| Need process anomalies or skill review evidence | [Local process review](../README.md#local-process-review). |
| Need counts, comparisons or recommendations | [Analytics](../README.md#analytics) and [analytics policy](DATA_MODEL.md#analytics-policy). Count comparable canonical prompts and report sample size. |
| Same item imported twice, or text was overwritten | [Canonical identity](DATA_MODEL.md#canonical-identity), [precedence](DATA_MODEL.md#text-precedence) and [provenance](DATA_MODEL.md#provenance-and-idempotency). |
| Need a rebuild or FTS maintenance | [Incremental sync and maintenance](../README.md#incremental-sync-and-sqlite-maintenance). Use a separate empty derived destination for a rebuild; preserve the current database and all upstream inputs. |
| Activity dashboard differs from search or exporter counts | [Dashboard scope and filtering](../README.md#private-activity-dashboard). It counts a different, visibility-filtered projection. |
| Verify a modification or hand it off | [Agent procedure](../README.md#procedura-per-agenti). Use synthetic or isolated fixtures; read [historical P251 evidence](P251.md) only to compare that specific benchmark. |

Optional experiments are not default capture procedures. Prefer existing
audited exports; do not activate an extension or read private source data
just to validate documentation or fixtures.
