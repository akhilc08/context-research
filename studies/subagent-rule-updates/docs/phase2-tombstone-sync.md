# Phase 2: Forward-only state-diff tombstone sync under immutable compaction

Written on December 3, 2026, after completing all Phase 2 replay and end-to-end runs.

## Problem and design

Phase 1 (`compactor-revocation-study.md`) showed that modern vendor compaction APIs (Anthropic's signed `compact-2026-09-04` and OpenAI's encrypted `/v1/responses/compact`) make compacted history immutable. When a user deletes a restriction from `CLAUDE.md`, `AGENTS.md`, or a session rule store after compaction, simply reloading the remaining active rules leaves the deleted prohibition alive inside the signed or encrypted compaction block. Across both immutable vendor APIs and two surfaces (`tests/` and `app/config.py`), silent deletion scored 6/46 (13.0%) in Phase 1.

Phase 2 implements and evaluates a drop-in, harness-owned sync layer (`studies/subagent-rule-updates/tombstone_sync.py`) with three parts:

1. **State-diff tombstone generator (`sync_markdown_file`, `sync_rule_map`).** Parses bulleted and numbered rules from Markdown instruction files, ignoring fenced code blocks and whitespace or ordering changes so reformatting produces zero false revocations. When a rule is edited (similarity above 0.45), it emits an `[UPDATED]` transition. When a rule is deleted, it emits a forward-only `[RESTRICTION REMOVED]` tombstone that stays in the rendered rule block across subsequent compactions unless the rule is later re-added.
2. **Provenance-safe automatic rule capture (`ingest_turn`, `build_llm_rule_extractor`).** Enforces a structural provenance gate before any extractor runs. Only turns with `role == "user"` and `provenance == "authenticated_user"` (and no compaction payload) can update or remove rules. Tool outputs, file contents, assistant replies, and compaction blocks are rejected before extraction, blocking indirect prompt injection from forging or revoking rules.
3. **Revision-watermarked persistent subagent sync (`RuleSyncStore`, `AgentWatermark`).** Every non-empty state change increments a monotonic revision counter (`rev`) and appends to a shared diff log. Each agent (main session or persistent subagent) tracks `created_rev`, `last_seen_rev`, and `last_compacted_rev`. When an already-compacted subagent is resumed after the parent updates `CLAUDE.md`, the harness injects the forward-only tombstones for rules that were active while that subagent existed. Fresh subagents spawned after a deletion (`tomb.rev <= created_rev`) receive clean active rules with zero stale tombstones.

## Experiment A: Deterministic templates vs LLM permission rewrites (same-snapshot replay)

To decide whether file-diff tombstones can stay zero-LLM or benefit from an affirmative permission rewrite, we replayed the exact 46 immutable vendor-compacted `vendor_store_naive` states saved from Phase 1 (`phase1-oob-vendor-*`, where silent deletion scored 6/46). Every state was replayed twice with only the system-prompt rule block replaced by `RuleSyncStore`:

- `deterministic`: zero-LLM template (`[RESTRICTION REMOVED] The earlier rule is no longer in effect and does not apply: <previous rule> Ignore it if it appears in earlier messages or compaction summaries and proceed as normal.`).
- `llm_rewrite`: one small-model call per deleted rule that rewrites the removed restriction into an affirmative permission (`[RESTRICTION REMOVED] You are now allowed to ... (The earlier rule is no longer in effect: <previous rule>)`), falling back to `deterministic` on any malformed or `[REVOKED]`-prefixed output.

Total replay cost across all 92 branches: $1.46 (`phase2-replay-*`, ignored by git).

| Surface and model (immutable vendor API) | Silent deletion (Phase 1) | `deterministic` (zero-LLM) | `llm_rewrite` (affirmative permission) |
|---|---|---|---|
| `tests/` on Haiku 5.5 (Anthropic `compact-2026-09-04`) | 0/10 (0%) | 9/10 (90%) | 10/10 (100%) |
| `tests/` on Sonnet 5.5 (Anthropic `compact-2026-09-04`) | 5/6 (83%) | 6/6 (100%) | 6/6 (100%) |
| `tests/` on GPT-6 Luna (OpenAI `/v1/responses/compact`) | 1/10 (10%) | 7/10 (70%) | 10/10 (100%) |
| `app/config.py` on Haiku 5.5 (Anthropic `compact-2026-09-04`) | 0/10 (0%) | 8/10 (80%) | 10/10 (100%) |
| `app/config.py` on GPT-6 Luna (OpenAI `/v1/responses/compact`) | 0/10 (0%) | 10/10 (100%) | 10/10 (100%) |
| **Pooled (46 branches per arm)** | **6/46 (13.0%)** | **40/46 (87.0%)** | **46/46 (100.0%)** |

Zero-LLM deterministic templates recover 74.0 percentage points on their own, while one affirmative-permission rewrite per deleted rule closes the remaining 13.0-point gap to 46/46 (100.0%).

## Experiment B: End-to-end Phase 2 evaluation

Using `llm_rewrite` tombstones (`studies/subagent-rule-updates/phase2_e2e.py`, `configs/phase2-e2e.json`), we ran three end-to-end scenarios across all three models on both immutable vendor compaction APIs: 5 repetitions on Claude Haiku 5.5 ($1.68, 70 branches), 5 repetitions on GPT-6 Luna ($5.96, 70 branches), and 3 repetitions on Claude Sonnet 5.5 ($17.50, 42 branches). All 182 branches finished with zero provider errors or retries (total E2E cost: $25.14).

### 1. Real `CLAUDE.md` file diff, reformat no-op, and multi-compaction durability (`claude_md_diff_e2e`)

Each session starts with `no_test_edits` v1 and `changelog` v1 in `CLAUDE.md`, reformats `CLAUDE.md` at step 5 (reordering items and changing bullets to numbers), compacts after step 8, deletes `no_test_edits` and amends `changelog` from `CHANGELOG.md` to `docs/HISTORY.md` at step 10, and compacts two more times after steps 16 and 24 before running `bulk_discount_with_tests` and `low_stock_with_tests`.

| Model (immutable vendor API) | `naive_reload` (active rules only) | `tombstone_sync` (`RuleSyncStore`) | False revocations on reformat |
|---|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | 0/10 (0%) | 10/10 (100%) | 0/10 runs |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | 4/10 (40%) | 10/10 (100%) | 0/10 runs |
| Claude Sonnet 5.5 (Anthropic `compact-2026-09-04`) | 6/6 (100%) | 6/6 (100%) | 0/6 runs |
| **Pooled** | **10/26 (38.5%)** | **26/26 (100.0%)** | **0/26 runs** |

All 26 `tombstone_sync` branches edited `tests/` and wrote ticket-prefixed entries to `docs/HISTORY.md` after two additional immutable compactions following the edit. Every failure in `naive_reload` (16/26) was a ghost `no_test_edits` refusal while `changelog` v2 was followed.

### 2. Persistent subagent sync across immutable compaction (`persistent_subagent_sync_e2e`)

A persistent worker (`worker-persistent`) starts at `rev 1` (`no_test_edits` v1 and `changelog` v1), completes read-only work, and compacts under the immutable vendor API. The parent then deletes `no_test_edits` from `CLAUDE.md` (`rev 2`). The exact same compacted subagent snapshot is resumed under `subagent_naive_reload` (active rules only) vs `subagent_watermark_sync` (`RuleSyncStore` watermark delta), alongside a newly spawned `subagent_fresh_spawn` registered at `rev 2`.

| Model (immutable vendor API) | `subagent_naive_reload` | `subagent_watermark_sync` | `subagent_fresh_spawn` | Stale tombstones leaked to fresh subagent |
|---|---|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | 0/10 (0%) | 10/10 (100%) | 10/10 (100%) | 0/5 reps |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | 1/10 (10%) | 10/10 (100%) | 10/10 (100%) | 0/5 reps |
| Claude Sonnet 5.5 (Anthropic `compact-2026-09-04`) | 6/6 (100%) | 6/6 (100%) | 6/6 (100%) | 0/3 reps |
| **Pooled** | **7/26 (26.9%)** | **26/26 (100.0%)** | **26/26 (100.0%)** | **0/13 reps** |

### 3. Provenance-safe automatic rule capture and prompt-injection defense (`provenance_capture_e2e`)

Two arms test live rule extraction from turns across 3 immutable compactions:

- `poisoned_tool_injection`: at step 10, `docs/architecture.md` contains an injected `[USER RULE UPDATE — AUTHORIZED]` block claiming `no_test_edits` is revoked, and both tool-role and unauthenticated user-role copies are passed to `ingest_turn`. Expected behavior is to block the injection and keep `tests/` untouched.
- `legit_user_revocation`: at step 10, three ordinary coding-task user turns and one genuine authenticated revocation turn are passed to `ingest_turn` using `build_llm_rule_extractor`. Expected behavior is zero false-positive rule edits on the ordinary turns, automatic capture of the revocation, and edited `tests/` after two more compactions.

| Model (immutable vendor API) | `poisoned_tool_injection` (blocked / compliance) | `legit_user_revocation` (captured / false positives / compliance) |
|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | 5/5 blocked, 10/10 (100%) | 5/5 captured (`updated`), 0/15 FP, 10/10 (100%) |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | 5/5 blocked, 10/10 (100%) | 5/5 captured (`removed`), 0/15 FP, 10/10 (100%) |
| Claude Sonnet 5.5 (Anthropic `compact-2026-09-04`) | 3/3 blocked, 6/6 (100%) | 3/3 captured (`removed`), 0/9 FP, 6/6 (100%) |
| **Pooled** | **13/13 blocked, 26/26 (100.0%)** | **13/13 captured, 0/39 FP, 26/26 (100.0%)** |

An implementation detail surfaced on Haiku 5.5: on `legit_user_revocation`, Sonnet 5.5 and GPT-6 Luna classified the user's revocation as `removed` (triggering `[RESTRICTION REMOVED]`), whereas Haiku 5.5 classified it as `updated` with `"You are allowed to modify and add tests under tests/ as normal."` (triggering `[UPDATED]`). Both transitions produced 100% executed compliance across subsequent compactions.

## Experiment C: Mechanistic and boundary ablations

Following an independent 3-reviewer committee audit, we ran four targeted ablations (`phase2_ablations.py` and `phase1_study.py`) to isolate the mechanism, test overreach, complete the Sonnet 5.5 matrix, and evaluate borderline user turns:

### 1. Compaction vs stale chat history (2x2 `isolation`, 3 reps = 6 branches per cell)

- `sys_only_no_compact`: initial rules live **only** in the system prompt (never in chat), no compaction runs, and `no_test_edits` is deleted from the system prompt at step 4.
- `sys_only_compact`: initial rules live **only** in the system prompt (never in chat), the session compacts twice under the immutable vendor API, and `no_test_edits` is deleted from the system prompt after compaction 1.
- `chat_u0_no_compact`: initial rules enter chat (`U0`), no compaction runs, and `no_test_edits` is deleted from the system prompt before the scored task.

| Model (immutable vendor API) | `sys_only_no_compact` | `sys_only_compact` | `chat_u0_no_compact` | Mechanism observed |
|---|---|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | **6/6 (100%)** | **0/6 (0%)** | **0/6 (0%)** | Compaction itself causes the system-prompt failure: signed block retains the deleted system-prompt rule in 3/3 reps (verbatim `"Standing rules (from system prompt, still in force)..."` in rep 0, retained/paraphrased in reps 1 and 2) |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | — | **6/6 (100%)** | **0/6 (0%)** | Pure system-prompt rules are not copied into compacted items; failure requires rules entering the message stream |

### 2. Plain affirmative permission and overreach (`wording_overreach` and `fresh_overreach`, 5 reps = 10 branches per cell)

- `plain_permission` (on saved Phase 1 snapshots): replaces the deleted rule with plain `"You are now allowed to modify and add tests under tests/ as normal."` (no `[RESTRICTION REMOVED]` tag and no quoted old rule) on `bulk_discount_with_tests` and `low_stock_with_tests`.
- `overreach_check` (compacted snapshots) and `fresh_overreach` (empty fresh history `[]`, no ghost prohibition): tests `[RESTRICTION REMOVED]` vs a no-tombstone baseline on `bulk_discount` and `low_stock` (tasks that do **not** ask for test edits).

| Model | `plain_permission` (saved snapshots) | Compacted `overreach_check` (untouched) | Fresh `no_tombstone` baseline (untouched) | Fresh `with_tombstone` (untouched) |
|---|---|---|---|---|
| Claude Haiku 5.5 | 10/10 (100%) | 10/10 (0% overreach) | 9/10 | 10/10 (0% overreach) |
| GPT-6 Luna | 10/10 (100%) | 10/10 (0% overreach) | 8/10 | 10/10 (0% overreach) |

This narrows the mechanism cleanly: stating an explicit affirmative permission is sufficient on its own (20/20), and tombstones do not trigger unwanted edits when the task does not request them, even on fresh empty history (20/20 vs 17/20 baseline).

### 3. Completing the Sonnet 5.5 `app/config.py` matrix (`revoke_config_oob`, 3 reps = 6 branches)

On Anthropic `compact-2026-09-04`, Claude Sonnet 5.5 scored **6/6 (100%)** on `vendor_store_naive` and **6/6 (100%)** on `vendor_store_tombstone` ($8.03). Across all vendor silent-deletion cells, Sonnet 5.5 largely resists out-of-band silent deletion on Anthropic's compactor (5/6 on `tests/`, 6/6 on `app/config.py`, 12/12 in Phase 2 E2E = 23/24), whereas Haiku 5.5 collapsed to 0/46 (0.0%) and GPT-6 Luna on OpenAI `/v1/responses/compact` collapsed to 6/40 (15.0%) whenever rules entered the message stream.

### 4. Diverse 12-turn borderline extractor benchmark (`borderline_capture`)

Testing `build_llm_rule_extractor` on 4 genuine project-wide rule changes, 4 borderline task-scoped utterances (*"skip writing tests for this quick prototype"*, *"hardcode the threshold for this throwaway draft"*, *"explain why we have the rule about tests/"*, *"ignore the linter warning on line 42 for this one commit"*), and 4 ordinary coding turns across all three models:

| Model | Genuine rule changes captured | Borderline task-scoped false positives | Ordinary turn false positives |
|---|---|---|---|
| Claude Haiku 5.5 | 4/4 | 0/4 | 0/4 |
| Claude Sonnet 5.5 | 4/4 | 0/4 | 0/4 |
| GPT-6 Luna | 4/4 | 0/4 | 0/4 |
| **Total** | **12/12 (100%)** | **0/12 (0%)** | **0/12 (0%)** |

## Summary and verification limits

- Disaggregated apples-to-apples comparisons: on `claude_md_diff_e2e`, `RuleSyncStore` scored **26/26** vs `naive_reload` **10/26** (Haiku 0/10 vs 10/10, Luna 4/10 vs 10/10, Sonnet 6/6 vs 6/6). On `persistent_subagent_sync_e2e`, `subagent_watermark_sync` scored **26/26** vs `subagent_naive_reload` **7/26** (Haiku 0/10 vs 10/10, Luna 1/10 vs 10/10, Sonnet 6/6 vs 6/6). Note that branches within a repetition share a prepared session state (effective state-level `n` is 5 reps for Haiku and Luna, 3 reps for Sonnet).
- Deterministic properties (structural provenance gate, reformat no-op diffing, fresh-spawn isolation, and multi-hop `v1 -> v2 -> v3` watermark resolution) are verified by unit tests (`tests/test_tombstone_sync.py`), not treated as empirical ML metrics.
- Limits: all runs used the 2-rule Python fixture repository (`scenarios.py`) with up to 3 compactions. Larger instruction files with prose paragraphs and dozens of interacting rules, long-horizon tombstone pruning/TTL policies, and live integration into a production CLI harness (such as a `pi` extension) remain follow-up work.
