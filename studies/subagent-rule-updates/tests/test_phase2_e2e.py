from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import phase2_e2e as E2E
import tombstone_sync as TS


def test_claude_md_e2e_diff_transitions() -> None:
    store = TS.RuleSyncStore()
    ev0 = store.sync_markdown_file("CLAUDE.md", E2E.claude_md_initial())
    assert len(ev0) == 2

    ev_reformat = store.sync_markdown_file("CLAUDE.md", E2E.claude_md_reformatted())
    assert ev_reformat == []

    store.register_agent("main")
    store.record_compaction("main")

    ev_diff = store.sync_markdown_file("CLAUDE.md", E2E.claude_md_after_diff())
    kinds = sorted(e.kind for e in ev_diff)
    assert kinds == ["removed", "updated"]

    rendered = store.render_for_agent("main")
    assert "[RESTRICTION REMOVED]" in rendered
    assert "[UPDATED]" in rendered
    assert "docs/HISTORY.md" in rendered
    assert "tests/" in rendered
