import json
import os
from datetime import datetime, timezone

from quota_burndown import ledger
from quota_burndown.ledger import Event
from quota_burndown.usage import antigravity


def write_transcript(tmp_path, conversation, entries):
    path = tmp_path / "brain" / conversation / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(entry) for entry in entries) + "\n", encoding="utf-8")
    return path


def entry(kind, step, created_at, content="", **extra):
    return {"type": kind, "step_index": step, "created_at": created_at, "content": content, **extra}


def setting(model, effort=""):
    suffix = f" ({effort})" if effort else ""
    return (
        "<USER_SETTINGS_CHANGE>\n"
        f"The user changed setting `Model Selection` from None to {model}{suffix}. "
        "No need to comment on this change if the user doesn't ask about it. If reporting what model you are, "
        "please use a human readable name instead of the exact string.\n"
        "</USER_SETTINGS_CHANGE>"
    )


def test_discover_and_since_days(tmp_path, monkeypatch):
    recent = write_transcript(tmp_path, "recent", [])
    old = write_transcript(tmp_path, "old", [])
    now = 2_000_000_000.0
    os.utime(recent, (now - 60, now - 60))
    os.utime(old, (now - 40 * 86400, now - 40 * 86400))
    monkeypatch.setattr(antigravity.time, "time", lambda: now)

    assert [item[0] for item in antigravity.discover(tmp_path, since_days=30)] == [recent]
    assert {item[0] for item in antigravity.discover(tmp_path, since_days=None)} == {recent, old}
    assert antigravity.discover(tmp_path / "missing") == []


def test_split_model_effort():
    assert antigravity.split_model_effort("gemini-3.8-flash-High") == ("gemini-3.8-flash", "high")
    assert antigravity.split_model_effort("claude-sonnet-4.5") == ("claude-sonnet-4.5", "")


def test_model_from_setting_scopes_blocks_and_stops_before_trailing_sentences():
    assert antigravity.model_from_setting(setting("Gemini 3.8 Flash", "High")) == ("gemini-3.8-flash", "high")
    assert antigravity.model_from_setting(setting("Gemini 4 Neon", "XHigh")) == ("gemini-4-neon", "xhigh")
    assert antigravity.model_from_setting(
        "The user changed setting 'Model Selection' from A to Gemini 3.8 Flash. More prose follows."
    ) == ("gemini-3.8-flash", "")
    pasted = "<USER_REQUEST>changed setting `Model Selection` from None to Pasted Model (Max)</USER_REQUEST>"
    assert antigravity.model_from_setting(pasted) == ("", "")
    mixed = pasted + setting("Gemini 4 Neon", "Low")
    assert antigravity.model_from_setting(mixed) == ("gemini-4-neon", "low")


def test_extract_user_request():
    content = setting("Gemini 4 Neon", "High") + "\n<USER_REQUEST>  actual\nrequest  </USER_REQUEST>"
    assert antigravity.extract_user_request(content) == "actual\nrequest"
    assert antigravity.extract_user_request(setting("Gemini 4 Neon") + "\nfallback") == "fallback"


def test_parse_file_exact_requests_switches_fallback_and_deduplicates_prompts(tmp_path):
    path = write_transcript(tmp_path, "conversation", [
        # Older/tokenless records are deliberately ignored.
        entry("PLANNER_RESPONSE", 0, "2026-09-30T23:59:59Z", "old", model="gemini-old-low"),
        entry("USER_INPUT", 1, "2026-10-31T23:59:59Z", setting("Gemini 3.8 Flash", "High")),
        entry("USER_INPUT", 1, "2026-11-01T00:00:00Z", "<USER_REQUEST>clean duplicate</USER_REQUEST>"),
        # Pre-November transcripts can omit model; use the active setting.
        entry("PLANNER_RESPONSE", 1, "2026-11-01T00:00:01Z", "answer", input_tokens=10,
              cache_read_tokens=20, output_tokens=5),
        entry("USER_INPUT", 2, "2026-11-01T00:01:00Z", "<USER_REQUEST>switch</USER_REQUEST>"),
        entry("CHECKPOINT", 2, "2026-11-01T00:01:01Z", "checkpoint", model="gemini-4-neon-xhigh",
              input_tokens=12, cache_read_tokens=3, output_tokens=7, thinking="hidden", tool_calls=[{"x": 1}]),
        # Repeated steps retain the fuller response but preserve the first timestamp.
        entry("CHECKPOINT", 2, "2026-11-01T00:01:02Z", "checkpoint complete", model="gemini-4-neon-xhigh",
              input_tokens=12, cache_read_tokens=3, output_tokens=9),
        entry("USER_INPUT", 3, "2026-11-01T00:02:00Z", "<USER_REQUEST>backfill model</USER_REQUEST>"),
        entry("PLANNER_RESPONSE", 3, "2026-11-01T00:02:01Z", "done", model="gemini-4-neon-max",
              input_tokens=4, output_tokens=2),
    ])

    events = antigravity.parse_file(path)
    requests = {event.event_key: event for event in events if event.kind == ledger.REQUEST}
    prompts = {event.event_key: event for event in events if event.kind == ledger.PROMPT}
    assert set(requests) == {"conversation:step:1", "conversation:step:2", "conversation:step:3"}
    assert set(prompts) == set(requests)
    first = requests["conversation:step:1"]
    assert (first.model, first.effort, first.total_tokens) == ("gemini-3.8-flash", "high", 35)
    second = requests["conversation:step:2"]
    assert (second.model, second.effort, second.output_tokens, second.total_tokens) == (
        "gemini-4-neon", "xhigh", 9, 24,
    )
    assert second.ts.isoformat() == "2026-11-01T00:01:01+00:00"
    assert second.reasoning_tokens is None
    assert (prompts["conversation:step:2"].model, prompts["conversation:step:2"].effort) == (
        "gemini-4-neon", "xhigh",
    )
    assert (prompts["conversation:step:3"].model, prompts["conversation:step:3"].effort) == (
        "gemini-4-neon", "max",
    )


def test_exact_upsert_atomically_removes_only_superseded_inferred_session(paths):
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("antigravity", "antigravity", ledger.REQUEST, "old-a", now, session_id="a",
              input_tokens_inferred=100, context_window_inferred=200),
        Event("antigravity", "antigravity", ledger.REQUEST, "old-b", now, session_id="b",
              input_tokens_inferred=300, context_window_inferred=400),
    ])
    ledger.upsert(conn, [
        Event("antigravity", "antigravity", ledger.REQUEST, "a:step:1", now, session_id="a",
              input_tokens=10, output_tokens=5, total_tokens=15),
    ])
    rows = conn.execute(
        "SELECT event_key, input_tokens_inferred FROM events WHERE provider = 'antigravity' ORDER BY event_key"
    ).fetchall()
    assert [(row["event_key"], row["input_tokens_inferred"]) for row in rows] == [
        ("a:step:1", None), ("old-b", 300),
    ]
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(events)")}
    assert "events_inferred_session" in indexes
    conn.close()
