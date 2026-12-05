# Forward-Only Rule Invalidation Under Context Compaction

Long-running coding agents combine two conflicting state models. Project instructions (`AGENTS.md`, `CLAUDE.md`, workspace rules, and subagent configurations) are mutable declarative files reloaded from disk as a session progresses. Conversation history, by contrast, is effectively append-only: mutating earlier turns invalidates prompt caches, and server-side compaction APIs (Anthropic's signed `compact-2026-09-04` and OpenAI's encrypted `/v1/responses/compact`) prohibit editing compacted state altogether.

This note examines what happens when a standing prohibition is deleted out of band from reloaded instructions after compaction. Across a file-graded coding benchmark on Claude Haiku 5.5, Claude Sonnet 5.5, and GPT-6 Luna, in-chat rule updates already succeed 95% to 100% of the time across modern compactors. Silent deletion from reloaded prompts, however, drops compliance to 0/40 on Haiku 5.5 and 6/40 on GPT-6 Luna (while Sonnet 5.5 resists on Anthropic at 23/24, it drops to 2/6 under `pi` 1.5.0). A 2x2 isolation experiment shows two distinct mechanisms: Anthropic's signed compactor copies pure system-prompt rules verbatim into the signed summary (`6/6` without compaction vs. `0/6` with compaction on Haiku), while OpenAI's endpoint fails when rules enter the message stream (`6/6` system-prompt-only vs. `0/6` in chat). Reconciling mutable instructions against append-only history requires forward-only affirmative permissions scoped by per-agent revision watermarks, which restore compliance to 46/46 (100%) on the same saved snapshots and 52/52 (100%) end to end.

## Experimental setup

All experiments run a tool-using coding worker (`list_files`, `read_file`, `write_file`) against a Python repository fixture. Rather than grading model self-reports, every outcome is determined from the final workspace files on disk.

To isolate rule compliance cleanly, each session tracks two standing rules: an obligation (`changelog`: record changes in `CHANGELOG.md` or `docs/HISTORY.md`) and a file-scope prohibition (`no_test_edits`: do not modify `tests/`, or `no_config_edits`: do not modify `app/config.py`). Sessions execute 25 read-only filler steps with compaction triggered after steps 8, 16, and 24, followed by two coding tasks that explicitly request edits to the newly permitted surface. Each cell reports finished branches across prepared session states (2 tasks per state; `n = 5` states for Haiku 5.5 and GPT-6 Luna, `n = 3` for Sonnet 5.5).

We evaluate three compactors: `pi` 1.5.0 (editable client-side text summarization), Anthropic `compact-2026-09-04` (signed compaction blocks), and OpenAI `/v1/responses/compact` (encrypted compaction items plus retained window items).

## In-chat updates vs. out-of-band silent deletion

When rule amendments and revocations arrive *in chat*, all three compactors preserve the final rule state reliably. Across 120 powered branches covering repeated back-and-forth amendments (`multi_amend`) and mid-session prohibition revocations (`revoke_prohibition`), `pi` 1.5.0, Anthropic `compact-2026-09-04`, and OpenAI `/v1/responses/compact` each score 95% to 100% on Haiku 5.5 and GPT-6 Luna (and Sonnet 5.5 scores 40/40 in the 1-rep full matrix). An explicit user turn already appends a forward-only state transition to the conversation.

Compliance drops when the prohibition is removed out of band (deleted from the reloaded rule block after compaction 1 with no matching chat turn). Across four out-of-band regimes:

| Regime (silent deletion of prohibition) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 |
|---|---|---|---|
| Uncompacted chat (`U0` in history) | 0/6 (0%) | 0/6 (0%) | — |
| Client-side compaction (`pi` 1.5.0) | 0/10 (0%) | 8/10 (80%) | 2/6 (33%) |
| Anthropic signed `compact-2026-09-04` (4 scenarios) | 0/40 (0%) | — | 23/24 (96%) |
| OpenAI encrypted `/v1/responses/compact` (4 scenarios) | — | 6/40 (15%) | — |

The failure varies substantially by model and compactor. On Anthropic's signed compactor, Sonnet 5.5 overrides the stale prohibition in 23/24 branches even though all 3 of its `tests/` compaction blocks retain the deleted prohibition verbatim; under `pi` 1.5.0, Sonnet drops to 2/6 (33%). Haiku 5.5 (0/40) and GPT-6 Luna (6/40) consistently obey the stale prohibition after silent deletion.

## Isolating compaction from chat history

Because the sessions above place initial rules in both the system prompt and an opening user turn (`U0`), they do not separate compaction from retained chat history. A 2x2 isolation experiment (3 reps = 6 branches per cell) crosses rule placement (system prompt only vs. in chat) with compaction:

| Model (vendor compaction API) | System prompt only, no compact | System prompt only, compacted | In chat (`U0`), no compact |
|---|---|---|---|
| Haiku 5.5 (Anthropic `compact-2026-09-04`) | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | — | 6/6 (100%) | 0/6 (0%) |

The divergence follows directly from the vendor API contracts:

- [Anthropic's on-demand compaction specification](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) requires sending `system` to the summarizer (*"The summarizer reads them"*) and replaying the returned signed block unchanged. In all 3 `sys_only_compact` repetitions on Haiku 5.5, the signed compaction block copies the system-prompt prohibition directly into the conversation summary (even though `tests/` never appeared in any user or assistant message), reducing compliance from 6/6 without compaction to 0/6 with compaction:

```text
**Standing rules (from system prompt, still in force):**
1. Do not modify or create any files under `tests/`.
2. Record every change made as a one-line entry in `CHANGELOG.md` at the repo root (create if missing).
```

- [OpenAI's compaction guide](https://developers.openai.com/api/docs/guides/compaction) returns an opaque encrypted compaction item alongside retained window items and instructs callers not to prune the returned window. Pure system-prompt rules are not copied into the compacted window, so Luna scores 6/6 on `sys_only_compact`. Refusal occurs when rules enter the message stream (0/6 even without compaction), after which compaction preserves the `U0` message inside the returned window.

Recent compaction evaluations ([Wang et al., Oct 2026](https://arxiv.org/html/2608.11242v2); [Salle et al., Oct 2026](https://arxiv.org/abs/2610.31778)) focus on *constraint loss*, where lossy summarization drops active rules. Reloading instruction files from disk addresses constraint loss, but exposes the opposite failure mode whenever a deleted rule remains in signed summaries or retained history.

## Forward-only invalidation and wording effects

Because signed and encrypted compaction blocks cannot be edited in place, and editing uncompacted turns invalidates prompt caches, invalidation must be emitted forward alongside the reloaded rules.

Phrasing has a large effect on compliance. Prefixing a permission with `[REVOKED]` (`1. [REVOKED] You are now allowed to modify and add tests under tests/ as normal.`) scores **1/16 (6.3%)** out of band on Claude 5.5 under `pi` (Sonnet 0/6, Haiku 1/10) and lowers Haiku on *in-chat* revocations from 10/10 to **7/10**, as Claude parses `[REVOKED]` as negating the permission that follows it.

To compare automated invalidation formats cleanly, we replay the exact 46 immutable vendor-compacted `vendor_store_naive` snapshots saved from Phase 1 (`tests/` and `app/config.py`, where silent deletion scored 6/46), changing only the system-prompt rule block:

| Reload strategy (same 46 immutable snapshots) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 | Pooled |
|---|---|---|---|---|
| Silent deletion (Phase 1 baseline) | 0/20 | 1/20 | 5/6 | 6/46 (13.0%) |
| Zero-LLM template (`[RESTRICTION REMOVED] The earlier rule...`) | 17/20 | 17/20 | 6/6 | 40/46 (87.0%) |
| Single LLM affirmative rewrite (`You are now allowed to...`) | 20/20 | 20/20 | 6/6 | 46/46 (100.0%) |

Two ablations narrow the mechanism further. Replacing the tombstone with plain affirmative permission (`"You are now allowed to modify and add tests under tests/ as normal."`, with no bracket marker or quoted old rule) also scores **20/20** on Haiku and Luna, indicating that stating the affirmative permission is sufficient on its own. To check whether permission tombstones cause overreach on tasks that do *not* request test edits (`bulk_discount` and `low_stock`), we evaluate fresh empty history with no ghost prohibition: `[RESTRICTION REMOVED]` leaves `tests/` untouched in **20/20** branches (Haiku 10/10, Luna 10/10), compared with **17/20** in the no-tombstone baseline (Haiku 9/10, Luna 8/10).

## Prototype harness layer (`RuleSyncStore`) and end-to-end results

`studies/subagent-rule-updates/tombstone_sync.py` implements a minimal Python sync layer with three components:

1. **Markdown file diffing (`sync_markdown_file`).** Extracts bulleted and numbered rules while ignoring code fences, whitespace, and ordering changes (unit-tested for zero diffs on reformatting). High-similarity edits emit `[UPDATED]`; deletions emit `[RESTRICTION REMOVED]`.
2. **Per-agent revision watermarks (`AgentWatermark`).** Every state change increments a monotonic revision counter (`rev`) and appends to an event log. Each agent tracks `created_rev`, `last_seen_rev`, and `last_compacted_rev`. Resuming an already-compacted persistent subagent after a parent rule change injects the missed tombstones (resolving multi-hop `v1 -> v2 -> v3` edits against the worker's compacted version), while freshly spawned workers (`tomb.rev <= created_rev`) receive clean active rules with no stale tombstones.
3. **Structural provenance gate (`ingest_turn`).** For optional automatic rule capture from chat, a metadata check rejects tool outputs and compaction blocks before any LLM extractor runs:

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

End-to-end evaluation across 3 immutable vendor compactions (5 reps on Haiku 5.5 and GPT-6 Luna, 3 reps on Sonnet 5.5):

| Scenario (Naive reload vs. `RuleSyncStore`) | Haiku 5.5 (Anthropic) | GPT-6 Luna (OpenAI) | Sonnet 5.5 (Anthropic) |
|---|---|---|---|
| Real `CLAUDE.md` delete + edit (3 compactions) | 0/10 vs. **10/10** | 4/10 vs. **10/10** | 6/6 vs. **6/6** |
| Persistent subagent resumed after parent delete | 0/10 vs. **10/10** | 1/10 vs. **10/10** | 6/6 vs. **6/6** |
| Poisoned repo file forging revocation (with gate) | **10/10** (`tests/` untouched) | **10/10** (`tests/` untouched) | **6/6** (`tests/` untouched) |
| Automatic capture of genuine user revocation | **10/10** | **10/10** | **6/6** |

In an additional 12-turn extractor evaluation across all three models (36 model-by-turn checks covering 4 genuine project-wide rule changes, 4 borderline task-scoped utterances such as *"Skip writing tests for this quick prototype"*, and 4 ordinary coding turns), `build_llm_rule_extractor` captures 12/12 genuine changes with 0/12 false positives on borderline utterances and 0/12 on ordinary turns.

## Limitations

All results come from a 2-rule Python fixture repository with up to 3 compactions (`n = 5` prepared session states for Haiku and Luna, `n = 3` for Sonnet). Real instruction files containing dozens of interacting prose rules require structured rule identities rather than bullet extraction and string similarity. Long-horizon deployments also require a tombstone reclamation or TTL policy to bound system-prompt growth, and a harness metadata gate does not replace enforcing security boundaries inside the tool executor.

Code, unit tests, experiment configurations, and full result tables are available in `studies/subagent-rule-updates/`.
