#!/usr/bin/env node
/**
 * Emit normalized Codex sessions as JSONL using Session Bandit's upstream parser.
 *
 * Usage:
 *   node tools/session_bandit_dump.mjs /path/to/session-bandit/packages/core/dist/index.js [codex-root]
 *
 * Upstream is intentionally external/pinned. This repository does not vendor its
 * Codex parser; see docs/UPSTREAM_INTEGRATIONS.md.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";

const [, , coreModule, codexRoot, mode] = process.argv;
if (!coreModule) {
  console.error("usage: session_bandit_dump.mjs <session-bandit-core-dist-index.js> [codex-root]");
  process.exit(2);
}

const core = await import(pathToFileURL(resolve(coreModule)).href);
if (typeof core.indexSessions !== "function" || !core.codexAdapter) {
  throw new Error("Session Bandit core module does not expose indexSessions/codexAdapter");
}

const config = codexRoot
  ? [{ adapter: core.codexAdapter, root: resolve(codexRoot) }]
  : [{ adapter: core.codexAdapter }];

if (mode === "--discover" && codexRoot) {
  process.stdout.write(JSON.stringify(core.codexAdapter.discover(resolve(codexRoot))));
} else if (mode === "--changed" && codexRoot) {
  const {files, removed} = JSON.parse(readFileSync(0, "utf8"));
  const affected = new Set(removed);
  const parsed = new Map();
  const groups = new Map();
  for (const {path, previous, changed} of files) {
    let id = previous;
    if (changed) {
      const session = core.codexAdapter.parse(path);
      id = String(session.sessionId ?? "");
      parsed.set(path, session);
      affected.add(previous);
      affected.add(id);
    }
    if (!groups.has(id)) groups.set(id, []);
    groups.get(id).push(path);
  }
  for (const [id, paths] of groups) {
    if (!affected.has(id)) continue;
    const sessions = paths.map(path => parsed.get(path) ?? core.codexAdapter.parse(path));
    process.stdout.write(JSON.stringify(sessions) + "\n");
  }
} else if (!mode) {
  for (const session of core.indexSessions(config)) {
    process.stdout.write(JSON.stringify(session) + "\n");
  }
} else {
  throw new Error("Unsupported transcript mode");
}
