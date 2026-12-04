import json
import re
from datetime import datetime, timedelta, timezone

from quota_burndown import charts, ledger, render
from quota_burndown.ledger import Event
from quota_burndown.store import Sample
from quota_burndown.util import to_local


UTC = timezone.utc
NOW = datetime(2026, 9, 2, 23, 0, tzinfo=UTC)


def monday_cycle(now: datetime) -> datetime:
    local_now = to_local(now)
    return (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0,
    ).astimezone(UTC)


def test_build_token_history_returns_none_without_valid_rows():
    cycle_start = monday_cycle(NOW)
    assert charts.build_token_history("antigravity", [], NOW) is None
    assert charts.build_token_history(
        "antigravity",
        [(cycle_start - timedelta(days=8), "old", 10), (NOW, "zero", 0)],
        NOW,
    ) is None


def test_build_token_history_aligns_cycles_and_keeps_exact_cumulative_segments():
    cycle_start = monday_cycle(NOW)
    slots = {"": 7, "claude-sonnet-partner": 3, "gemini-pro": 1}
    usage = [
        (cycle_start - timedelta(days=6), "gemini-pro", 100),
        (cycle_start - timedelta(hours=1), "", 200),
        (cycle_start + timedelta(hours=2), "claude-sonnet-partner", 300),
        (cycle_start + timedelta(hours=3), "", 400),
    ]

    data, summary = charts.build_token_history("antigravity", reversed(usage), NOW, slots)

    assert to_local(data.span_start).weekday() == 0
    assert to_local(data.span_start).hour == to_local(data.span_start).minute == 0
    assert data.span_start == cycle_start - timedelta(days=7)
    assert data.span_end == cycle_start + timedelta(days=7)
    assert data.resets == [charts.ResetMark(cycle_start, False), charts.ResetMark(data.span_end, True)]
    assert [segment.current for segment in data.segments] == [False, True]
    assert data.segments[0].points[0] == charts.Point(data.span_start, 0.0)
    assert data.segments[0].points[-1].used == 300
    assert data.segments[0].points[-1].ts == cycle_start - timedelta(hours=1)
    assert data.segments[1].points[0] == charts.Point(cycle_start, 0.0)
    assert data.segments[1].points[-1] == charts.Point(NOW, 700.0)
    assert summary.previous_tokens == 300
    assert summary.current_tokens == 700
    assert summary.current_requests == 2
    assert data.pace == charts.Line((cycle_start, 0.0), (data.span_end, 300.0))
    assert data.y_unit == "tokens" and data.y_max >= summary.current_tokens
    assert data.model_slots is slots
    assert {model for bar in data.token_bars for model, _ in bar.by_model} == {
        "", "claude-sonnet-partner", "gemini-pro",
    }
    assert sum(bar.tokens for bar in data.token_bars) == 1_000


def test_build_token_history_suppresses_early_projection_then_projects():
    cycle_start = monday_cycle(NOW)
    early_now = cycle_start + timedelta(hours=4)
    early = charts.build_token_history(
        "antigravity", [(cycle_start + timedelta(hours=1), "gemini", 400)], early_now,
    )
    assert early is not None
    early_data, early_summary = early
    assert early_summary.projected_end is None
    assert early_data.projection is None

    later_now = cycle_start + timedelta(hours=24)
    later_data, later_summary = charts.build_token_history(
        "antigravity", [(cycle_start + timedelta(hours=1), "gemini", 2_400)], later_now,
    )
    assert later_summary.rate_per_hour == 100
    assert later_summary.projected_end == 16_800
    assert later_data.projection == charts.Line(
        (later_now, 2_400.0), (cycle_start + timedelta(days=7), 16_800.0),
    )


def test_render_html_adds_exact_antigravity_history_card(store, paths):
    cycle_start = monday_cycle(NOW)
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("antigravity", "antigravity", ledger.REQUEST, "prev", cycle_start - timedelta(days=1),
              model="gemini-pro", total_tokens=2_000),
        Event("antigravity", "antigravity", ledger.REQUEST, "current", NOW - timedelta(hours=1),
              model="gemini-pro", total_tokens=1_000),
        Event("antigravity", "antigravity", ledger.REQUEST, "partner", NOW,
              model="claude-sonnet-partner", total_tokens=500),
    ])
    conn.close()

    html = render.render_html(store, now=NOW, usage_db=paths.usage_db)
    section = re.search(r'<section class="provider"><h2>Antigravity history</h2>.*?</section>', html).group(0)
    svg = re.search(r'<svg class="chart".*?</svg>', section).group(0)

    assert '<article class="card token-history-card" data-provider="antigravity">' in section
    assert "data-card-id" not in section
    assert '<span class="badge status-badge">exact tokens</span>' in section
    assert "cumulative tokens, two cycles (14d); bars: tokens per 6h (right axis)" in section
    assert "Cumulative tokens for 7-day (Antigravity), two cycles (14d)" in svg
    assert re.search(r'class="lbl"[^>]*>[^<]*%</text>', svg) is None
    assert 'class="lbl tok-lbl"' in svg
    assert 'class="tok-bar tok-s' in svg
    assert '<th>cumulative tokens</th>' in section
    assert "Cumulative exact tokens recorded locally per 7-day cycle" in section
    payload = json.loads(re.search(r'class="chart-data" data-for="c1">(.*?)</script>', section).group(1))
    assert payload["points"][-1]["v"] == "2K tokens"
    assert "tokens" in payload["points"][-1]["k"]


def test_render_html_omits_antigravity_history_without_exact_requests(store, paths):
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("antigravity", "antigravity", ledger.REQUEST, "legacy", NOW,
              model="gemini", total_tokens=9_999, input_tokens_inferred=9_999),
        Event("claude", "claude-code", ledger.REQUEST, "claude", NOW,
              model="claude-sonnet", total_tokens=100),
    ])
    conn.close()
    store.append([
        Sample(NOW, "antigravity", "7d", 42.0, NOW + timedelta(days=2), 10080, "legacy"),
    ])

    html = render.render_html(store, now=NOW, usage_db=paths.usage_db)
    assert "<h2>Antigravity history</h2>" not in html
    assert 'class="card token-history-card"' not in html

