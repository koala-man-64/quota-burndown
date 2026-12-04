import json
from types import SimpleNamespace

from test_usage_claude import assistant, make_home as make_claude_home
from test_usage_codex import desktop_rollout

from quota_burndown import ledger, usage


def homes(tmp_path):
    claude_home, main, sub, wf = make_claude_home(tmp_path)
    desktop_rollout(tmp_path)
    antigravity_home = tmp_path / "antigravity"
    transcript = antigravity_home / "brain" / "conversation" / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("\n".join(json.dumps(item) for item in [
        {"type": "USER_INPUT", "step_index": 1, "created_at": "2026-09-03T12:00:00Z",
         "content": "<USER_REQUEST>prompt</USER_REQUEST>"},
        {"type": "PLANNER_RESPONSE", "step_index": 1, "created_at": "2026-09-03T12:00:01Z",
         "content": "answer", "model": "gemini-3.8-flash-high", "input_tokens": 10, "output_tokens": 5},
    ]) + "\n", encoding="utf-8")
    return {"claude": claude_home, "codex": tmp_path / "codex", "antigravity": antigravity_home}, main


def test_collect_parses_changed_files_only(tmp_path, paths):
    h, main = homes(tmp_path)
    conn = ledger.connect(paths.usage_db)
    stats, warnings = usage.collect(conn, homes=h)
    assert warnings == []
    assert set(stats) == {"claude", "codex", "antigravity"}
    assert stats["claude"] == {"files_seen": 3, "files_parsed": 3, "events_written": 4 + 2 + 1, "files_deferred": 0}
    assert stats["codex"]["files_parsed"] == 1 and stats["codex"]["events_written"] == 5
    assert stats["antigravity"] == {"files_seen": 1, "files_parsed": 1, "events_written": 2, "files_deferred": 0}
    total = ledger.count(conn)

    stats, warnings = usage.collect(conn, homes=h)
    assert all(s["files_parsed"] == 0 for s in stats.values()) and ledger.count(conn) == total

    with open(main, "a", encoding="utf-8") as fh:
        fh.write(assistant("m9", "2026-09-03T15:00:00.000Z", 3) + "\n")
    stats, _ = usage.collect(conn, homes=h)
    assert stats["claude"]["files_parsed"] == 1 and ledger.count(conn) == total + 1
    conn.close()


def test_collect_budget_defers_and_reports(tmp_path, paths, monkeypatch):
    h, main = homes(tmp_path)
    conn = ledger.connect(paths.usage_db)
    # Discovery has consumed the full budget before the first file. Avoid relying
    # on sub-tick wall time: Python 3.10's Windows clock has 15.6 ms resolution.
    with monkeypatch.context() as patch:
        clock = iter((100.0, 101.0))
        patch.setattr(usage, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        stats, warnings = usage.collect(conn, providers=["claude"], homes=h, budget_s=1)
    assert stats["claude"]["files_parsed"] == 0 and stats["claude"]["files_deferred"] == 3
    assert warnings and "deferred" in warnings[0]
    stats, warnings = usage.collect(conn, providers=["claude"], homes=h, budget_s=30)
    assert stats["claude"]["files_parsed"] == 3 and warnings == []
    conn.close()


def test_collect_turns_unreadable_sources_into_warnings(tmp_path, paths, monkeypatch):
    h, main = homes(tmp_path)
    broken = h["claude"] / "projects" / "C--proj" / "broken.jsonl"
    broken.write_text("unreadable", encoding="utf-8")
    mod = usage.provider_module("claude")
    real_parse = mod.parse_file

    def fail_broken(path, warnings=None):
        if path == broken:
            raise OSError("simulated read error")
        return real_parse(path, warnings)

    monkeypatch.setattr(mod, "parse_file", fail_broken)
    conn = ledger.connect(paths.usage_db)
    stats, warnings = usage.collect(conn, providers=["claude"], homes=h)
    assert stats["claude"]["files_parsed"] == 3
    assert len(warnings) == 1 and warnings[0].startswith("claude: broken.jsonl")
    assert ledger.file_changed(conn, broken, *[x for p, x, _ in mod.discover(h["claude"], None) if p == broken][:1], 0.0) is True
    conn.close()


def test_progress_callback(tmp_path, paths, monkeypatch):
    h, main = homes(tmp_path)
    conn = ledger.connect(paths.usage_db)
    seen = []
    monkeypatch.setattr(usage.ledger, "upsert", lambda c, e: 1)
    for i in range(100):
        (h["codex"] / "sessions" / f"rollout-{i:03d}.jsonl").write_text(json.dumps({"timestamp": "2026-09-03T00:00:00Z", "ordinal": 0, "type": "session_meta", "payload": {"id": f"s{i}"}}) + "\n", encoding="utf-8")
    usage.collect(conn, providers=["codex"], homes=h, progress=seen.append)
    assert seen and seen[0].startswith("codex: parsed 100 files")
    conn.close()
