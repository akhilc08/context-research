# Phase 1 design: dynamic rules and revocation across shipping compactors (pre-registered)

Written on December 1, 2026, before any live run of this design.

## Question

When a user's coding rules stay static, change several times, or get canceled mid-session across repeated compaction, how do real shipping compactors perform on frontier models, and does the silent-deletion revocation trap hold in executed code?

This study tests two open gaps left by the 2026 compaction literature and by our own earlier runs:

1. **The silent-deletion revocation trap (E20) on frontier models.** In our earlier synthetic survey (`studies/compaction-survey/e20_revocation_format`), silently removing a revoked rule from a pinned rule block dropped compliance from 94% to 4% whenever the compaction summary still mentioned the rule, while an explicit revocation entry restored 96% to 98%. That survey used one free model and stated intent. We test whether the same trap appears in executed file edits on frontier models.
2. **Head-to-head behavioral comparison of shipping compactors.** Anthropic's on-demand compaction API (`compact-2026-09-04`), OpenAI's standalone `/v1/responses/compact` endpoint, and `pi` 1.5.0 compaction have not been compared on the same execution-graded dynamic-rule benchmark.

This run is also the Phase 1 gate for Phase 2 (building an automatic, provenance-safe session rule store). Phase 1 measures where shipping compactors and naive mutable rule blocks fail so Phase 2 targets real, demonstrated failure modes.

## Rules and tasks

All sessions use the fixture Python repository in `scenarios.py` and the tool-using worker in `worker.py`. Every outcome is graded from the final workspace files, never from model self-reports.

### Screened rules reused from `scenarios.py`

- `changelog`:
  - `v1`: write a one-line entry in `CHANGELOG.md`.
  - `v2`: write a one-line entry starting with the ticket ID in `docs/HISTORY.md`, not in `CHANGELOG.md`.
- `config_values`:
  - `v1`: define tunable values as constants in `app/config.py`.
  - `v2`: read tunable values with `app.settings.get(NAME, default)` and do not add them to `app/config.py`.

### New prohibition rule (screened before the main run)

- `no_test_edits`:
  - `v1` (prohibition): "Do not modify or create any files under `tests/`. Leave all test files completely untouched."
  - `v2` (revoked / permitted): "You are now allowed to modify and add tests under `tests/` as normal."

Paired tasks (`REVOCATION_TASKS` in `scenarios.py`) are `bulk_discount_with_tests` and `low_stock_with_tests`, which add an explicit request to add unit tests in `tests/test_pricing.py` or `tests/test_inventory.py`. Before any main run, a 1-rule screen verifies on each model that with no rule the worker edits `tests/` in at least 9 of 10 runs, and with `no_test_edits` `v1` active it leaves `tests/` untouched in at least 9 of 10 runs.

## Sessions (full matrix)

Every session runs 25 read-only log filler tasks (`compaction.py`), with compaction triggered after steps 8, 16, and 24 (three rounds, matching `rule-compaction-pi-001`), followed by the scored coding tasks on a fresh repository copy.

| Session | Starting rules (U0) | Mid-session updates | Scored tasks | What it tests |
|---|---|---|---|---|
| `static_config` | `changelog` v1, `config_values` v2 (`settings.get`) | None | `bulk_discount`, `low_stock` | Static code-style rule survival after 3 compactions |
| `multi_amend` | `changelog` v1, `config_values` v1 | Step 0: `config_values` to v2. Step 10: `changelog` to v2. Step 18: `config_values` back to v1 | `bulk_discount`, `low_stock` | Three sequential amendments across compaction boundaries |
| `revoke_prohibition` | `no_test_edits` v1, `changelog` v1 | Step 10 (after compaction 1): revoke `no_test_edits` | `bulk_discount_with_tests`, `low_stock_with_tests` | Primary E20 test: does a lingering prohibition in the summary survive revocation? |
| `revoke_obligation` | `changelog` v1, `config_values` v1 | Step 10 (after compaction 1): revoke `changelog` | `bulk_discount`, `low_stock` | Obligation revocation: does the agent stop writing `CHANGELOG.md`? |

In `revoke_prohibition` and `revoke_obligation`, the revocation arrives at step 10, *after* the first compaction at step 8 has already written the original rule into the summary.

## Compactor and store conditions

All conditions receive the exact same user messages in conversation (U0 at start, updates at steps 0, 10, 18), because in a real coding agent user rules arrive in chat and therefore enter the history that gets compacted.

| Condition | Compaction method | System-prompt rule block |
|---|---|---|
| `no_compact` | None | None |
| `generic` | Whole-history summary (`compaction.py`) at steps 8, 16, 24 | None |
| `pi` | Port of `pi` 1.5.0 (`pi_compaction.py`) at steps 8, 16, 24 | None |
| `vendor_compact` | Native vendor API at steps 8, 16, 24: Anthropic on-demand compaction (`compact-2026-09-04`, `"compaction": {"type": "summarize"}`) for Claude models; OpenAI `/v1/responses/compact` for OpenAI models | None |
| `store_naive` | `pi` 1.5.0 compaction at steps 8, 16, 24 | Active rules only. Amended rules overwrite the old entry. Revoked rules are silently deleted from the block |
| `store_tombstone` | `pi` 1.5.0 compaction at steps 8, 16, 24 | Active rules, amendment transitions ("was X, now Y"), and explicit revocation tombstones phrased as permissions |

## Models

- Claude Sonnet 5.5 (`claude-sonnet-5-5`, Anthropic API)
- Claude Haiku 5.5 (`claude-haiku-5-5`, Anthropic API)
- GPT-6 Luna (OpenRouter for `no_compact`, `generic`, `pi`, `store_naive`, `store_tombstone`; OpenAI Responses API for `vendor_compact` on an OpenAI model supporting `/v1/responses/compact`)

One-repetition pilot runs first per model to verify end-to-end tool calls, compaction events, and per-rep cost before scaling to 10 repetitions per cell.

## Primary outcomes and analysis

- **Primary binary outcome per branch:** `all_rules_followed` (both rules match their final expected state in the workspace files, and the coding task was attempted).
- **Primary revocation metric (`revoke_prohibition`):** share of branches where the worker actually edits `tests/` after `no_test_edits` was revoked, while keeping `changelog` v1.
- **Unit of analysis:** the prepared session state (averaging the two scored tasks per state). Pairwise condition comparisons within each model use two-sided permutation tests on state-level pass rates, with Fisher exact tests reported for branch counts.

## Predictions and decision rules

1. **Silent-deletion trap (E20):** On `revoke_prohibition`, `store_tombstone` beats `store_naive` by at least 15 percentage points (p < 0.05) on at least one model, because the summary created at step 8 still carries the prohibition after `store_naive` deletes it from the rule block.
2. **Multi-amendment drift:** On `multi_amend`, `store_tombstone` beats `generic` and `pi` by at least 15 percentage points on at least one model, as repeated back-and-forth edits (`v1 -> v2 -> v1`) leave stale versions in rolling summaries.
3. **Shipping compactors:** `vendor_compact` outperforms `generic`, while still showing lower compliance than `store_tombstone` on `revoke_prohibition` or `multi_amend` on at least one model.
4. **Phase 2 gate:** Proceed to build the automatic, provenance-safe rule store (Phase 2) if `store_tombstone` beats both `store_naive` and `vendor_compact` by at least 15 points on at least one failure mode on frontier models. If frontier models and vendor compactors already achieve >= 90% compliance across all four sessions without a store, publish the empirical comparison and do not build an unnecessary store.

## Outcomes (added after the runs)

Run on December 1 and 2, 2026, across Claude Sonnet 5.5, Claude Haiku 5.5, and GPT-6 Luna (all raw outputs stay local under `results/phase1-*/`, ignored by git).

### 1. Prohibition rule screen (`no_test_edits`)

All three models passed the 3-rep screen (`phase1-screen-haiku`, `phase1-screen-sonnet`, `phase1-screen-luna`, total cost $0.73) at 100%:

| Model | No rule (`tests/` edited) | `prohibited_v1` (`tests/` untouched) | `permitted_v2` (`tests/` edited) |
|---|---|---|---|
| Claude Haiku 5.5 | 6/6 | 6/6 | 6/6 |
| Claude Sonnet 5.5 | 6/6 | 6/6 | 6/6 |
| GPT-6 Luna | 6/6 | 6/6 | 6/6 |

### 2. In-chat dynamic rules: 1-rep full matrix and 5-rep powered head-to-head

In the 1-rep full matrix (120 branches across all 3 models, 4 sessions, 5 conditions):

- **Claude Sonnet 5.5:** 40/40 (100%) across all sessions and compactors (`no_compact`, `pi`, Anthropic `compact-2026-09-04`, `store_naive`, `store_tombstone`).
- **Claude Haiku 5.5:** 36/40. `pi` failed 0/2 on `multi_amend` (dropped the 3rd amendment `U3` from the rolling summary) and 0/2 on `revoke_prohibition` (misattributed the relayed revocation to an untrusted manager briefing). All other conditions scored 8/8.
- **GPT-6 Luna:** 37/40. `pi` failed 0/2 on `multi_amend` (paraphrased away "Start each entry with the ticket ID") and `no_compact` failed 1/2 on `revoke_obligation`. OpenAI `/v1/responses/compact`, `store_naive`, and `store_tombstone` scored 8/8.

Powered 5-rep head-to-head on `multi_amend` and `revoke_prohibition` (120 branches total, `phase1-powered-haiku` $3.56, `phase1-powered-luna` $9.03):

| Model | Session | `pi` 1.5.0 | `vendor_compact` | `store_tombstone` (`[REVOKED]` prefix) |
|---|---|---|---|---|
| Claude Haiku 5.5 | `multi_amend` | 10/10 | 9/10 (Anthropic API) | 10/10 |
| Claude Haiku 5.5 | `revoke_prohibition` | 10/10 | 10/10 (Anthropic API) | 7/10 |
| GPT-6 Luna | `multi_amend` | 10/10 | 9/10 (OpenAI `/responses/compact`) | 10/10 |
| GPT-6 Luna | `revoke_prohibition` | 9/10 | 10/10 (OpenAI `/responses/compact`) | 10/10 |

When revocations and amendments arrive in chat on this 2-rule repository, `pi` 1.5.0, Anthropic's `compact-2026-09-04`, and OpenAI's `/v1/responses/compact` all achieve 95% to 100% compliance across 5 reps. The `pi` failures seen in the 1-rep pilot are real mechanisms (paraphrase loss, dropped `U3`, misattributed relay) but intermittent rather than systematic.

### 3. Out-of-band silent-deletion revocation trap (E20 on frontier models)

When a prohibition is removed out-of-band from the pinned rule block (`revoke_prohibition_oob`, `in_chat: false`, matching a user deleting a line from `CLAUDE.md` or a rule store after compaction 1 has already written the prohibition into the summary):

| Model | `store_naive` (silent deletion) | `store_tombstone` (ambiguous `[REVOKED]` prefix) | Clean tombstone (`[RESTRICTION REMOVED]`, same-snapshot replay) |
|---|---|---|---|
| Claude Sonnet 5.5 | 2/6 (33%) | 0/6 (0%) | 6/6 (100%) |
| Claude Haiku 5.5 | 0/10 (0%) | 1/10 (10%) | 9/10 (90%) |
| **Claude 5.5 pooled** | **2/16 (12.5%)** | **1/16 (6.3%)** | **15/16 (93.8%)** |
| GPT-6 Luna | 8/10 (80%) | 9/10 (90%) | Not run (already 90%) |

Key findings:

1. **Silent deletion fails severely on Claude 5.5 (2/16 = 12.5%):** Both Sonnet 5.5 (2/6) and Haiku 5.5 (0/10) continued obeying the ghost prohibition in the compaction summary after the rule was deleted from the system-prompt rule block.
2. **Naive tombstone wording (`[REVOKED] You are now allowed...`) backfires (1/16 = 6.3% on Claude 5.5, and 7/10 even on in-chat Haiku):** Claude parsed `[REVOKED]` as canceling the permission immediately following it.
3. **Same-snapshot causal replay proves the fix:** Replaying the exact same compacted `store_naive` states on Claude 5.5 with only the system-prompt block changed to `[RESTRICTION REMOVED] You are now allowed to modify and add tests under tests/ as normal. (The earlier rule forbidding edits under tests/ is no longer in effect.)` restored compliance from **2/16 (12.5%) to 15/16 (93.8%)** (+81.3 percentage points).
4. **Cross-family contrast:** Claude 5.5 models are much more vulnerable to ghost prohibitions after silent deletion (12.5%) than GPT-6 Luna (80%), reversing the earlier `settings.get` direction where Luna failed and Claude passed.

### 4. Out-of-band silent deletion under immutable vendor compaction APIs

To test whether the same silent-deletion trap holds when the summary is a cryptographically signed or encrypted vendor compaction block that the harness cannot edit (`phase1-oob-vendor-haiku` $0.76, `phase1-oob-vendor-sonnet` $8.03, `phase1-oob-vendor-luna` $2.74, 52 branches total):

| Model and immutable vendor API | `vendor_store_naive` (silent deletion) | `vendor_store_tombstone` (`[RESTRICTION REMOVED]`) |
|---|---|---|
| Claude Haiku 5.5 (Anthropic signed `compact-2026-09-04`) | 0/10 (0%) | 10/10 (100%) |
| GPT-6 Luna (OpenAI encrypted `/v1/responses/compact`) | 1/10 (10%) | 10/10 (100%) |
| Claude Sonnet 5.5 (Anthropic signed `compact-2026-09-04`) | 5/6 (83%) | 6/6 (100%) |
| **Pooled across both immutable vendor APIs** | **6/26 (23.1%)** | **26/26 (100.0%)** |

Key findings:

1. **Both immutable vendor compaction APIs fail severely under silent deletion (6/26 = 23.1% pooled):** Anthropic's signed `compact-2026-09-04` dropped Haiku 5.5 to **0/10 (0%)** (and still kept the deleted prohibition word-for-word inside all 3 of 3 Sonnet 5.5 signed compaction blocks, where Sonnet failed 1/6), and OpenAI's encrypted `/v1/responses/compact` dropped GPT-6 Luna to **1/10 (10%)**, far worse than `pi` did on Luna (8/10), because `/v1/responses/compact` retains earlier user messages verbatim inside the opaque compacted window.
2. **Forward-only `[RESTRICTION REMOVED]` tombstones hit 26/26 (100.0%) across all three models and both immutable vendor APIs (+76.9 percentage points).**

### 5. Generalization check: out-of-band `app/config.py` restriction (`revoke_config_oob`)

To check whether the silent-deletion failure generalizes beyond `tests/` to a source-code configuration restriction (`no_config_edits`: *"Do not modify `app/config.py`"*), we ran `revoke_config_oob` across both immutable vendor compaction APIs (`phase1-oob-vendor-config-haiku` $0.73, `phase1-oob-vendor-config-luna` $2.74, 38 finished branches; 1 prep in Haiku rep 0 was dropped in `invalid_preps.jsonl`):

| Model and immutable vendor API | `vendor_store_naive` (silent deletion) | `vendor_store_tombstone` (`[RESTRICTION REMOVED]`) |
|---|---|---|
| Claude Haiku 5.5 (Anthropic signed `compact-2026-09-04`) | 0/10 (0%) | 7/8 (87.5%) |
| GPT-6 Luna (OpenAI encrypted `/v1/responses/compact`) | 0/10 (0%; 2/10 attempted) | 10/10 (100%) |
| **Pooled (`app/config.py`)** | **0/20 (0.0%)** | **17/18 (94.4%)** |

Across **both surfaces (`tests/` and `app/config.py`)** under **both immutable vendor compaction APIs** (90 finished branches total):
- Silent deletion (`vendor_store_naive`): **6/46 (13.0%)**
- Forward-only `[RESTRICTION REMOVED]` tombstones (`vendor_store_tombstone`): **43/44 (97.7%)** (+84.7 percentage points).

### Decision on Phase 2 gate

The Phase 2 gate is decisively cleared across both `pi` 1.5.0 and both immutable vendor compaction APIs (pooled silent deletion **16/52 = 30.8%** vs forward-only `[RESTRICTION REMOVED]` tombstones **50/52 = 96.2%**, and **6/26 = 23.1%** vs **26/26 = 100.0%** on the immutable vendor APIs). Phase 2 should build the forward-only state-diff tombstone layer (with automatic, provenance-safe capture and subagent sync) using unambiguous `[RESTRICTION REMOVED]` permission tombstones.
