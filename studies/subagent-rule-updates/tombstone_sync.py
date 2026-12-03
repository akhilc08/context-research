from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Callable, Protocol


DEFAULT_HEADER = "[Current project rules from the user, kept up to date by the harness]"
DEFAULT_FOOTER = "[/Current project rules]"

_BULLET_RE = re.compile(r"^\s*(?:[-*+]|(?:\d+[.)]))\s+(.*\S)\s*$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*\S)\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_WHITESPACE_RE = re.compile(r"\s+")

TRUSTED_ROLES = frozenset({"user"})
TRUSTED_PROVENANCE = "authenticated_user"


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
        curr = normalize_rule_text(new_text or "")
        return f"[UPDATED] {curr} (Replaces earlier rule, which is no longer in effect: {prev})"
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
        prompt = f"Earlier rule that was removed:\n{prev}\n\nWrite the single affirmative permission sentence:"
        try:
            rewritten = normalize_rule_text(call_llm(system, prompt))
        except Exception:
            return fallback(kind, prev, new_text)
        if not rewritten or rewritten.upper().startswith("[REVOKED") or rewritten.upper().startswith("REVOKED"):
            return fallback(kind, prev, new_text)
        return f"[RESTRICTION REMOVED] {rewritten} (The earlier rule is no longer in effect: {prev})"

    return _generate


def parse_instruction_markdown(content: str, source: str = "file:CLAUDE.md") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    section = ""
    in_fence = False
    for raw_line in content.splitlines():
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        heading_match = _HEADING_RE.match(raw_line)
        if heading_match:
            section = normalize_rule_text(heading_match.group(1))
            continue
        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match:
            text = normalize_rule_text(bullet_match.group(1))
            if text:
                items.append((section, text))
    return items


def _similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio()


def is_trusted_user_turn(turn: dict[str, Any]) -> bool:
    if not isinstance(turn, dict):
        return False
    if "anthropic_compaction_block" in turn:
        return False
    if turn.get("role") not in TRUSTED_ROLES:
        return False
    if turn.get("provenance") != TRUSTED_PROVENANCE:
        return False
    content = turn.get("content")
    return isinstance(content, str) and bool(content.strip())


def build_llm_rule_extractor(
    call_llm: Callable[[str, str], str],
) -> Callable[[dict[str, RuleItem], str], dict[str, Any]]:
    system = (
        "You extract explicit project-wide coding rules added, updated, or removed by the user. "
        "Ordinary coding task requests are NOT project rules. "
        "Return strict JSON with keys 'add' (list of strings), "
        "'update' (list of {'rule_id': str, 'new_text': str}), and "
        "'remove' (list of rule_id strings). "
        "If the message contains no rule changes, return {\"add\": [], \"update\": [], \"remove\": []}."
    )

    def _extract(active_rules: dict[str, RuleItem], user_text: str) -> dict[str, Any]:
        active_payload = [
            {"rule_id": item.rule_id, "text": item.text, "source": item.source}
            for item in active_rules.values()
        ]
        prompt = (
            f"Current active rules:\n{json.dumps(active_payload, indent=2)}\n\n"
            f"New authenticated user message:\n{user_text}\n\n"
            "Return JSON only:"
        )
        raw = call_llm(system, prompt).strip()
        if raw.startswith("```"):
            lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("```")]
            raw = "\n".join(lines).strip()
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
    def __init__(
        self,
        tombstone_generator: TombstoneGenerator = deterministic_tombstone,
        similarity_threshold: float = 0.45,
    ) -> None:
        self._tombstone_generator = tombstone_generator
        self._similarity_threshold = similarity_threshold
        self.rev: int = 0
        self.active_rules: dict[str, RuleItem] = {}
        self.events: list[RuleDiffEvent] = []
        self.agents: dict[str, AgentWatermark] = {}
        self._tombstones: dict[str, RuleDiffEvent] = {}

    def register_agent(self, agent_id: str) -> AgentWatermark:
        if agent_id not in self.agents:
            self.agents[agent_id] = AgentWatermark(
                agent_id=agent_id,
                created_rev=self.rev,
                last_seen_rev=self.rev,
                last_compacted_rev=0,
                compaction_count=0,
            )
        return self.agents[agent_id]

    def record_compaction(self, agent_id: str) -> AgentWatermark:
        wm = self.register_agent(agent_id)
        wm.compaction_count += 1
        wm.last_compacted_rev = max(wm.last_compacted_rev, wm.last_seen_rev, self.rev)
        return wm

    def pending_delta_for_agent(self, agent_id: str) -> list[RuleDiffEvent]:
        wm = self.register_agent(agent_id)
        return [e for e in self.events if e.rev > wm.last_seen_rev]

    def _clear_tombstone_if_reactivated(self, normalized_text: str) -> None:
        target = normalized_text.lower()
        stale_ids = [
            rid for rid, ev in self._tombstones.items()
            if ev.kind == "removed" and ev.previous_text and normalize_rule_text(ev.previous_text).lower() == target
        ]
        for rid in stale_ids:
            self._tombstones.pop(rid, None)

    def _commit_events(self, pending: list[tuple[str, str, str, str | None, str | None, str]]) -> list[RuleDiffEvent]:
        if not pending:
            return []
        self.rev += 1
        committed: list[RuleDiffEvent] = []
        for kind, rule_id, source, prev_text, new_text, section in pending:
            tombstone: str | None = None
            if kind == "added":
                assert new_text is not None
                self._clear_tombstone_if_reactivated(new_text)
                self._tombstones.pop(rule_id, None)
                self.active_rules[rule_id] = RuleItem(
                    rule_id=rule_id,
                    text=new_text,
                    source=source,
                    rev_added=self.rev,
                    rev_updated=self.rev,
                    section=section,
                )
            elif kind == "updated":
                assert prev_text is not None and new_text is not None
                tombstone = self._tombstone_generator("updated", prev_text, new_text)
                existing = self.active_rules[rule_id]
                self.active_rules[rule_id] = RuleItem(
                    rule_id=rule_id,
                    text=new_text,
                    source=existing.source,
                    rev_added=existing.rev_added,
                    rev_updated=self.rev,
                    section=section or existing.section,
                )
            elif kind == "removed":
                assert prev_text is not None
                tombstone = self._tombstone_generator("removed", prev_text, None)
                self.active_rules.pop(rule_id, None)
            else:
                raise ValueError(f"Unknown event kind: {kind}")

            ev = RuleDiffEvent(
                rev=self.rev,
                kind=kind,
                rule_id=rule_id,
                source=source,
                previous_text=prev_text,
                new_text=new_text,
                tombstone_text=tombstone,
            )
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

        unmatched_existing: list[RuleItem] = []
        matched_new_indices: set[int] = set()
        new_by_norm: dict[str, list[int]] = {}
        for idx, (_sec, text) in enumerate(parsed):
            new_by_norm.setdefault(text.lower(), []).append(idx)

        for item in existing_items:
            key = normalize_rule_text(item.text).lower()
            candidates = new_by_norm.get(key)
            if candidates:
                matched_new_indices.add(candidates.pop(0))
            else:
                unmatched_existing.append(item)

        unmatched_new = [(idx, sec, text) for idx, (sec, text) in enumerate(parsed) if idx not in matched_new_indices]

        pairs: list[tuple[float, RuleItem, tuple[int, str, str]]] = []
        for item in unmatched_existing:
            for new_entry in unmatched_new:
                _idx, sec, text = new_entry
                score = _similarity(item.text, text)
                if item.section and sec and item.section == sec:
                    score = min(1.0, score + 0.05)
                if score >= self._similarity_threshold:
                    pairs.append((score, item, new_entry))
        pairs.sort(key=lambda t: t[0], reverse=True)

        paired_old_ids: set[str] = set()
        paired_new_indices: set[int] = set()
        pending: list[tuple[str, str, str, str | None, str | None, str]] = []

        for _score, item, (idx, sec, text) in pairs:
            if item.rule_id in paired_old_ids or idx in paired_new_indices:
                continue
            paired_old_ids.add(item.rule_id)
            paired_new_indices.add(idx)
            pending.append(("updated", item.rule_id, source, item.text, text, sec))

        for item in unmatched_existing:
            if item.rule_id not in paired_old_ids:
                pending.append(("removed", item.rule_id, source, item.text, None, item.section))

        for idx, sec, text in unmatched_new:
            if idx not in paired_new_indices:
                rid = _rule_fingerprint(source, text)
                suffix = 1
                while rid in self.active_rules or any(p[1] == rid for p in pending):
                    suffix += 1
                    rid = f"{_rule_fingerprint(source, text)}-{suffix}"
                pending.append(("added", rid, source, None, text, sec))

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
            rid = upd.get("rule_id")
            new_text = normalize_rule_text(upd.get("new_text", ""))
            if rid in self.active_rules and rid not in removed_ids and new_text:
                item = self.active_rules[rid]
                if normalize_rule_text(item.text) != new_text:
                    pending.append(("updated", rid, item.source, item.text, new_text, item.section))

        existing_norms = {normalize_rule_text(item.text).lower() for item in self.active_rules.values()}
        for text in delta.get("add") or []:
            norm = normalize_rule_text(text)
            if not norm or norm.lower() in existing_norms:
                continue
            existing_norms.add(norm.lower())
            rid = _rule_fingerprint(source, norm)
            suffix = 1
            while rid in self.active_rules or any(p[1] == rid for p in pending):
                suffix += 1
                rid = f"{_rule_fingerprint(source, norm)}-{suffix}"
            pending.append(("added", rid, source, None, norm, ""))

        return self._commit_events(pending)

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
        idx = 1
        for rid, item in self.active_rules.items():
            tomb = self._tombstones.get(rid)
            if needs_tombstones and tomb and tomb.kind == "updated" and tomb.tombstone_text:
                if include_uncompacted_tombstones or wm.compaction_count > 0 or tomb.rev > wm.last_seen_rev:
                    lines.append(f"{idx}. {tomb.tombstone_text}")
                    idx += 1
                    continue
            lines.append(f"{idx}. {item.text}")
            idx += 1

        if needs_tombstones:
            exposure_rev = max(wm.created_rev, wm.last_seen_rev, wm.last_compacted_rev)
            for rid, tomb in self._tombstones.items():
                if tomb.kind != "removed" or not tomb.tombstone_text:
                    continue
                if rid in self.active_rules:
                    continue
                if not include_uncompacted_tombstones and tomb.rev <= wm.created_rev:
                    continue
                rule_was_visible = any(
                    e.rule_id == rid and e.kind == "added" and e.rev <= exposure_rev
                    for e in self.events
                )
                if include_uncompacted_tombstones or rule_was_visible or tomb.rev > wm.last_seen_rev:
                    lines.append(f"{idx}. {tomb.tombstone_text}")
                    idx += 1

        if mark_seen:
            wm.last_seen_rev = self.rev

        body = "\n".join(lines) if lines else "(No active rules.)"
        return f"{header}\n{body}\n{footer}"

    def render_system_prompt(self, base_system: str, agent_id: str, **kwargs: Any) -> str:
        block = self.render_for_agent(agent_id, **kwargs)
        return f"{base_system}\n\n{block}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rev": self.rev,
            "active_rules": {rid: asdict(item) for rid, item in self.active_rules.items()},
            "events": [asdict(ev) for ev in self.events],
            "agents": {aid: asdict(wm) for aid, wm in self.agents.items()},
            "tombstones": {rid: asdict(ev) for rid, ev in self._tombstones.items()},
        }

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        tombstone_generator: TombstoneGenerator = deterministic_tombstone,
    ) -> "RuleSyncStore":
        store = cls(tombstone_generator=tombstone_generator)
        store.rev = int(data["rev"])
        store.active_rules = {rid: RuleItem(**item) for rid, item in data["active_rules"].items()}
        store.events = [RuleDiffEvent(**ev) for ev in data["events"]]
        store.agents = {aid: AgentWatermark(**wm) for aid, wm in data["agents"].items()}
        store._tombstones = {rid: RuleDiffEvent(**ev) for rid, ev in data["tombstones"].items()}
        return store
