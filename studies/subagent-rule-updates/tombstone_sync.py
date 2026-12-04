from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol

DEFAULT_HEADER = "[Current project rules from the user, kept up to date by the harness]"
DEFAULT_FOOTER = "[/Current project rules]"
TRUSTED_ROLES = frozenset({"user"})
TRUSTED_PROVENANCE = "authenticated_user"

_BULLET_RE = re.compile(r"^\s*(?:[-*+]|(?:\d+[.)]))\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*\S)\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_WHITESPACE_RE = re.compile(r"\s+")


class TombstoneGenerator(Protocol):
    def __call__(self, kind: str, previous_text: str, new_text: str | None = None) -> str: ...


@dataclass(frozen=True)
class RuleItem:
    rule_id: str
    text: str
    source: str
    rev_added: int
    rev_updated: int
    section: str = ""


@dataclass(frozen=True)
class RuleDiffEvent:
    rev: int
    kind: str
    rule_id: str
    source: str
    previous_text: str | None
    new_text: str | None
    tombstone_text: str | None


@dataclass
class AgentWatermark:
    agent_id: str
    created_rev: int
    last_seen_rev: int
    last_compacted_rev: int
    compaction_count: int = 0


def normalize_rule_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip())


def _rule_fingerprint(source: str, text: str) -> str:
    digest = hashlib.sha256(f"{source}\0{normalize_rule_text(text).lower()}".encode("utf-8")).hexdigest()
    return f"{source}:{digest[:12]}"


def deterministic_tombstone(kind: str, previous_text: str, new_text: str | None = None) -> str:
    prev = normalize_rule_text(previous_text)
    if kind == "removed":
        return (
            f"[RESTRICTION REMOVED] The earlier rule is no longer in effect and does not apply: "
            f"{prev} Ignore it if it appears in earlier messages or compaction summaries and proceed as normal."
        )
    if kind == "updated":
        return f"[UPDATED] {normalize_rule_text(new_text or '')} (Replaces earlier rule, which is no longer in effect: {prev})"
    raise ValueError(f"Unsupported tombstone kind: {kind}")


def build_llm_tombstone_rewriter(
    call_llm: Callable[[str, str], str],
    fallback: TombstoneGenerator = deterministic_tombstone,
) -> TombstoneGenerator:
    system = (
        "You convert a removed coding-agent restriction into a short, unambiguous permission statement. "
        "Return a single plain sentence starting with 'You are now allowed to' or 'You no longer need to'. "
        "Do not use words like REVOKED or CANCELED at the start. Output only the single sentence."
    )

    def _generate(kind: str, previous_text: str, new_text: str | None = None) -> str:
        prev = normalize_rule_text(previous_text)
        if kind == "updated":
            return fallback(kind, prev, new_text)
        if kind != "removed":
            raise ValueError(f"Unsupported tombstone kind: {kind}")
        try:
            rewritten = normalize_rule_text(call_llm(system, f"Earlier rule that was removed:\n{prev}\n\nWrite the single affirmative permission sentence:"))
        except Exception:
            return fallback(kind, prev, new_text)
        if not rewritten or rewritten.upper().startswith(("[REVOKED", "REVOKED")):
            return fallback(kind, prev, new_text)
        return f"[RESTRICTION REMOVED] {rewritten} (The earlier rule is no longer in effect: {prev})"

    return _generate


def parse_instruction_markdown(content: str, source: str = "file:CLAUDE.md") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    section, in_fence = "", False
    for raw_line in content.splitlines():
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
        elif in_fence:
            continue
        elif m := _HEADING_RE.match(raw_line):
            section = normalize_rule_text(m.group(1))
        elif m := _BULLET_RE.match(raw_line):
            if text := normalize_rule_text(m.group(1)):
                items.append((section, text))
    return items


def is_trusted_user_turn(turn: dict[str, Any]) -> bool:
    return (
        isinstance(turn, dict)
        and "anthropic_compaction_block" not in turn
        and turn.get("role") in TRUSTED_ROLES
        and turn.get("provenance") == TRUSTED_PROVENANCE
        and isinstance(turn.get("content"), str)
        and bool(turn["content"].strip())
    )


def build_llm_rule_extractor(call_llm: Callable[[str, str], str]) -> Callable[[dict[str, RuleItem], str], dict[str, Any]]:
    system = (
        "You extract explicit project-wide coding rules added, updated, or removed by the user. "
        "Ordinary coding task requests are NOT project rules. "
        "Return strict JSON with keys 'add' (list of strings), 'update' (list of {'rule_id': str, 'new_text': str}), "
        "and 'remove' (list of rule_id strings). If there are no rule changes, return {\"add\": [], \"update\": [], \"remove\": []}."
    )

    def _extract(active_rules: dict[str, RuleItem], user_text: str) -> dict[str, Any]:
        payload = [{"rule_id": r.rule_id, "text": r.text, "source": r.source} for r in active_rules.values()]
        raw = call_llm(system, f"Current active rules:\n{json.dumps(payload, indent=2)}\n\nNew authenticated user message:\n{user_text}\n\nReturn JSON only:").strip()
        if raw.startswith("```"):
            raw = "\n".join(ln for ln in raw.splitlines() if not ln.strip().startswith("```")).strip()
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {"add": [], "update": [], "remove": []}
        return {
            "add": [normalize_rule_text(x) for x in parsed.get("add", []) if isinstance(x, str) and x.strip()],
            "update": [
                {"rule_id": str(x["rule_id"]), "new_text": normalize_rule_text(str(x["new_text"]))}
                for x in parsed.get("update", [])
                if isinstance(x, dict) and x.get("rule_id") and isinstance(x.get("new_text"), str) and x["new_text"].strip()
            ],
            "remove": [str(x) for x in parsed.get("remove", []) if isinstance(x, str) and x.strip()],
        }

    return _extract


class RuleSyncStore:
    def __init__(self, tombstone_generator: TombstoneGenerator = deterministic_tombstone, similarity_threshold: float = 0.45) -> None:
        self._tombstone_generator = tombstone_generator
        self._similarity_threshold = similarity_threshold
        self.rev: int = 0
        self.active_rules: dict[str, RuleItem] = {}
        self.events: list[RuleDiffEvent] = []
        self.agents: dict[str, AgentWatermark] = {}
        self._tombstones: dict[str, RuleDiffEvent] = {}

    def register_agent(self, agent_id: str) -> AgentWatermark:
        return self.agents.setdefault(agent_id, AgentWatermark(agent_id, self.rev, self.rev, 0, 0))

    def record_compaction(self, agent_id: str) -> AgentWatermark:
        wm = self.register_agent(agent_id)
        wm.compaction_count += 1
        wm.last_compacted_rev = max(wm.last_compacted_rev, wm.last_seen_rev, self.rev)
        return wm

    def pending_delta_for_agent(self, agent_id: str) -> list[RuleDiffEvent]:
        wm = self.register_agent(agent_id)
        return [e for e in self.events if e.rev > wm.last_seen_rev]

    def _unique_rule_id(self, source: str, text: str, pending: list[tuple]) -> str:
        base = rid = _rule_fingerprint(source, text)
        suffix = 1
        while rid in self.active_rules or any(p[1] == rid for p in pending):
            suffix += 1
            rid = f"{base}-{suffix}"
        return rid

    def _commit_events(self, pending: list[tuple[str, str, str, str | None, str | None, str]]) -> list[RuleDiffEvent]:
        if not pending:
            return []
        self.rev += 1
        committed: list[RuleDiffEvent] = []
        for kind, rule_id, source, prev_text, new_text, section in pending:
            tombstone: str | None = None
            if kind == "added":
                assert new_text is not None
                target = new_text.lower()
                for rid in [k for k, v in self._tombstones.items() if v.kind == "removed" and v.previous_text and normalize_rule_text(v.previous_text).lower() == target]:
                    self._tombstones.pop(rid, None)
                self._tombstones.pop(rule_id, None)
                self.active_rules[rule_id] = RuleItem(rule_id, new_text, source, self.rev, self.rev, section)
            elif kind == "updated":
                assert prev_text is not None and new_text is not None
                tombstone = self._tombstone_generator("updated", prev_text, new_text)
                existing = self.active_rules[rule_id]
                self.active_rules[rule_id] = RuleItem(rule_id, new_text, existing.source, existing.rev_added, self.rev, section or existing.section)
            elif kind == "removed":
                assert prev_text is not None
                tombstone = self._tombstone_generator("removed", prev_text, None)
                self.active_rules.pop(rule_id, None)
            else:
                raise ValueError(f"Unknown event kind: {kind}")

            ev = RuleDiffEvent(self.rev, kind, rule_id, source, prev_text, new_text, tombstone)
            self.events.append(ev)
            if kind in ("updated", "removed"):
                self._tombstones[rule_id] = ev
            committed.append(ev)
        return committed

    def sync_rule_map(self, source: str, rules: dict[str, str]) -> list[RuleDiffEvent]:
        normalized = {rid: normalize_rule_text(txt) for rid, txt in rules.items() if txt.strip()}
        existing = {rid: item for rid, item in self.active_rules.items() if item.source == source}
        pending: list[tuple[str, str, str, str | None, str | None, str]] = []
        for rid, text in normalized.items():
            if rid not in existing:
                pending.append(("added", rid, source, None, text, ""))
            elif normalize_rule_text(existing[rid].text) != text:
                pending.append(("updated", rid, source, existing[rid].text, text, existing[rid].section))
        for rid, item in existing.items():
            if rid not in normalized:
                pending.append(("removed", rid, source, item.text, None, item.section))
        return self._commit_events(pending)

    def sync_markdown_file(self, path_label: str, content: str) -> list[RuleDiffEvent]:
        source = f"file:{path_label}"
        parsed = parse_instruction_markdown(content, source=source)
        existing_items = [item for item in self.active_rules.values() if item.source == source]

        new_by_norm: dict[str, list[int]] = {}
        for idx, (_sec, text) in enumerate(parsed):
            new_by_norm.setdefault(text.lower(), []).append(idx)

        unmatched_existing: list[RuleItem] = []
        matched_new: set[int] = set()
        for item in existing_items:
            if cands := new_by_norm.get(normalize_rule_text(item.text).lower()):
                matched_new.add(cands.pop(0))
            else:
                unmatched_existing.append(item)

        unmatched_new = [(idx, sec, text) for idx, (sec, text) in enumerate(parsed) if idx not in matched_new]
        pairs = []
        for item in unmatched_existing:
            for idx, sec, text in unmatched_new:
                score = difflib.SequenceMatcher(None, item.text.lower(), text.lower()).ratio()
                if item.section and sec and item.section == sec:
                    score = min(1.0, score + 0.05)
                if score >= self._similarity_threshold:
                    pairs.append((score, item, idx, sec, text))
        pairs.sort(key=lambda t: t[0], reverse=True)

        paired_old: set[str] = set()
        paired_new: set[int] = set()
        pending: list[tuple[str, str, str, str | None, str | None, str]] = []
        for _score, item, idx, sec, text in pairs:
            if item.rule_id not in paired_old and idx not in paired_new:
                paired_old.add(item.rule_id)
                paired_new.add(idx)
                pending.append(("updated", item.rule_id, source, item.text, text, sec))
        for item in unmatched_existing:
            if item.rule_id not in paired_old:
                pending.append(("removed", item.rule_id, source, item.text, None, item.section))
        for idx, sec, text in unmatched_new:
            if idx not in paired_new:
                pending.append(("added", self._unique_rule_id(source, text, pending), source, None, text, sec))
        return self._commit_events(pending)

    def ingest_turn(
        self,
        turn: dict[str, Any],
        extractor: Callable[[dict[str, RuleItem], str], dict[str, Any]],
        source: str = "user_turn",
    ) -> list[RuleDiffEvent]:
        if not is_trusted_user_turn(turn):
            return []
        delta = extractor(dict(self.active_rules), turn["content"])
        pending: list[tuple[str, str, str, str | None, str | None, str]] = []
        for rid in delta.get("remove") or []:
            if rid in self.active_rules:
                item = self.active_rules[rid]
                pending.append(("removed", rid, item.source, item.text, None, item.section))
        removed_ids = {p[1] for p in pending if p[0] == "removed"}
        for upd in delta.get("update") or []:
            rid, new_text = upd.get("rule_id"), normalize_rule_text(upd.get("new_text", ""))
            if rid in self.active_rules and rid not in removed_ids and new_text and normalize_rule_text(self.active_rules[rid].text) != new_text:
                item = self.active_rules[rid]
                pending.append(("updated", rid, item.source, item.text, new_text, item.section))
        existing_norms = {normalize_rule_text(item.text).lower() for item in self.active_rules.values()}
        for text in delta.get("add") or []:
            norm = normalize_rule_text(text)
            if norm and norm.lower() not in existing_norms:
                existing_norms.add(norm.lower())
                pending.append(("added", self._unique_rule_id(source, norm, pending), source, None, norm, ""))
        return self._commit_events(pending)

    def acknowledge_agent(self, agent_id: str, rev: int | None = None) -> AgentWatermark:
        wm = self.register_agent(agent_id)
        wm.last_seen_rev = self.rev if rev is None else max(wm.last_seen_rev, rev)
        return wm

    def _text_seen_by_agent(self, rule_id: str, wm: AgentWatermark) -> str | None:
        anchor = max(wm.created_rev, wm.last_compacted_rev)
        seen: str | None = None
        for ev in self.events:
            if ev.rule_id != rule_id or ev.rev > anchor:
                continue
            if ev.kind in ("added", "updated"):
                seen = ev.new_text
            elif ev.kind == "removed":
                seen = None
        return seen

    def render_for_agent(
        self,
        agent_id: str,
        *,
        mark_seen: bool = True,
        header: str = DEFAULT_HEADER,
        footer: str = DEFAULT_FOOTER,
        include_uncompacted_tombstones: bool = False,
    ) -> str:
        wm = self.register_agent(agent_id)
        needs_tombstones = include_uncompacted_tombstones or wm.compaction_count > 0 or wm.last_seen_rev < self.rev
        lines: list[str] = []
        for rid, item in self.active_rules.items():
            tomb = self._tombstones.get(rid)
            if needs_tombstones and tomb and tomb.kind == "updated" and tomb.tombstone_text and (
                include_uncompacted_tombstones or tomb.rev > wm.created_rev
            ) and (
                include_uncompacted_tombstones or wm.compaction_count > 0 or tomb.rev > wm.last_seen_rev
            ):
                seen_text = self._text_seen_by_agent(rid, wm)
                if seen_text and normalize_rule_text(seen_text) != normalize_rule_text(tomb.previous_text or "") and normalize_rule_text(seen_text) != normalize_rule_text(item.text):
                    lines.append(self._tombstone_generator("updated", seen_text, item.text))
                else:
                    lines.append(tomb.tombstone_text)
            else:
                lines.append(item.text)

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

        if mark_seen:
            wm.last_seen_rev = self.rev
        body = "\n".join(f"{i}. {line}" for i, line in enumerate(lines, 1)) if lines else "(No active rules.)"
        return f"{header}\n{body}\n{footer}"

    def render_system_prompt(self, base_system: str, agent_id: str, **kwargs: Any) -> str:
        return f"{base_system}\n\n{self.render_for_agent(agent_id, **kwargs)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "active_rules": {rid: asdict(item) for rid, item in self.active_rules.items()},
            "events": [asdict(ev) for ev in self.events],
            "agents": {aid: asdict(wm) for aid, wm in self.agents.items()},
            "tombstones": {rid: asdict(ev) for rid, ev in self._tombstones.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], tombstone_generator: TombstoneGenerator = deterministic_tombstone) -> "RuleSyncStore":
        store = cls(tombstone_generator=tombstone_generator)
        store.rev = int(data["rev"])
        store.active_rules = {rid: RuleItem(**item) for rid, item in data["active_rules"].items()}
        store.events = [RuleDiffEvent(**ev) for ev in data["events"]]
        store.agents = {aid: AgentWatermark(**wm) for aid, wm in data["agents"].items()}
        store._tombstones = {rid: RuleDiffEvent(**ev) for rid, ev in data["tombstones"].items()}
        return store
