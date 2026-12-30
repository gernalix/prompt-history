# Prompt History architecture

[Prompt History](../README.md) derives a private, rebuildable evidence
warehouse from the existing adapters. The [store](../prompt_history/store.py)
owns normalized records and search. Input identity, checkpoint and
transaction boundaries remain with the adapters, incremental reader and
store. The CLI and dashboard read their projections. Canonical capture,
model usage accounting, experiment decisions and service management have
separate owners.

## How a native sequence is evaluated

1. The CLI selects threads from the native index and checks their project,
   task and optional parent filters. The warehouse supplies message rows
   through the existing native projection.
2. [The process reader](../prompt_history/process.py) applies the active
   outcome rules and labels each step. [Sequence matching](../prompt_history/sequences.py)
   groups by turn. It rejects ambiguous keys and checks clocks before
   proposing a repeated observation. A missing interval stays unknown.
3. The optional PM4Py pass counts directly following activities inside the
   selected windows. The cost join checks completed cycles and native
   identifiers. Neither join assigns part of a turn's cost to an arbitrary
   step.
4. [Daily review](../tools/process_review.py) folds only additional evidence
   into existing case counts. The projection digest invalidates an obsolete
   case once. Unchanged cases reuse their previous result. SkillEvaluator
   checks the same read projection before accepting case evidence.

No query re-executes a tool. Command, result and MCP argument fingerprints
are ephemeral. Private locators remain on the host. See the [projection
contract](data-model.md) and [operating checks](operations.md).
