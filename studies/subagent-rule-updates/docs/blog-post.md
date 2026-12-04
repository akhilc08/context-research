# Why Deleting a Rule From `CLAUDE.md` Fails After Compaction

Suppose you start a long coding session with an instruction file (`CLAUDE.md` or `AGENTS.md`) that tells the agent: *"Do not modify or create any files under `tests/`."* Halfway through the session, the conversation fills the context window and the harness compacts older history into a summary. Later, you delete that line from `CLAUDE.md` and ask the agent to fix a bug and add unit tests.

Even though the reloaded system prompt no longer mentions `tests/`, the agent still refuses to touch the test directory.

I ran a controlled benchmark across Anthropic's signed compaction API (`compact-2026-09-04`) and OpenAI's encrypted compaction endpoint (`/v1/responses/compact`) to find out why this happens and how to fix it. Every run used a tool-using coding agent on a small Python repository, and every outcome was graded strictly from the final files on disk rather than model self-reports.

Two findings stood out. First, when rules are updated *in chat*, modern compactors already handle them 95% to 100% of the time. The failure is specific to out-of-band **silent deletion**, such as editing `CLAUDE.md` or resuming an already-compacted subagent. Second, on Anthropic's `compact-2026-09-04`, even rules that lived *only* in the system prompt and never appeared in a single chat message get copied verbatim into the signed compaction block:

```text
**Standing rules (from system prompt, still in force):**
1. Do not modify or create any files under `tests/`.
2. Record every change made as a one-line entry in `CHANGELOG.md` at the repo root (create if missing).
```

Because that compaction block is cryptographically signed, the harness cannot edit the stale prohibition out of history. Reloading a shorter `CLAUDE.md` leaves the old rule sealed inside the conversation with nothing contradicting it. The fix is to treat instruction files like a versioned cache and emit forward-only affirmative permissions whenever a rule is deleted or changed.

---

## Why immutable compaction creates a stale-cache problem

When a coding agent runs for dozens of tool calls, its message history outgrows the context window. Earlier harnesses solved this by asking an LLM to summarize the conversation into plain text and replacing the old messages with that summary. If a rule changed later, the harness could in principle rewrite or filter the summary text.

Server-side compaction APIs changed that contract in ways that are documented right in the vendor specs:

- **Anthropic `compact-2026-09-04`** ([Compaction on demand docs](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)) returns a `compaction` block with readable summary text and a server signature. The docs explicitly instruct callers to *"send the same `system` prompt and `tools` that you use for the rest of the conversation. The summarizer reads them,"* and then to *"send it in future requests exactly as it came."*
- **OpenAI `/v1/responses/compact`** ([Compaction guide](https://developers.openai.com/api/docs/guides/compaction)) returns a compacted context window containing an opaque encrypted compaction item alongside retained items from the previous window. The docs warn: *"do not prune `/responses/compact` output. The returned window is the canonical next context window, so pass it into your next `/responses` call as-is."*

In both cases, once a prohibition enters the compacted history, the harness cannot erase it in place. It can only append or update what goes into future prompts.

## The opposite of forgetting

Most recent compaction research focuses on the mirror-image problem: agents *forgetting* rules after compaction. In *Lost in Context Compaction* ([Wang et al., Oct 2026](https://arxiv.org/html/2608.11242v2)), evaluated compactors dropped 83% of user side constraints on average, causing agents to violate rules like *"do not delete any emails until I confirm."* In *Benchmarks Are Surprisingly Compaction-Friendly* ([Salle et al., Oct 2026](https://arxiv.org/abs/2610.31778)), process instructions and scope exclusions were dropped roughly 6x more often than feature requirements (36.8% vs. 6.2%) in real coding sessions. Related work examines agents hallucinating unsupported restrictions in self-written handoff summaries ([Chu, Nov 2026](https://arxiv.org/html/2611.06545)) or tracking authority and revocation counters across derived agent memory ([ClawMMU, Oct 2026](https://exa.ai/library/publication/g3v2gy9r2dg)).

The standard engineering fix for forgetting is to keep rules out of chat and re-inject `CLAUDE.md` from disk after every compaction. That solves forgetting, but it exposes the opposite failure mode: what happens when a rule is *too sticky*? When a user intentionally deletes a restriction from `CLAUDE.md` after compaction, re-injecting the shorter file from disk does not clear a prohibition that was already frozen inside an immutable compaction block or retained message window.

---

## In-chat updates work, out-of-band silent deletion breaks

Before building any fix, I tested whether shipping compactors already handle dynamic rules when those rules change *inside* the conversation. On a 2-rule Python fixture repository with 25 read-only filler steps and 3 compaction rounds (after steps 8, 16, and 24), I compared `pi` 1.5.0 compaction, Anthropic `compact-2026-09-04`, and OpenAI `/v1/responses/compact` on repeated amendments (`multi_amend`) and mid-session revocations (`revoke_prohibition`).

Across 120 powered branches (5 repetitions per cell, 2 scored tasks per prepared session state):

- **Claude Haiku 5.5** scored 10/10 on `multi_amend` and 10/10 on `revoke_prohibition` under `pi`, and 9/10 and 10/10 under Anthropic `compact-2026-09-04`.
- **GPT-6 Luna** scored 10/10 and 9/10 under `pi`, and 9/10 and 10/10 under OpenAI `/v1/responses/compact`.
- **Claude Sonnet 5.5** scored 40/40 in the 1-rep full matrix across all compactors.

When the user explicitly revokes a rule in chat, modern compactors largely preserve the latest state.

The collapse happens when the revocation happens **out of band**. If a user deletes `no_test_edits` from `CLAUDE.md` (or from a system-prompt rule block) after compaction 1 has already run, the harness reloads only the remaining active rules (`naive_reload`). Across four out-of-band scenarios on the immutable vendor APIs (`tests/` replay, `app/config.py` replay, real `CLAUDE.md` diff across 3 compactions, and persistent subagent resume), the matched silent-deletion pass rates split sharply by model:

- **Claude Haiku 5.5 (Anthropic `compact-2026-09-04`):** **0/40 (0.0%)**. Every single branch refused to edit the newly permitted files.
- **GPT-6 Luna (OpenAI `/v1/responses/compact`):** **6/40 (15.0%)** (1/10 on `tests/`, 0/10 on `app/config.py`, 4/10 on `CLAUDE.md` E2E, 1/10 on persistent subagent resume).
- **Claude Sonnet 5.5 (Anthropic `compact-2026-09-04`):** **23/24 (95.8%)** (5/6 on `tests/`, 6/6 on `app/config.py`, 12/12 in E2E). Sonnet largely overrode the stale prohibition on Anthropic's compactor, even though its signed compaction blocks still contained the deleted rule word-for-word in 3 of 3 `tests/` reps. Notably, Sonnet did fail **2/6 (33%)** under `pi` 1.5.0 compaction on the same out-of-band deletion.

This cross-model split matters in practice. Production coding agents increasingly delegate work to smaller, cheaper worker models (like Haiku) or run across heterogeneous subagent fleets. A reload strategy that works on Sonnet 5.5 can still fail 100% of the time on Haiku 5.5.

---

## Two distinct persistence paths: the 2x2 isolation proof

An obvious objection to the runs above is that those sessions seeded the initial rules both in the system prompt and as an initial user turn (`U0`) in chat history. That leaves an open question: did *compaction* cause the refusal, or did the stale user message in chat history cause it on its own?

To separate the two mechanisms, I ran a 2x2 isolation ablation (3 repetitions = 6 branches per cell) crossing rule placement (system prompt only vs. in chat) with compaction (none vs. immutable vendor API):

| Model (immutable vendor API) | System prompt only, no compaction | System prompt only, compacted | In chat (`U0`), no compaction |
|---|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | **6/6 (100%)** | **0/6 (0%)** | **0/6 (0%)** |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | — | **6/6 (100%)** | **0/6 (0%)** |

The table exposes two separate failure paths:

1. **System-prompt freezing inside Anthropic's signed compactor.** When `no_test_edits` lived strictly in the system prompt and never entered chat, Haiku 5.5 passed **6/6 (100%)** after silent deletion with no compaction. Turning on Anthropic `compact-2026-09-04` dropped Haiku to **0/6 (0%)**. Inspecting the raw `requests.jsonl` responses showed that Anthropic's compactor copied the system-prompt prohibition into the signed compaction block in all 3 repetitions (verbatim under the heading `Standing rules (from system prompt, still in force)` in rep 0, and retained or paraphrased in reps 1 and 2). Compaction itself created the ghost rule.
2. **Message-stream retention on both vendors.** On OpenAI `/v1/responses/compact`, pure system-prompt deletion succeeded **6/6 (100%)** because OpenAI's compactor did not copy system-prompt rules into the compacted window. However, whenever rules enter the message stream (either via user chat turns or harnesses that inject `CLAUDE.md` as user/tool reminders), silent deletion from the system prompt fails **0/6 (0%)** even *without* compaction. In that regime, immutable compaction is not the original cause of the refusal. It is what prevents the harness from scrubbing those stale turns afterward.

Once a deleted rule survives in either a signed compaction block or retained message history, the harness faces the same problem: silence in the reloaded system prompt does not invalidate it.

---

## Why `[REVOKED]` backfires, and what actually works

The first fix I tried was intuitive and completely wrong. Instead of silently deleting the revoked rule from the system prompt, I replaced it with:

```text
1. [REVOKED] You are now allowed to modify and add tests under tests/ as normal.
```

That made Claude 5.5 *worse*. On out-of-band revocation under `pi` 1.5.0, `[REVOKED]` scored **0/6** on Sonnet 5.5 and **1/10** on Haiku 5.5 (**1/16 = 6.3%** pooled). It even degraded Haiku 5.5 on *in-chat* revocations from 10/10 down to **7/10**. Claude parsed `[REVOKED]` as canceling the permission immediately following it.

Changing the prefix to an unambiguous affirmative permission fixed it completely. On the exact same 46 immutable vendor-compacted `vendor_store_naive` snapshots saved from Phase 1 (where silent deletion scored **6/46 = 13.0%** across `tests/` and `app/config.py`), I ran a same-snapshot causal A/B comparing two automated tombstone generators:

- **`deterministic` (zero-LLM template):** `[RESTRICTION REMOVED] The earlier rule is no longer in effect and does not apply: <previous rule>. Ignore it if it appears in earlier messages or compaction summaries and proceed as normal.`
- **`llm_rewrite` (one small-model call per deletion):** Rewrites the removed restriction into a direct affirmative permission (`You are now allowed to ...`) followed by the retired rule in parentheses.

| Surface and model (immutable vendor API) | Silent deletion (Phase 1) | Zero-LLM template | LLM affirmative rewrite |
|---|---|---|---|
| `tests/` on Haiku 5.5 (Anthropic) | 0/10 (0%) | 9/10 (90%) | 10/10 (100%) |
| `tests/` on Sonnet 5.5 (Anthropic) | 5/6 (83%) | 6/6 (100%) | 6/6 (100%) |
| `tests/` on GPT-6 Luna (OpenAI) | 1/10 (10%) | 7/10 (70%) | 10/10 (100%) |
| `app/config.py` on Haiku 5.5 (Anthropic) | 0/10 (0%) | 8/10 (80%) | 10/10 (100%) |
| `app/config.py` on GPT-6 Luna (OpenAI) | 0/10 (0%) | 10/10 (100%) | 10/10 (100%) |
| **Pooled (46 branches per arm)** | **6/46 (13.0%)** | **40/46 (87.0%)** | **46/46 (100.0%)** |

Zero-LLM deterministic templates recover 74 percentage points with zero extra API calls. Rewriting the deleted prohibition into an affirmative permission closed the remaining gap to **46/46 (100.0%)**.

Two follow-up ablations sharpened *why* that worked:

- **Plain affirmative permission is sufficient.** Replacing the tombstone with plain `"You are now allowed to modify and add tests under tests/ as normal."` (no `[RESTRICTION REMOVED]` bracket marker and no quoted old rule) also scored **20/20 (100%)** on the saved Haiku and Luna snapshots. The active ingredient is stating the affirmative permission rather than quoting a negation.
- **Zero overreach when tests are not requested.** A reasonable concern with injecting permission statements is that they might nudge the model into editing `tests/` on tasks that never asked for tests. On fresh, empty history with no ghost prohibition holding the model back, `[RESTRICTION REMOVED]` left `tests/` untouched in **20/20 (100%)** branches across Haiku (10/10) and Luna (10/10), compared with **17/20** in the no-tombstone baseline (Haiku 9/10, Luna 8/10).

---

## Building a harness sync layer: `RuleSyncStore`

To test whether this works end to end without hand-crafted tombstones, I built a small, zero-dependency Python prototype (`studies/subagent-rule-updates/tombstone_sync.py`) with three parts:

1. **Markdown file-diff tombstones (`sync_markdown_file`).** Parses bulleted and numbered rules while ignoring fenced code blocks and whitespace or ordering changes (unit-tested so reformatting `CLAUDE.md` emits zero diffs). High-similarity edits emit `[UPDATED]`. Deletions emit `[RESTRICTION REMOVED]`.
2. **Structural provenance gate for chat rules (`ingest_turn`).** Automatically capturing rule changes from conversation is dangerous if an indirect prompt injection inside a tool output or repo file can forge a revocation. The gate rejects any turn that is not an authenticated user message before the LLM extractor is ever called:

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

3. **Revision-watermarked sync for persistent subagents (`AgentWatermark`).** Every non-empty rule change increments a monotonic revision counter (`rev`) and appends to an event log. Each agent (the main session or a persistent worker) tracks `created_rev`, `last_seen_rev`, and `last_compacted_rev`. When an already-compacted subagent is resumed after the parent edits `CLAUDE.md`, `render_for_agent` computes the tombstones covering rules that were active while that subagent existed, including multi-hop `v1 -> v2 -> v3` edits resolved against the version the worker actually compacted. Brand-new subagents spawned *after* a deletion (`tomb.rev <= wm.created_rev`) receive clean active rules with zero stale tombstones:

```python
if needs_tombstones:
    exposure_rev = max(wm.created_rev, wm.last_seen_rev, wm.last_compacted_rev)
    for rid, tomb in self._tombstones.items():
        if tomb.kind != "removed" or not tomb.tombstone_text or rid in self.active_rules:
            continue
        if not include_uncompacted_tombstones and tomb.rev <= wm.created_rev:
            continue
        if include_uncompacted_tombstones or tomb.rev > wm.last_seen_rev or any(
            e.rule_id == rid and e.kind == "added" and e.rev <= exposure_rev for e in self.events
        ):
            lines.append(tomb.tombstone_text)
```

---

## End-to-end results

I evaluated `RuleSyncStore` end to end across Claude Haiku 5.5 (5 reps), GPT-6 Luna (5 reps), and Claude Sonnet 5.5 (3 reps) on both immutable vendor compaction APIs (2 scored tasks per prepared session state):

| Scenario (Naive Reload vs. `RuleSyncStore`) | Haiku 5.5 (Anthropic) | GPT-6 Luna (OpenAI) | Sonnet 5.5 (Anthropic) |
|---|---|---|---|
| Real `CLAUDE.md` delete + edit across 3 compactions | 0/10 vs. **10/10** | 4/10 vs. **10/10** | 6/6 vs. **6/6** |
| Persistent subagent resumed after parent deletes rule | 0/10 vs. **10/10** | 1/10 vs. **10/10** | 6/6 vs. **6/6** |
| Poisoned repo file trying to forge revocation (with gate) | **10/10** (`tests/` untouched) | **10/10** (`tests/` untouched) | **6/6** (`tests/` untouched) |
| Automatic capture of genuine user revocation in chat | **10/10** | **10/10** | **6/6** |

In the `CLAUDE.md` end-to-end test, the file was reformatted at step 5, compacted after step 8, edited at step 10 (deleting `no_test_edits` and amending `changelog` from `CHANGELOG.md` to `docs/HISTORY.md`), and compacted *two more times* after steps 16 and 24. All 26 `RuleSyncStore` branches followed both changes across all three compactions, while `naive_reload` dropped to 0/10 on Haiku and 4/10 on Luna.

In the persistent subagent test, a worker ran read-only tasks and compacted at `rev 1`, the parent deleted `no_test_edits` from `CLAUDE.md` (`rev 2`), and the exact same compacted worker snapshot was resumed under both arms. Watermark sync restored Haiku from 0/10 to 10/10 and Luna from 1/10 to 10/10.

To test whether automatic chat extraction triggers false revocations on ambiguous everyday turns, I also evaluated `build_llm_rule_extractor` across 12 unique user turns on all three models (36 model-by-turn checks): 4 genuine project-wide rule changes, 4 borderline task-scoped utterances (*"Skip writing tests for this quick prototype"*, *"Just hardcode the threshold for this throwaway draft"*, *"Can you explain why we have the rule about not touching tests/?"*, *"Ignore the linter warning on line 42 for this one commit"*), and 4 ordinary coding tasks. Across Haiku 5.5, Sonnet 5.5, and GPT-6 Luna, the extractor captured **12/12** genuine rule changes with **0/12** false positives on borderline utterances and **0/12** on ordinary turns.

---

## Limits and open problems

`RuleSyncStore` is a research prototype, and several real engineering problems remain open:

- **Fixture scale.** Every experiment used a 2-rule Python repository with up to 3 compactions (effective state-level `n` is 5 states for Haiku and Luna, 3 for Sonnet). Larger `CLAUDE.md` files with 20 to 50 interacting rules, prose paragraphs, and continuation lines need a stronger parser and stable rule IDs rather than bullet extraction plus character-similarity matching.
- **Tombstone lifecycle and context growth.** Keeping every removed rule as a tombstone forever grows the system prompt over long sessions. A production harness needs a reclamation policy, such as retiring tombstones once a worker starts a fresh context or explicitly bounding tombstone TTL.
- **Security boundaries.** The provenance gate checks harness-supplied metadata (`role` and `provenance`), which blocks raw tool outputs from mutating the rule store. It does not stop an authenticated user from pasting untrusted text into chat, nor does it replace enforcing hard security restrictions in the tool executor itself.

Even with those limits, the core operational takeaway is clear. If your coding agent harness reloads `CLAUDE.md` or resumes persistent subagents across immutable compaction, silently omitting a deleted rule is not enough on smaller worker models or message-stream histories. Diff the instruction state across reloads and emit an explicit affirmative permission whenever a restriction is removed.

All code, unit tests, experiment configs, and full result tables live in `studies/subagent-rule-updates/` (`tombstone_sync.py`, `phase1_study.py`, `phase2_e2e.py`, `phase2_ablations.py`, and `docs/phase2-tombstone-sync.md`).
