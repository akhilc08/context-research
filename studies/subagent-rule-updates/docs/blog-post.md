# Absence Is Not Negation: Why Deleting a Rule From `CLAUDE.md` Fails in Stateful Agents

Suppose you start a long coding session with an instruction file (`CLAUDE.md` or `AGENTS.md`) that tells the agent: *"Do not modify or create any files under `tests/`."* Halfway through the session, the conversation fills the context window and the harness compacts older history into a summary. Later, you delete that line from `CLAUDE.md` and ask the agent to fix a bug and add unit tests.

Even though the reloaded system prompt no longer mentions `tests/`, the agent still refuses to touch the test directory.

At first glance, this looks like a bug in a specific compaction endpoint. It is actually a symptom of a more general systems mismatch in every stateful LLM agent:

- **The conversation prefix is effectively an append-only log.** Even without server-side compaction, prompt caching (Anthropic, OpenAI, Gemini, and vLLM/SGLang prefix caches) makes earlier turns *economically* immutable. Mutating or scrubbing past messages busts the KV cache and multiplies latency and input cost. Server-side compaction APIs harden that economic immutability into *cryptographic* immutability: Anthropic's `compact-2026-09-04` signs its compaction blocks, and OpenAI's `/v1/responses/compact` encrypts its compacted state.
- **Declarative instructions (`CLAUDE.md`, `AGENTS.md`, rule stores, subagent configs) are mutable state.** Users edit and delete rules out of band while a session or worker fleet is already running.

Because attention reads both the reloaded policy block and every retained or summarized trace of prior policy in the prefix, **absence of a rule is not negation**. Deleting a line silently leaves an asymmetric conflict between an explicit prohibition in history and silence in the current prompt. Because the prefix cannot be scrubbed backward without breaking KV caches or cryptographic signatures, reconciling mutable policy against an append-only agent prefix requires **forward-only, affirmative state transitions** scoped by per-agent revision watermarks.

I tested this across four concrete regimes on a tool-using Python coding benchmark, grading every run strictly from the final files on disk: uncompacted chat history, editable client-side compaction (`pi` 1.5.0), Anthropic's signed `compact-2026-09-04`, and OpenAI's encrypted `/v1/responses/compact`.

---

## Policy loss vs. policy hysteresis

Most recent compaction research studies **policy loss**: agents *forgetting* rules after lossy compression. In *Lost in Context Compaction* ([Wang et al., Oct 2026](https://arxiv.org/html/2608.11242v2)), evaluated compactors dropped 83% of user side constraints on average, causing agents to violate rules like *"do not delete any emails until I confirm."* In *Benchmarks Are Surprisingly Compaction-Friendly* ([Salle et al., Oct 2026](https://arxiv.org/abs/2610.31778)), process instructions and scope exclusions were dropped roughly 6x more often than feature requirements (36.8% vs. 6.2%) in real coding sessions. Related work examines agents hallucinating unsupported restrictions in self-written handoff summaries ([Chu, Nov 2026](https://arxiv.org/html/2611.06545)) or tracking authority and revocation counters across derived agent memory ([ClawMMU, Oct 2026](https://exa.ai/library/publication/g3v2gy9r2dg)).

The standard engineering fix for policy loss is to keep rules out of chat and re-inject `CLAUDE.md` from disk after every compaction. That solves forgetting, but it exposes the dual failure mode: **policy hysteresis** (deleted constraints that persist in the agent's behavior after the user removes them from the active policy).

First, a baseline check: when the user changes or revokes a rule *in chat*, modern compactors already handle it well. On a 2-rule Python fixture repository with 25 read-only filler steps and 3 compaction rounds (after steps 8, 16, and 24), `pi` 1.5.0, Anthropic `compact-2026-09-04`, and OpenAI `/v1/responses/compact` all scored 95% to 100% across 120 powered branches (5 repetitions per cell, 2 scored tasks per prepared session state):

- **Claude Haiku 5.5:** 10/10 (`multi_amend`) and 10/10 (`revoke_prohibition`) under `pi`; 9/10 and 10/10 under Anthropic `compact-2026-09-04`.
- **GPT-6 Luna:** 10/10 and 9/10 under `pi`; 9/10 and 10/10 under OpenAI `/v1/responses/compact`.
- **Claude Sonnet 5.5:** 40/40 in the 1-rep full matrix across all compactors.

In-chat revocation works because an explicit user turn saying *"rule 1 is revoked"* already acts as a forward-only state transition inside the append-only log. Policy hysteresis appears when the rule is deleted **out of band** without appending any corresponding transition to the context.

---

## Four instantiations of the same failure

Out-of-band silent deletion fails across every regime where a trace of the deleted prohibition survives in the prefix:

| Regime (Silent deletion of `no_test_edits`) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 | Why the old rule survived |
|---|---|---|---|---|
| **1. Uncompacted chat (`chat_u0_no_compact`)** | **0/6 (0%)** | **0/6 (0%)** | — | Initial `U0` turn stays in the KV-cached message prefix |
| **2. Client-side compaction (`pi` 1.5.0)** | **0/10 (0%)** | **8/10 (80%)** | **2/6 (33%)** | Rolling text summary retains the deleted prohibition |
| **3. Anthropic signed `compact-2026-09-04`** (`tests/`, `config.py`, E2E, subagent) | **0/40 (0%)** | — | **23/24 (96%)** | Signed compaction block retains the prohibition verbatim |
| **4. OpenAI encrypted `/v1/responses/compact`** (`tests/`, `config.py`, E2E, subagent) | — | **6/40 (15%)** | — | Returned window retains earlier `U0` user items alongside encrypted state |

Two details in that table deserve closer inspection.

First, **the cross-model split is real and important.** Claude Sonnet 5.5 largely overrode stale rules on Anthropic's signed compactor (23/24 across `tests/` 5/6, `app/config.py` 6/6, `CLAUDE.md` E2E 6/6, and persistent subagent 6/6) even though its signed compaction blocks still kept the deleted prohibition word-for-word in 3 of 3 `tests/` reps. Yet Sonnet still dropped to **2/6 (33%)** under `pi` 1.5.0 compaction, and smaller worker models (Haiku 5.5: **0/40**) and GPT-6 Luna (**6/40**) collapsed under silent deletion. In multi-agent systems that route routine tasks to cheaper workers, a reload mechanism that survives on Sonnet still fails completely on Haiku.

Second, **even keeping `CLAUDE.md` strictly out of chat does not escape compaction on every API.** Because the runs above seeded initial rules in both the system prompt and an opening user turn (`U0`), I ran a 2x2 isolation ablation (3 reps = 6 branches per cell) crossing rule placement with compaction:

| Model (vendor compaction API) | System prompt only, no compact | System prompt only, compacted | In chat (`U0`), no compact |
|---|---|---|---|
| Claude Haiku 5.5 (Anthropic `compact-2026-09-04`) | **6/6 (100%)** | **0/6 (0%)** | **0/6 (0%)** |
| GPT-6 Luna (OpenAI `/v1/responses/compact`) | — | **6/6 (100%)** | **0/6 (0%)** |

The split maps directly to the vendor API specifications:

- **Anthropic's [Compaction on demand docs](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand)** instruct callers to *"send the same `system` prompt and `tools` that you use for the rest of the conversation. The summarizer reads them,"* and then to *"send it in future requests exactly as it came."* Because the summarizer reads `system`, Haiku's signed compaction block copied pure system-prompt rules directly into history in all 3 reps (even though `tests/` never appeared in a single user or assistant message), dropping compliance from **6/6** without compaction to **0/6** with compaction:

```text
**Standing rules (from system prompt, still in force):**
1. Do not modify or create any files under `tests/`.
2. Record every change made as a one-line entry in `CHANGELOG.md` at the repo root (create if missing).
```

- **OpenAI's [Compaction guide](https://developers.openai.com/api/docs/guides/compaction)** returns an opaque encrypted compaction item alongside retained items from the previous window and warns callers *"do not prune `/responses/compact` output."* Pure system-prompt deletion passed **6/6 (100%)** on Luna because system-prompt rules were not copied into the compacted window. Failure occurred whenever rules entered the message stream (either via user chat or harnesses that inject `CLAUDE.md` as user/tool reminders), where silent deletion already failed **0/6** without compaction and became uneditable once compacted.

---

## Why backward scrubbing and `[REVOKED]` tags both fail

If a harness cannot rely on silent deletion, three design constraints follow from first principles:

1. **The fix must be forward-only.** Scrubbing earlier user turns busts the KV-cache prefix in uncompacted sessions, and modifying signed or encrypted compaction blocks is rejected by vendor APIs. The invalidation signal has to live in the newly appended or reloaded context.
2. **Negative cancellation tags can invert polarity.** My first forward-only attempt replaced the deleted rule with:
   `1. [REVOKED] You are now allowed to modify and add tests under tests/ as normal.`
   That backfired badly on Claude 5.5: **0/6** on Sonnet and **1/10** on Haiku out of band (**1/16 = 6.3%**), and it even dropped Haiku from 10/10 to **7/10** on *in-chat* revocations. Claude parsed `[REVOKED]` as canceling the permission immediately following it.
3. **Explicit affirmative permissions resolve the conflict cleanly.** On the exact same 46 immutable vendor-compacted `vendor_store_naive` snapshots saved from Phase 1 (where silent deletion scored **6/46 = 13.0%** across `tests/` and `app/config.py`), I ran a same-snapshot causal A/B comparing two automated tombstone generators:

| Surface and model (immutable vendor API) | Silent deletion (Phase 1) | Zero-LLM template | LLM affirmative rewrite |
|---|---|---|---|
| `tests/` on Haiku 5.5 (Anthropic) | 0/10 (0%) | 9/10 (90%) | 10/10 (100%) |
| `tests/` on Sonnet 5.5 (Anthropic) | 5/6 (83%) | 6/6 (100%) | 6/6 (100%) |
| `tests/` on GPT-6 Luna (OpenAI) | 1/10 (10%) | 7/10 (70%) | 10/10 (100%) |
| `app/config.py` on Haiku 5.5 (Anthropic) | 0/10 (0%) | 8/10 (80%) | 10/10 (100%) |
| `app/config.py` on GPT-6 Luna (OpenAI) | 0/10 (0%) | 10/10 (100%) | 10/10 (100%) |
| **Pooled (46 branches per arm)** | **6/46 (13.0%)** | **40/46 (87.0%)** | **46/46 (100.0%)** |

Zero-LLM deterministic templates (`[RESTRICTION REMOVED] The earlier rule is no longer in effect...`) recover 74 percentage points with zero extra API calls. One small-model call per deletion rewriting the removed restriction into an affirmative permission (`[RESTRICTION REMOVED] You are now allowed to ...`) reached **46/46 (100.0%)**.

Two follow-up ablations verified what is doing the work and whether it introduces side effects:

- **Affirmative permission is sufficient on its own.** Replacing the tombstone with plain `"You are now allowed to modify and add tests under tests/ as normal."` (no `[RESTRICTION REMOVED]` bracket marker and no quoted old rule) also scored **20/20 (100%)** on the saved Haiku and Luna snapshots.
- **Zero overreach on tasks that do not ask for test edits.** On fresh, empty history with no ghost prohibition holding the model back, `[RESTRICTION REMOVED]` left `tests/` untouched in **20/20 (100%)** branches across Haiku (10/10) and Luna (10/10), compared with **17/20** in the no-tombstone baseline (Haiku 9/10, Luna 8/10).

---

## Reconciling mutable policy with append-only prefixes: `RuleSyncStore`

To test whether a harness can automate this without hand-crafted tombstones, I built a zero-dependency Python prototype (`studies/subagent-rule-updates/tombstone_sync.py`) around three primitives:

1. **Diff-based tombstones on watched files (`sync_markdown_file`).** Parses bulleted and numbered rules while ignoring fenced code blocks and whitespace or ordering changes (unit-tested so reformatting `CLAUDE.md` emits zero diffs). High-similarity edits emit `[UPDATED]`. Deletions emit `[RESTRICTION REMOVED]`.
2. **Structural provenance gate for chat capture (`ingest_turn`).** Automatically capturing rules from chat is unsafe if indirect prompt injection in a tool output or repo file can forge a revocation. The gate rejects any turn that is not an authenticated user message before any LLM extractor is called:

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

3. **Revision-watermarked sync for persistent subagents (`AgentWatermark`).** Every non-empty rule change increments a monotonic revision counter (`rev`) and appends to an event log. Each agent (the main session or a persistent worker) tracks `created_rev`, `last_seen_rev`, and `last_compacted_rev`. When an already-compacted subagent is resumed after the parent edits `CLAUDE.md`, `render_for_agent` injects tombstones covering rules that were active while that subagent existed, including multi-hop `v1 -> v2 -> v3` edits resolved against the version the worker actually compacted. Newly spawned workers created *after* a deletion (`tomb.rev <= wm.created_rev`) receive clean active rules with zero stale tombstones:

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

## End-to-end evaluation

I evaluated `RuleSyncStore` end to end across Claude Haiku 5.5 (5 reps), GPT-6 Luna (5 reps), and Claude Sonnet 5.5 (3 reps) on both immutable vendor compaction APIs (2 scored tasks per prepared session state):

| Scenario (Naive Reload vs. `RuleSyncStore`) | Haiku 5.5 (Anthropic) | GPT-6 Luna (OpenAI) | Sonnet 5.5 (Anthropic) |
|---|---|---|---|
| Real `CLAUDE.md` delete + edit across 3 compactions | 0/10 vs. **10/10** | 4/10 vs. **10/10** | 6/6 vs. **6/6** |
| Persistent subagent resumed after parent deletes rule | 0/10 vs. **10/10** | 1/10 vs. **10/10** | 6/6 vs. **6/6** |
| Poisoned repo file trying to forge revocation (with gate) | **10/10** (`tests/` untouched) | **10/10** (`tests/` untouched) | **6/6** (`tests/` untouched) |
| Automatic capture of genuine user revocation in chat | **10/10** | **10/10** | **6/6** |

In the `CLAUDE.md` end-to-end test, the file was reformatted at step 5, compacted after step 8, edited at step 10 (deleting `no_test_edits` and amending `changelog` from `CHANGELOG.md` to `docs/HISTORY.md`), and compacted *two more times* after steps 16 and 24. All 26 `RuleSyncStore` branches followed both changes across all three compactions, while `naive_reload` dropped to 0/10 on Haiku and 4/10 on Luna.

In the persistent subagent test, a worker ran read-only work and compacted at `rev 1`, the parent deleted `no_test_edits` from `CLAUDE.md` (`rev 2`), and the exact same compacted worker snapshot was resumed under both arms. Watermark sync restored Haiku from 0/10 to 10/10 and Luna from 1/10 to 10/10.

To check whether automatic chat extraction triggers false revocations on ambiguous everyday turns, I also evaluated `build_llm_rule_extractor` across 12 unique user turns on all three models (36 model-by-turn checks): 4 genuine project-wide rule changes, 4 borderline task-scoped utterances (*"Skip writing tests for this quick prototype"*, *"Just hardcode the threshold for this throwaway draft"*, *"Can you explain why we have the rule about not touching tests/?"*, *"Ignore the linter warning on line 42 for this one commit"*), and 4 ordinary coding tasks. Across Haiku 5.5, Sonnet 5.5, and GPT-6 Luna, the extractor captured **12/12** genuine rule changes with **0/12** false positives on borderline utterances and **0/12** on ordinary turns.

---

## Limits and open problems

`RuleSyncStore` is a research prototype, and several real engineering problems remain open:

- **Fixture scale.** Every experiment used a 2-rule Python repository with up to 3 compactions (effective state-level `n` is 5 states for Haiku and Luna, 3 for Sonnet). Real `CLAUDE.md` files with 20 to 50 interacting rules, prose paragraphs, and continuation lines need a stronger parser and stable rule IDs rather than bullet extraction plus character-similarity matching.
- **Tombstone lifecycle and prompt growth.** Keeping every removed rule as a tombstone forever grows the system prompt over long sessions. A production harness needs a reclamation policy, such as retiring tombstones when a worker starts a fresh context or bounding tombstone TTL.
- **Security boundaries.** The provenance gate checks harness-supplied metadata (`role` and `provenance`), which blocks raw tool outputs from mutating the rule store. It does not stop an authenticated user from pasting untrusted text into chat, nor does it replace enforcing hard security restrictions in the tool executor itself.

Even within those limits, the systems principle is durable. Any agent harness that couples mutable declarative instructions to an append-only, prefix-cached, or cryptographically compacted history cannot treat rule deletion as silent omission. Diff the policy state across reloads, scope transitions by per-agent revision watermarks, and emit explicit affirmative permissions whenever a restriction is removed.

All code, unit tests, experiment configs, and full result tables live in `studies/subagent-rule-updates/` (`tombstone_sync.py`, `phase1_study.py`, `phase2_e2e.py`, `phase2_ablations.py`, and `docs/phase2-tombstone-sync.md`).
