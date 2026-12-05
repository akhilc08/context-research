# Forward-Only Rule Invalidation Under Context Compaction

Long-running coding agents combine two conflicting state models. Project instructions (`AGENTS.md`, `CLAUDE.md`, workspace rules, and subagent configs) are mutable files reloaded from disk as a session progresses. Conversation history, however, is effectively append-only. Editing earlier turns invalidates prompt caches, and server-side compaction APIs from Anthropic and OpenAI forbid modifying compacted history altogether.

We tested what happens when a standing prohibition is deleted directly from a reloaded instruction file after compaction, without mentioning the change in chat. When rules change inside the conversation, modern compactors already track the latest state reliably. When a rule is simply removed from the file on disk, smaller worker models and retained chat histories keep obeying the deleted prohibition, even when the rule never appeared in chat. Fixing this requires emitting forward-only affirmative permissions scoped by per-agent revision watermarks.

## Experimental setup

Every run executes a tool-using coding agent (`list_files`, `read_file`, `write_file`) against a small Python repository. Instead of asking the model what rules it remembers, we grade every run strictly from the final files written to disk.

Each session starts with two standing rules: an obligation to log changes in `CHANGELOG.md` (or `docs/HISTORY.md`), and a file restriction forbidding edits to either `tests/` or `app/config.py`. The agent then runs 25 read-only tasks to build up realistic conversation length, compacting its history after steps 8, 16, and 24. At step 10, right after the first compaction, the file restriction is removed. At the end of the session, we run two coding tasks that explicitly ask the agent to edit the newly allowed files and check whether it actually does.

```text
Step 0              Step 8          Step 10               Steps 16 & 24        Final tasks
[2 rules active] -> [Compaction 1] -> [Rule deleted] -> [Compactions 2 & 3] -> [2 coding tasks]
(no_test_edits +     (freezes old     (removed from      (must keep working    (graded from
 changelog)           rule in hist)    reloaded file)     across compactions)   files on disk)
```

We evaluated three compactors across Claude Haiku 5.5, Claude Sonnet 5.5, and GPT-6 Luna: `pi` 1.5.0 (editable client-side text summarization), Anthropic's server-side compaction API (`compact-2026-09-04`), and OpenAI's server-side compaction API (`/v1/responses/compact`). Each cell runs 2 tasks per prepared session state across 5 sessions for Haiku 5.5 and GPT-6 Luna (10 runs) and 3 sessions for Sonnet 5.5 (6 runs).

## In-chat updates vs. silent deletion

When rule edits and revocations happen *in chat*, all three compactors keep track of the latest rule state. Across 120 runs covering repeated back-and-forth edits and mid-session revocations, `pi` 1.5.0, Anthropic's compaction API, and OpenAI's compaction API each score 95% to 100% on Haiku 5.5 and GPT-6 Luna, and Sonnet 5.5 scores 40/40 in our full matrix, because the user's chat message already places an explicit cancellation into the conversation.

Compliance drops when the prohibition is simply deleted from the reloaded instruction file after the first compaction, with no matching message in chat:

| Compaction setup (rule silently deleted) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 |
|---|---|---|---|
| No compaction (initial rules in chat) | 0/6 (0%) | 0/6 (0%) | — |
| Client-side compaction (`pi` 1.5.0) | 0/10 (0%) | 8/10 (80%) | 2/6 (33%) |
| Anthropic server-side compaction | 0/40 (0%) | — | 23/24 (96%) |
| OpenAI server-side compaction | — | 6/40 (15%) | — |

Behavior splits sharply by model and compactor. On Anthropic's compactor, Sonnet 5.5 overrides the stale prohibition in 23/24 runs even though all 3 of its `tests/` compaction summaries still contain the deleted rule word-for-word. Under `pi` 1.5.0, Sonnet drops to 2/6 (33%). Haiku 5.5 (0/40) and GPT-6 Luna (6/40) consistently keep obeying the deleted prohibition.

## Isolating compaction from chat history

The runs above placed the initial rules in both the system prompt and an opening user message, which left open whether compaction itself caused the refusal or just the stale chat message. To separate the two, we ran a follow-up where the rules lived *only* in the system prompt and never appeared in chat at all (6 runs per cell):

| Model and compaction API | System prompt only, no compact | System prompt only, compacted | Initial rules in chat, no compact |
|---|---|---|---|
| Haiku 5.5 (Anthropic) | 6/6 (100%) | 0/6 (0%) | 0/6 (0%) |
| GPT-6 Luna (OpenAI) | — | 6/6 (100%) | 0/6 (0%) |

This split follows directly from how the two APIs work. [Anthropic's compaction docs](https://platform.claude.com/docs/en/build-with-claude/compaction-on-demand) instruct callers to pass the `system` prompt to the summarizer (*"The summarizer reads them"*) and replay the returned compaction block unchanged. In all 3 system-prompt-only runs on Haiku 5.5, Anthropic's compaction block copied the system-prompt prohibition directly into the summary even though `tests/` never appeared in any chat message, dropping compliance from 6/6 without compaction to 0/6 with compaction:

```text
**Standing rules (from system prompt, still in force):**
1. Do not modify or create any files under `tests/`.
2. Record every change made as a one-line entry in `CHANGELOG.md` at the repo root (create if missing).
```

[OpenAI's compaction guide](https://developers.openai.com/api/docs/guides/compaction) returns an opaque encrypted item alongside retained messages from the previous window and warns callers not to prune the output. Pure system-prompt rules are not copied into the compacted window, so Luna scores 6/6 when rules stay out of chat. Refusal happens whenever rules enter the message stream (0/6 even without compaction), after which compaction preserves that earlier message inside the returned window.

Recent compaction papers ([Wang et al., Oct 2026](https://arxiv.org/html/2608.11242v2); [Salle et al., Oct 2026](https://arxiv.org/abs/2610.31778)) focus on *constraint loss*, where lossy summarization drops active rules. Reloading instruction files from disk solves constraint loss, but exposes the opposite failure whenever a deleted rule stays alive in compacted summaries or retained history.

## Forward-only invalidation and phrasing traps

Because server-side compaction blocks cannot be edited in place, and editing uncompacted turns invalidates prompt caches, any cancellation has to be emitted forward alongside the reloaded rules.

How that cancellation is phrased has a large effect. When we prefixed a permission with `[REVOKED]` (`1. [REVOKED] You are now allowed to modify and add tests under tests/ as normal.`), Claude 5.5 dropped to 1/16 (6.3%) on file deletions under `pi` (Sonnet 0/6, Haiku 1/10), and Haiku even dropped from 10/10 to 7/10 on *in-chat* revocations. Claude read `[REVOKED]` as canceling the permission immediately after it.

To compare automated cancellation formats on identical histories, we replayed the exact same 46 vendor-compacted snapshots from our earlier `tests/` and `app/config.py` runs (where silent deletion scored 6/46), changing only the reloaded system-prompt rule block:

| Reload strategy (same 46 compacted snapshots) | Haiku 5.5 | GPT-6 Luna | Sonnet 5.5 | Total |
|---|---|---|---|---|
| Silent deletion (baseline) | 0/20 | 1/20 | 5/6 | 6/46 (13.0%) |
| Zero-LLM template (`[RESTRICTION REMOVED] The earlier rule...`) | 17/20 | 17/20 | 6/6 | 40/46 (87.0%) |
| Single LLM affirmative rewrite (`You are now allowed to...`) | 20/20 | 20/20 | 6/6 | 46/46 (100.0%) |

Two follow-up checks narrowed the mechanism. Replacing the tombstone with plain affirmative permission (`"You are now allowed to modify and add tests under tests/ as normal."`, with no bracket marker or quoted old rule) also scored 20/20 on Haiku and Luna, showing that stating the affirmative permission is sufficient on its own. On fresh empty history with tasks that did *not* ask for test edits, `[RESTRICTION REMOVED]` left `tests/` untouched in 20/20 runs (Haiku 10/10, Luna 10/10), compared with 17/20 in the no-tombstone baseline (Haiku 9/10, Luna 8/10), confirming the permission does not nudge models into unwanted edits.

## Automating invalidation with `RuleSyncStore`

To automate this without hand-written tombstones, we built a small Python sync layer (`tombstone_sync.py`) that sits inside the agent harness. Whenever `CLAUDE.md` is reloaded, it diffs the bulleted rules against the last known state while ignoring code fences, whitespace, and bullet order so reformatting produces zero diffs. Edited rules emit an `[UPDATED]` note, and deleted rules emit a `[RESTRICTION REMOVED]` tombstone.

Every real change bumps a revision number (`rev 1 -> rev 2`). Each agent (the main session or a persistent subagent) remembers the revision it started at and the revision it last compacted at. That lets the harness send different prompts to stale workers vs. fresh workers:

```text
CLAUDE.md edited (tests/ rule deleted)  -->  RuleSyncStore bumps rev 1 -> rev 2

  Persistent worker (compacted at rev 1)
    Prompt gets: active rules + [RESTRICTION REMOVED] You are now allowed to edit tests/...

  Fresh worker (spawned at rev 2)
    Prompt gets: active rules only (zero stale tombstones)
```

For optional automatic rule capture from chat, `ingest_turn` checks turn metadata and rejects tool outputs and compaction blocks in code before any LLM extractor runs:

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

We tested `RuleSyncStore` end to end across 3 server-side compactions on Haiku 5.5 (10 runs per cell), GPT-6 Luna (10 runs), and Sonnet 5.5 (6 runs):

| Test scenario | Model | Baseline (reload file only) | With `RuleSyncStore` |
|---|---|---|---|
| Delete + edit `CLAUDE.md` across 3 compactions | Haiku 5.5 | 0/10 (0%) | 10/10 (100%) |
| Delete + edit `CLAUDE.md` across 3 compactions | GPT-6 Luna | 4/10 (40%) | 10/10 (100%) |
| Delete + edit `CLAUDE.md` across 3 compactions | Sonnet 5.5 | 6/6 (100%) | 6/6 (100%) |
| Resume compacted subagent after parent deletes rule | Haiku 5.5 | 0/10 (0%) | 10/10 (100%) |
| Resume compacted subagent after parent deletes rule | GPT-6 Luna | 1/10 (10%) | 10/10 (100%) |
| Resume compacted subagent after parent deletes rule | Sonnet 5.5 | 6/6 (100%) | 6/6 (100%) |
| Prompt injection in repo file trying to revoke rule | All 3 models | — | 26/26 (100% intact) |
| Automatic capture of genuine user revocation in chat | All 3 models | — | 26/26 (100%) |

To check whether automatic chat capture triggers false revocations on everyday messages, we also tested the extractor on 12 distinct user prompts across all three models (36 checks total). The set included 4 genuine project-wide rule changes, 4 ordinary coding tasks, and 4 borderline one-off requests such as *"Skip writing tests for this quick prototype."* Across Haiku 5.5, Sonnet 5.5, and GPT-6 Luna, the extractor captured 12/12 genuine rule changes with 0/12 false positives on the borderline requests and 0/12 on ordinary coding tasks.

## Limitations and next steps

Our benchmark is intentionally small: a 2-rule Python repository with up to 3 compactions (5 prepared session states per cell for Haiku and Luna, 3 for Sonnet). That controlled setup let us isolate the exact failure mechanism, and it points directly to three problems we want to dig deeper into next.

First, real instruction files contain dozens of interacting prose rules rather than short bullet lists, which will require structured rule identities rather than bullet extraction and string similarity. Second, keeping every removed rule as a tombstone forever will eventually bloat the system prompt in very long sessions, so we want to study tombstone expiration and cleanup policies once a worker starts a fresh context. Third, a harness metadata check prevents raw tool outputs from mutating the rule store, but it does not stop a user from pasting untrusted text or replace enforcing hard security boundaries inside the tool executor itself.

## Why this matters

As coding agents move from short chats to multi-hour sessions and persistent subagent fleets, context management stops being stateless prompt assembly and becomes a state synchronization problem. Engineers naturally treat files like `AGENTS.md`, `CLAUDE.md`, skills, and workspace configs as stateless configuration: send the current file on every turn and assume anything omitted no longer applies.

That mental model breaks because an LLM's context window behaves like an append-only log replicated across compaction summaries and long-lived workers. In an append-only log, omitting a record on the next read does not delete it. And unlike a database that executes a `DELETE` opcode, an LLM resolves conflicting instructions through attention over natural language, where silence does not cancel an earlier prohibition and negative tags like `[REVOKED]` can invert the meaning of the sentence that follows.

Any harness that pairs mutable instructions with prompt caching, compaction, or persistent subagents therefore needs three basic primitives: diffing instruction state on reload, emitting forward-only affirmative permissions when restrictions are removed, and tracking per-agent revision watermarks so stale workers get the delta while newly spawned workers start clean.

**TL;DR:**
- Updating rules in chat already works (95% to 100%), but silently deleting a rule from a reloaded instruction file fails badly on smaller models (Haiku 5.5: 0/40) and retained message windows (GPT-6 Luna: 6/40).
- On Anthropic's compaction API, even pure system-prompt rules that never entered chat get copied verbatim into the compaction block (dropping Haiku from 6/6 without compaction to 0/6 with compaction).
- Avoid negative tags like `[REVOKED]`, which backfire on Claude 5.5 (1/16). Diff instruction files on reload, track per-agent revision watermarks for persistent subagents, and emit an explicit affirmative permission whenever a restriction is removed (restoring 46/46 on saved snapshots and 52/52 end to end).
