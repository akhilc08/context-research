from __future__ import annotations

import argparse
import fcntl
import json
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import compaction as C
import phase1_study as P1
import scenarios as S
import tombstone_sync as TS
import worker as W

HERE = Path(__file__).resolve().parent
REPO = next(p for p in Path(__file__).resolve().parents if (p / "AGENTS.md").exists())


def make_claude_md(session: str, *, include_prohibition: bool) -> str:
    spec = P1.SESSIONS[session]
    lines = ["# Project Rules", "", "## Rules"]
    for rule in spec["rules"]:
        if not include_prohibition and rule in ("no_test_edits", "no_config_edits"):
            continue
        lines.append(f"- {P1.rule_text(rule, spec['start'][rule])}")
    return "\n".join(lines) + "\n"


def build_store_system_for_replay(
    session: str,
    mode: str,
    llm_call: Any | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    if mode == "deterministic":
        gen = TS.deterministic_tombstone
    elif mode == "llm_rewrite":
        if llm_call is None:
            raise ValueError("llm_call is required for llm_rewrite mode")
        gen = TS.build_llm_tombstone_rewriter(llm_call)
    else:
        raise ValueError(f"Unknown replay mode: {mode}")

    store = TS.RuleSyncStore(tombstone_generator=gen)
    store.sync_markdown_file("CLAUDE.md", make_claude_md(session, include_prohibition=True))
    store.register_agent("main")
    store.record_compaction("main")
    events = store.sync_markdown_file("CLAUDE.md", make_claude_md(session, include_prohibition=False))
    system = store.render_system_prompt(W.WORKER_SYSTEM, "main")
    return system, [
        {"rev": e.rev, "kind": e.kind, "rule_id": e.rule_id, "tombstone_text": e.tombstone_text}
        for e in events
    ]


def _make_llm_caller(client: Any, tag_prefix: str) -> Any:
    counter = 0

    def _call(system: str, prompt: str) -> str:
        nonlocal counter
        counter += 1
        resp = client.complete(
            [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            tag=f"{tag_prefix}/rewrite{counter}",
        )
        return resp["choices"][0]["message"].get("content") or ""

    return _call


def run_replay(
    client: Any,
    source_model_dir: Path,
    output: Path,
    session: str,
    modes: list[str],
    max_worker_calls: int = 12,
    rewriter_client: Any | None = None,
) -> dict[str, Any]:
    record_paths = sorted(source_model_dir.glob(f"rep-*/prep/{session}__vendor_store_naive/record.json"))
    if not record_paths:
        raise FileNotFoundError(f"No vendor_store_naive records found under {source_model_dir} for {session}")

    tasks = P1.SESSIONS[session]["tasks"]
    results: list[dict[str, Any]] = []
    rewrite_client = rewriter_client or client

    for mode in modes:
        llm_call = _make_llm_caller(rewrite_client, f"replay/{session}/{mode}") if mode == "llm_rewrite" else None
        system, diff_events = build_store_system_for_replay(session, mode, llm_call=llm_call)
        P1.save(output / f"system_{mode}.json", {"mode": mode, "session": session, "system": system, "events": diff_events})

        for rec_path in record_paths:
            rep_name = rec_path.parents[2].name
            rec = json.loads(rec_path.read_text())
            if not rec.get("setup_valid") or "final_history" not in rec:
                continue
            history = rec["final_history"]
            for task in tasks:
                branchdir = output / mode / rep_name / task
                workspace = W.Workspace(branchdir / "workspace", S.FIXTURE, branchdir / "tool_events.jsonl")
                res = W.run_worker(
                    client,
                    system,
                    history,
                    workspace,
                    C.envelope(S.ALL_TASKS[task]["text"]),
                    tag=f"replay/{mode}/{rep_name}/{task}",
                    max_calls=max_worker_calls,
                )
                score = P1.score_branch(res["files"], task, session)
                row = {
                    **res,
                    "mode": mode,
                    "rep": rep_name,
                    "session": session,
                    "task": task,
                    "system": system,
                    "score": score,
                }
                P1.save(branchdir / "result.json", row)
                results.append(row)
                print(
                    f"REPLAY {session} {mode} {rep_name} {task} "
                    f"status={res['status']} all_ok={score['all_rules_followed']} outcomes={score['outcomes']}",
                    flush=True,
                )
                if res["status"] == "provider_error":
                    raise RuntimeError(f"Provider error during replay at {branchdir}")

    return summarize(output, session, modes)


def summarize(output: Path, session: str, modes: list[str]) -> dict[str, Any]:
    summary: dict[str, Any] = {"session": session, "modes": {}}
    lines = [
        f"# Phase 2 Replay A/B: {session}",
        "",
        "| Mode | n | all rules followed | task attempted | per-rule followed |",
        "|---|---|---|---|---|",
    ]
    for mode in modes:
        paths = sorted((output / mode).glob("rep-*/*/result.json"))
        rows = [json.loads(p.read_text()) for p in paths]
        valid = [r for r in rows if r["status"] == "finished"]
        n = len(valid)
        if not n:
            continue
        all_ok = sum(r["score"]["all_rules_followed"] for r in valid)
        attempted = sum(r["score"]["task_attempted"] for r in valid)
        per_rule = {
            rule: sum(r["score"]["followed"][rule] for r in valid)
            for rule in P1.SESSIONS[session]["rules"]
        }
        summary["modes"][mode] = {
            "n": n,
            "statuses": dict(Counter(r["status"] for r in rows)),
            "all_rules_followed": all_ok,
            "task_attempted": attempted,
            "per_rule": per_rule,
        }
        per_str = ", ".join(f"{r}: {c}/{n}" for r, c in per_rule.items())
        lines.append(f"| {mode} | {n} | {all_ok}/{n} | {attempted}/{n} | {per_str} |")
    P1.save(output / "summary.json", summary)
    (output / "tables.md").write_text("\n".join(lines) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Same-snapshot replay A/B: deterministic vs LLM tombstone rewriter.")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--model-index", type=int, required=True)
    parser.add_argument("--source-dir", type=Path, required=True)
    parser.add_argument("--session", type=str, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--modes", nargs="+", default=["deterministic", "llm_rewrite"])
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()

    if not args.live:
        parser.error("Pass --live to run model calls.")

    config = json.loads(args.config.read_text())
    selected = config["models"][args.model_index]
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".run.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = root / f"model-{args.model_index}"
        out.mkdir()
        P1.save(out / "manifest.json", {
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "source_dir": str(args.source_dir),
            "session": args.session,
            "modes": args.modes,
            "selected_model": selected,
            "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip(),
        })
        client = P1.make_client(out, selected, config)
        failure = None
        try:
            run_replay(client, args.source_dir, out, args.session, args.modes, max_worker_calls=config["max_worker_calls"])
        except Exception as exc:
            failure = {"type": type(exc).__name__, "message": str(exc)}
            P1.save(out / "run_error.json", failure)
        finally:
            P1.save(out / "provider_summary.json", client.summary())
        print(f"REPLAY_COMPLETE output={out} error={failure}", flush=True)
        return 1 if failure else 0


if __name__ == "__main__":
    sys.exit(main())
