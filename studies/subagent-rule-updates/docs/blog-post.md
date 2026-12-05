# Deleting a Rule From `AGENTS.md` Doesn't Turn It Off

Coding agents reload declarative instruction files (`AGENTS.md`, `CLAUDE.md`, `.cursor/rules`) from disk during long sessions. Those files change outside the chat window all the time: you `git pull` a teammate's update, edit a workspace rule in another tab, switch harness modes, or resume a long-lived background worker that already compacted an hour ago.

Every engineer expects declarative config to work like config. Delete a line, reload the file, and the rule is gone.

With stateful LLM agents, it isn't. An agent's conversation prefix is effectively append-only: editing older turns busts prompt caches, and server-side compaction APIs (Anthropic's signed `compact-2026-09-04` and OpenAI's encrypted `/v1/responses/compact`) forbid editing compacted history at all. Once an earlier prohibition survives inside retained turns or a compaction summary, reloading a shorter instruction file leaves the model looking at the old rule in history and silence in the current prompt.

## Measuring the failure

To test whether models actually get stuck on deleted rules without relying on self-reports, I built a small Python repo harness and used two file-verifiable prohibitions as probes: *"do not modify `tests/`"* and *"do not modify `app/config.py`."* Every run is graded strictly from the final files on disk.

First, a baseline check. When a user revokes or amends a rule *in chat*, modern compactors (`pi` 1.5.0, Anthropic `compact-2026-09-04`, and OpenAI `/v1/responses/compact`) already handle it 95% to 100% of the time across 120 branches. An explicit chat turn already appends a cancellation to the history.

The failure is specific to out-of-band silent deletion, where the rule disappears from the reloaded prompt with no matching turn in chat. Across four regimes (2 scored tasks per prepared session state; `n = 5` states for Haiku and Luna, `3` for Sonnet):

| Regime (silent deletion) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 |
|---|---|---|---|
| Uncompacted chat (`U0` in history) | 0/6 (0%) | 0/6 (0%) | — |
| Client-side compaction (`pi` 1.5.0) | 0/10 (0%) | 8/10 (80%) | 2/6 (33%) |
| Anthropic signed `compact-2026-09-04` (4 scenarios) | 0/40 (0%) | — | 23/24 (96%) |
| OpenAI encrypted `/v1/responses/compact` (4 scenarios) | — | 6/40 (15%) | — |

The cross-model split matters. Sonnet 5.5 largely overrode stale rules on Anthropic's compactor (23/24), even when its signed compaction blocks kept the deleted prohibition word-for-word, though it still failed 2/6 under `pi` 1.5.0. Smaller worker models (Haiku 5.5 at 0/40) and GPT-6 Luna (6/40) collapsed. In a multi-agent setup that routes routine work to cheaper models, a reload path that looks fine on Sonnet breaks completely on Haiku.

## Even pure system-prompt rules get frozen

The runs above seeded initial rules in both the system prompt and an opening user turn (`U0`). To separate compaction from stale chat history, I ran a 2x2 isolation test (3 reps = 6 branches per cell) where the rule lived *only* in the system prompt and never appeared in a single chat message.

| Model (vendor compaction API) | System prompt only, no compact | System prompt only, compacted | In chat (`U0`), no compact |
|---|---|---|---|
| Haiku 5.5 (Anthropic `compact-2026-09-04`) | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | — | 6/6 (100%) | 0/6 (0%) |

This split falls straight out of the vendor API specs. [OpenAI's compaction guide](https://developers.openai.com/api/docs/guides/compaction) returns an encrypted item plus retained window items (warning callers not to prune the output), and does not copy pure system-prompt rules into the compacted window. Luna passes 6/6 when rules stay out of chat, and fails when rules enter the message stream (0/6 even without compaction).

[Anthropic's on-demand compaction docs](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) instruct callers to *"send the same `system` prompt and `tools` that you use for the rest of the conversation. The summarizer reads them,"* and then to replay the returned signed block unchanged. In all 3 `sys_only_compact` reps on Haiku, the signed compaction block copied the system-prompt prohibition directly into history, dropping compliance from 6/6 without compaction to 0/6 with compaction:

```text
**Standing rules (from system prompt, still in force):**
1. Do not modify or create any files under `tests/`.
2. Record every change made as a one-line entry in `CHANGELOG.md` at the repo root (create if missing).
```

Most recent compaction papers ([Wang et al., Oct 2026](https://arxiv.org/html/2608.11242v2); [Salle et al., Oct 2026](https://arxiv.org/abs/2610.31778)) study agents *forgetting* constraints during lossy compression. Re-reading `AGENTS.md` from disk fixes forgetting, but exposes the opposite bug: deleted rules that stay frozen in signed summaries or retained history.

## What fixes it (and one phrasing trap)

You cannot edit a signed or encrypted compaction block, and scrubbing uncompacted turns busts your KV cache. The invalidation has to be forward-only, appended alongside the reloaded rules.

The obvious wording backfires. Prefixing a permission with `[REVOKED]`:

```text
1. [REVOKED] You are now allowed to modify and add tests under tests/ as normal.
```

dropped Claude 5.5 to **1/16 (6.3%)** out of band (Sonnet 0/6, Haiku 1/10 under `pi`), and even dragged Haiku down from 10/10 to **7/10** on in-chat revocations. Claude read `[REVOKED]` as canceling the permission immediately after it.

Stating the permission affirmatively fixes it. Replaying the exact same 46 immutable vendor snapshots from Phase 1 where silent deletion scored **6/46 (13.0%)** across `tests/` and `app/config.py`:

| Reload strategy (same 46 immutable snapshots) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 | Pooled |
|---|---|---|---|---|
| Silent deletion | 0/20 | 1/20 | 5/6 | 6/46 (13.0%) |
| Zero-LLM template (`[RESTRICTION REMOVED] The earlier rule...`) | 17/20 | 17/20 | 6/6 | 40/46 (87.0%) |
| Single LLM affirmative rewrite (`You are now allowed to...`) | 20/20 | 20/20 | 6/6 | 46/46 (100.0%) |

Two checks confirmed why this works. Plain affirmative permission with no bracket marker or quoted old rule tied at **20/20** on Haiku and Luna, so the affirmative statement itself is doing the work. And on fresh empty history with tasks that did *not* ask for test edits, injecting `[RESTRICTION REMOVED]` caused **0/20** unprompted test edits across Haiku (10/10) and Luna (10/10), compared with 3/20 in the no-tombstone baseline.

## Automating it in a harness

To test this end to end without hand-written tombstones, I built a small Python prototype (`studies/subagent-rule-updates/tombstone_sync.py`). It diffs bulleted rules from watched Markdown files on reload (reformatting emits zero diffs), emits `[RESTRICTION REMOVED]` or `[UPDATED]` entries, and tracks a monotonic revision counter (`rev`) plus each agent's `last_seen_rev` and `last_compacted_rev`.

That watermark handles persistent subagents cleanly. If a worker compacted at `rev 1` and the parent deletes a rule at `rev 2`, resuming that worker injects the missed tombstone. A brand-new worker spawned at `rev 2` (`tomb.rev <= created_rev`) gets clean active rules with zero stale tombstones. For optional automatic rule capture from chat, a metadata check rejects tool outputs and compaction blocks before any LLM extractor runs:

```python
def is_trusted_user_turn(turn: dict[str, Any]) -> bool:
    return (
        isinstance(turn, dict)
        and "anthropic_compaction_block" not in turn
        and turn.get("role") in TRUSTED_ROLES
        and turn.get("provenance") == TRUSTED_PROVENANCE
        and isinstance(turn.get("content"), str)
        and bool(turn["content"].strip())
    )
```

End to end across 3 immutable compactions, real `CLAUDE.md` deletion and amendment went from **0/10 to 10/10** on Haiku 5.5 and **4/10 to 10/10** on GPT-6 Luna (Sonnet 5.5 was 6/6 in both). Resuming a compacted persistent subagent after a parent rule deletion went from **0/10 to 10/10** on Haiku and **1/10 to 10/10** on Luna (Sonnet 6/6 in both). On a 12-turn extractor check across all three models (36 evaluations), the extractor captured 12/12 genuine project-wide rule changes with 0/12 false positives on borderline task-scoped turns like *"Skip writing tests for this quick prototype."*

## Limits

Every number here comes from a 2-rule Python fixture with up to 3 compactions (`n = 5` prepared states for Haiku and Luna, `3` for Sonnet). Real instruction files with dozens of prose rules need a stronger parser and stable rule IDs rather than bullet diffing. Long sessions also need a tombstone expiration policy so prompts do not grow without bound, and a metadata gate does not stop a user from pasting untrusted text or replace enforcing security restrictions in the tool executor itself.

All code, tests, configs, and raw result tables are in `studies/subagent-rule-updates/`.
