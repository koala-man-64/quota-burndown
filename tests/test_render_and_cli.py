import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from quota_burndown import cli, install, render, statusline
from quota_burndown.store import Sample, Store

UTC = timezone.utc
NOW = datetime(2026, 9, 2, 23, 0, tzinfo=UTC)
RESET = NOW + timedelta(hours=2)


def seed(store):
    start = RESET - timedelta(minutes=300)
    samples = [
        Sample(start + timedelta(minutes=30), "claude", "5h", 8.0, RESET, 300, "api"),
        Sample(start + timedelta(minutes=120), "claude", "5h", 40.0, RESET, 300, "statusline"),
        Sample(NOW, "claude", "5h", 60.0, RESET, 300, "api"),
        Sample(NOW, "claude", "7d", 27.0, NOW + timedelta(days=1, hours=8), 10080, "api"),
        Sample(NOW - timedelta(hours=3), "codex", "7d", 95.0, NOW + timedelta(days=3), 10080, "rollout"),
        Sample(NOW, "codex", "7d", 99.0, NOW + timedelta(days=3), 10080, "rollout"),
        Sample(NOW, "codex", "5h", 0.0, None, 300, "rollout"),
    ]
    store.append(samples)


def test_render_html_contains_cards_and_charts(store):
    seed(store)
    html = render.render_html(store, now=NOW, warnings=["claude: test warning"])
    assert "<title>Quota Burndown</title>" in html
    assert html.count("<article") == 2  # Claude weekly, Codex weekly
    assert "status-over" in html and "5-hour session" not in html and "7-day (all models)" in html
    assert '<div class="history-grid">' in html and html.count('<section class="provider">') == 2
    assert html.index("<h2>Claude history</h2>") < html.index("<h2>Codex history</h2>")
    assert "claude: test warning" in html
    assert html.count('<figure class="chart-figure"') == 2 and html.count('<svg class="chart"') == 2
    assert html.count('data-domain-start=') == 2 and html.count('data-domain-end=') == 2
    assert html.count('class="pace"') == 2 and html.count('class="proj"') >= 1
    assert 'class="ideal"' not in html and 'class="reset"' not in html
    assert html.count('class="used"') >= 2 and html.count("<details") == 2
    assert 'class="range"' not in html and 'data-span="24h"' not in html and "quota-burndown.range" not in html
    payloads = re.findall(r'<script type="application/json" class="chart-data" data-for="c\d+">(.*?)</script>', html)
    assert len(payloads) == 2
    first = json.loads(payloads[0])
    assert first["points"] and {"x", "y", "t", "v"} <= set(first["points"][0]) and first["points"][-1]["v"] == "27%"
    assert first["reset"].startswith("resets ")
    assert html.count("<script>") == 1 and "src=" not in html and 'id="chart-tooltip"' in html
    assert html.count('<line class="crosshair" x1="48" y1="30" x2="48" y2="290.0"/>') == 2
    assert html.count('<line class="crosshair crosshair-y" x1="48" y1="290.0" x2="744" y2="290.0"/>') == 2
    assert "crossY.setAttribute('y1', p.y); crossY.setAttribute('y2', p.y)" in html
    assert "window reset" in html and "linear pace" in html


def test_live_snapshot_contains_all_data_and_preserves_controls_outside(store):
    seed(store)
    first = render.render_html(store, now=NOW, live=True)
    second = render.render_html(store, now=NOW + timedelta(minutes=31), live=True)
    assert f'data-generated-at="{NOW.isoformat()}"' in first
    assert f'data-generated-at="{(NOW + timedelta(minutes=31)).isoformat()}"' in second
    assert first.index('id="target-bar"') < first.index('id="dashboard-data"')
    assert first.index('id="dashboard-data"') < first.index('class="history-grid"')
    assert 'id="refresh-status"' in first
    assert 'http-equiv="refresh"' not in first
    assert "no recent quota observation" in second


def test_empty_live_page_can_initialize_charts_after_first_observation(store):
    html = render.render_html(store, now=NOW, live=True)
    assert 'id="chart-tooltip"' in html
    assert "dashboard:updated" in html


def test_render_collapses_legacy_gpt_versions_and_shows_spark_weekly(store):
    weekly_reset = NOW + timedelta(days=3)
    store.append([
        Sample(NOW - timedelta(minutes=5), "codex", "7d:gpt-5.6", 27.0, weekly_reset, 10080, "rollout"),
        Sample(NOW, "codex", "7d:gpt-6", 28.0, weekly_reset, 10080, "rollout"),
        Sample(NOW, "codex", "5h:gpt-5.6", 9.0, NOW + timedelta(hours=2), 300, "rollout"),
        Sample(NOW, "codex", "5h:spark", 12.0, NOW + timedelta(hours=2), 300, "rollout"),
        Sample(NOW, "codex", "7d:spark", 50.0, NOW + timedelta(days=4), 10080, "rollout"),
        Sample(NOW, "codex", "10080m:Codex", 28.0, weekly_reset, 10080, "app-server"),
        Sample(NOW, "codex", "300m:Codex_bengalfox", 12.0, NOW + timedelta(hours=2), 300, "app-server"),
        Sample(NOW, "codex", "10080m:Codex_bengalfox", 50.0, NOW + timedelta(days=4), 10080, "app-server"),
    ])

    html = render.render_html(store, now=NOW)

    assert html.count("<article") == 2
    assert html.count("<h3>7-day (Codex)</h3>") == 1
    assert "5-hour session" not in html
    assert html.count("<h3>7-day (Spark)</h3>") == 1
    assert "<h2>Codex Spark history</h2>" in html
    assert "7-day (GPT-5.6)" not in html and "7-day (GPT-6)" not in html
    assert "7-day (Fable)" not in html  # the Fable slot belongs to Claude, not to a Codex-only store


def test_render_with_only_five_hour_history_has_no_chart_ui(store):
    store.append([
        Sample(NOW - timedelta(minutes=10), "codex", "5h:spark", 0, NOW + timedelta(hours=4, minutes=50), 300, "app-server"),
        Sample(NOW - timedelta(minutes=5), "codex", "5h:spark", 0, NOW + timedelta(hours=4, minutes=55), 300, "app-server"),
        Sample(NOW, "codex", "5h:spark", 0, NOW + timedelta(hours=5), 300, "app-server"),
    ])

    html = render.render_html(store, now=NOW)

    assert html.count("<article") == 0
    assert "No historical charts to show." in html
    assert 'class="legend"' not in html and 'id="chart-tooltip"' not in html
    assert '<svg class="chart"' not in html and 'class="chart-data"' not in html


def test_claude_aliases_keep_weekly_history_without_rewriting_store(store):
    store.append([
        Sample(NOW - timedelta(hours=9), "claude", "5h", 13, NOW - timedelta(hours=7), 300, "desktop"),
        Sample(NOW - timedelta(hours=8), "claude", "300m:claude", 27, NOW - timedelta(hours=7), 300, "desktop-history"),
        Sample(NOW - timedelta(minutes=30), "claude", "5h", 100, RESET, 300, "desktop"),
        Sample(NOW, "claude", "300m:claude", 0, None, 300, "desktop-history"),
        Sample(NOW - timedelta(minutes=30), "claude", "7d", 24, RESET, 10080, "desktop"),
        Sample(NOW, "claude", "10080m:Claude", 25, RESET, 10080, "desktop-history"),
    ])
    raw_before = store.paths.samples.read_bytes(), store.paths.latest.read_bytes()
    html = render.render_html(store, now=NOW)
    assert html.count("<article") == 1
    assert "5-hour session" not in html
    assert html.count("<h3>7-day (all models)</h3>") == 1
    assert "300m (Claude)" not in html and "10080m (Claude)" not in html
    cards = re.findall(r"<article.*?</article>", html, re.S)
    assert '<div class="stats"><div><b>25%</b>' in cards[0]
    chart = re.search(r'<script type="application/json" class="chart-data" data-for="c1">(.*?)</script>', html)
    points = json.loads(chart.group(1))["points"]
    assert {p["v"] for p in points} == {"24%", "25%"}
    assert raw_before == (store.paths.samples.read_bytes(), store.paths.latest.read_bytes())


def test_cli_quota_backfill_respects_since_days_and_rescan(paths, monkeypatch, tmp_path, capsys):
    import os
    import time

    from test_codex_provider import event, turn, write_rollout

    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    recent = home / "sessions" / "2026" / "09" / "02" / "rollout-2026-09-02T10-00-00-a.jsonl"
    old = home / "archived_sessions" / "rollout-old.jsonl"
    write_rollout(recent, [turn("2026-09-02T09:59:00Z", "gpt-5.6-sol"), event("2026-09-02T10:00:00Z", 10)])
    write_rollout(old, [turn("2026-06-08T09:59:00Z", "gpt-5.3-codex-spark"), event("2026-06-08T10:00:00Z", 50)])
    stamp = time.time() - 40 * 86400
    os.utime(old, (stamp, stamp))

    assert cli.main(["--home", str(paths.home), "backfill", "--since-days", "30"]) == 0
    assert '"files_scanned": 1' in capsys.readouterr().out
    assert set(Store(paths).latest()) == {"codex:7d:codex"}
    assert cli.main(["--home", str(paths.home), "backfill", "--since-days", "30"]) == 0
    assert '"files_scanned": 0' in capsys.readouterr().out  # state says the file is already read
    assert cli.main(["--home", str(paths.home), "backfill", "--since-days", "30", "--rescan"]) == 0
    text = capsys.readouterr().out
    assert "forgot the Codex quota scan state" in text and '"files_scanned": 1' in text
    assert cli.main(["--home", str(paths.home), "backfill"]) == 0  # no range: everything, archive included
    assert set(Store(paths).latest()) == {"codex:7d:codex", "codex:7d:spark"}


def test_history_grid_has_one_cell_per_weekly_chart(store):
    weekly_reset = NOW + timedelta(days=3)
    store.append([
        Sample(NOW, "claude", "7d", 27.0, weekly_reset, 10080, "desktop"),
        Sample(NOW, "codex", "7d:codex", 28.0, weekly_reset, 10080, "app-server"),
        Sample(NOW, "codex", "7d:spark", 50.0, NOW + timedelta(days=4), 10080, "app-server"),
        # Historical Antigravity rows remaining in samples.jsonl are ignored.
        Sample(NOW, "antigravity", "7d:gemini", 35.0, weekly_reset, 10080, "ledger"),
    ])

    html = render.render_html(store, now=NOW)

    cells = re.findall(r'<section class="provider">.*?</section>', html, re.S)
    assert [re.search(r"<h2>(.*?) history</h2>", cell).group(1) for cell in cells] == ["Claude", "Codex", "Codex Spark"]
    assert all(cell.count("<article") == 1 for cell in cells)
    titles = [re.search(r"<h3>(.*?)</h3>", cell).group(1) for cell in cells]
    assert titles == ["7-day (all models)", "7-day (Codex)", "7-day (Spark)"]
    assert "Antigravity" not in html
    assert 'class="card unavailable"' not in html
    assert html.count('<figure class="chart-figure"') == 3
    assert html.count('class="chart-data" data-for="c') == 3
    # History cards stack in one column, and every card keeps the same stacked layout.
    assert ".history-grid{display:grid;grid-template-columns:minmax(0,1fr);" in html
    assert "nth-child(odd){grid-column:1/-1}" not in html and "quota-card (min-width:" not in html


def test_fable_readings_share_the_all_models_chart_when_present(store):
    weekly_reset = NOW + timedelta(days=3)
    store.append([
        Sample(NOW, "claude", "7d", 27.0, weekly_reset, 10080, "desktop"),
        Sample(NOW - timedelta(hours=6), "claude", "7d:fable", 40.0, weekly_reset, 10080, "api"),
        Sample(NOW, "claude", "7d:fable", 46.0, weekly_reset, 10080, "api"),
        Sample(NOW, "codex", "7d:codex", 28.0, weekly_reset, 10080, "app-server"),
    ])

    html = render.render_html(store, now=NOW)

    cells = re.findall(r'<section class="provider">.*?</section>', html, re.S)
    titles = [re.search(r"<h3>(.*?)</h3>", cell).group(1) for cell in cells]
    assert titles == ["7-day (all models)", "7-day (Codex)"]
    assert cells[0].count('<figure class="chart-figure"') == 1 and "Fable: 46% used" in cells[0]
    assert 'class="card unavailable"' not in html


def test_expired_window_is_labelled_as_awaiting_a_sample(store):
    from quota_burndown.model import current

    ended = NOW - timedelta(hours=8)
    store.append([
        Sample(ended - timedelta(days=6), "claude", "7d:fable", 20.0, ended, 10080, "api"),
        Sample(ended - timedelta(hours=30), "claude", "7d:fable", 74.0, ended, 10080, "api"),
    ])
    html = render.render_html(store, now=NOW)
    assert "7-day (Fable)" in html and "no reading for the new window yet" in html and "final use of that window" in html
    assert "window ended; awaiting a fresh sample" in html and "74%" in html
    assert html.count('class="pace"') == 0  # nothing to pace against until a reading for the new window arrives
    assert html.count('<figure class="chart-figure"') == 1
    assert 'data-span="14d"' in html
    lines = cli.status_lines(current(store.load(), store.latest(), NOW))
    assert lines == [f"Claude 7-day (Fable): previous window ended {render.fmt_local(ended)} at 74%; no reading for the new window yet"]


def test_window_titles():
    assert render.window_title("5h") == "5-hour session"
    assert render.window_title("7d:fable") == "7-day (Fable)"
    assert render.window_title("7d:gpt-5.6") == "7-day (GPT-5.6)"
    assert render.window_title("7d:codex") == "7-day (Codex)"
    assert render.window_title("5h:spark") == "5-hour session (Spark)"
    assert render.window_title("1d") == "1d"


def test_render_empty_store(store):
    html = render.render_html(store, now=NOW)
    assert "No historical charts to show." in html


def test_write_html(store, paths):
    seed(store)
    out = render.write_html(store, paths.html, now=NOW)
    assert out.exists() and out.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_statusline_displays_latest_and_never_writes(store):
    seed(store)
    before = (store.latest(), len(store.load()))
    payload = {"rate_limits": {"five_hour": {"used_percentage": 30, "resets_at": int((NOW + timedelta(hours=1)).timestamp())}, "seven_day": {"used_percentage": 10, "resets_at": int((NOW + timedelta(days=2)).timestamp())}}}
    line = statusline.run(json.dumps(payload), store, now=NOW, color=False)
    assert line.startswith("Claude 5h 60% p60 =0 · 7d 27% p81 ▼54") and "Codex" in line
    assert (store.latest(), len(store.load())) == before  # the payload on stdin is display input only
    assert "\x1b[" in statusline.run("", store, now=NOW, color=True)
    assert statusline.run("{not json", store, now=NOW, color=False).startswith("Claude")


def test_statusline_empty_store(store):
    assert "no samples" in statusline.run("{}", store, now=NOW)


def test_statusline_skips_ended_windows(store):
    store.append([Sample(NOW - timedelta(hours=1), "codex", "5h", 100.0, NOW - timedelta(minutes=30), 300, "rollout")])
    assert statusline.run("{}", store, now=NOW, color=False) == "quota: no active windows"
    store.append([Sample(NOW, "codex", "7d", 50.0, NOW + timedelta(days=3), 10080, "rollout")])
    line = statusline.run("{}", store, now=NOW, color=False)
    assert line.startswith("Codex 7d 50%") and "5h" not in line


def test_status_lines_text(store):
    seed(store)
    from quota_burndown.model import current

    out = cli.status_lines(current(store.load(), store.latest(), NOW))
    assert out[0].startswith("Claude 5-hour session: 60% used vs 60% pace")
    assert any("Codex 7-day (all models): 99% used" in line for line in out)
    assert any("no active window" in line for line in out)


def test_cli_status_json_and_render(paths, store, capsys, monkeypatch):
    monkeypatch.setattr(cli, "now_utc", lambda: NOW)
    seed(store)
    assert cli.main(["--home", str(paths.home), "status", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert {d["window"] for d in data} == {"5h", "7d"}
    assert cli.main(["--home", str(paths.home), "render"]) == 0
    assert paths.html.exists()
    out = paths.home / "elsewhere" / "page.html"
    assert cli.main(["--home", str(paths.home), "render", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("<!doctype html>")


def test_install_statusline_dry_run_apply_and_guard(tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "opus", "hooks": {}}), encoding="utf-8")
    msg = install.install_statusline(settings, apply=False)
    assert msg.startswith("would set statusLine")
    assert json.loads(settings.read_text(encoding="utf-8")) == {"model": "opus", "hooks": {}}
    msg = install.install_statusline(settings, apply=True)
    assert "statusLine set" in msg and "backup" in msg
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "opus" and "quota-burndown.py" in data["statusLine"]["command"]
    assert data["statusLine"]["refreshInterval"] == 60
    assert install.install_statusline(settings, apply=True).startswith("statusLine already installed")
    settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "other"}}), encoding="utf-8")
    assert install.install_statusline(settings, apply=True).startswith("skip: a different statusLine")
    assert "statusLine set" in install.install_statusline(settings, apply=True, force=True)
    assert "removed" in install.uninstall_statusline(settings, apply=True)
    assert "statusLine" not in json.loads(settings.read_text(encoding="utf-8"))


def test_install_codex_skill_substitutes_launcher(tmp_path):
    msg = install.install_codex_skill(tmp_path, apply=True)
    target = tmp_path / "skills" / "quota-burndown" / "SKILL.md"
    assert target.exists() and "written" in msg
    text = target.read_text(encoding="utf-8")
    assert "__QB_LAUNCHER__" not in text and "quota-burndown.py" in text
    assert install.install_codex_skill(tmp_path, apply=True).startswith("codex skill already installed")


def test_task_command_prefers_windowless_python():
    cmd = install.task_command()
    assert "quota-burndown.py" in cmd and cmd.endswith("collect --render --quiet")


def test_task_settings_allow_battery_and_catch_up():
    cmd = install.task_settings_command()
    script = cmd[-1]
    assert cmd[0] == "powershell" and "-NonInteractive" in cmd
    for switch in ("-AllowStartIfOnBatteries", "-DontStopIfGoingOnBatteries", "-StartWhenAvailable", "-MultipleInstances IgnoreNew", "New-TimeSpan -Minutes 10"):
        assert switch in script
    assert f"-TaskName '{install.TASK_NAME}'" in script
    dry = install.install_task(apply=False)
    assert dry.startswith("would run") and "Set-ScheduledTask" in dry


def test_render_usage_section(store, paths):
    from quota_burndown import ledger
    from quota_burndown.ledger import Event

    seed(store)
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("claude", "claude-code", ledger.PROMPT, "p1", NOW - timedelta(minutes=3), model="claude-fable-5-1", effort="xhigh"),
        Event(
            "claude", "claude-code", ledger.REQUEST, "r1", NOW - timedelta(minutes=2), model="claude-fable-5-1", effort="xhigh",
            input_tokens=10, cache_read_tokens=1000, cache_write_tokens=200, output_tokens=50, reasoning_tokens=1, total_tokens=1260,
        ),
        Event(
            "antigravity", "antigravity", ledger.REQUEST, "a1", NOW - timedelta(minutes=1), model="gemini-3.8-flash", effort="high",
            input_tokens=20, cache_read_tokens=5, output_tokens=5, total_tokens=30,
        ),
    ])
    conn.close()
    html = render.render_html(store, now=NOW, usage_db=paths.usage_db)
    assert "Token usage" in html and html.count('class="card usage-card') == 3
    assert "claude-fable-5-1 @ xhigh" in html and "no usage in 30 days" in html
    assert "Recent requests" in html and "Antigravity" in html and "gemini-3.8-flash" in html
    assert "src=" not in html
    assert "Token usage" not in render.render_html(store, now=NOW)


def test_token_slots_follow_model_names_and_fold_the_smallest_past_the_palette():
    few = {"b": 1, "a": 5, "c": 3}
    assert render.token_slots(few) == {"a": 1, "b": 2, "c": 3}
    many = {f"m{i}": 100 + i for i in range(render.TOKEN_SLOTS)} | {"m-tiny": 1, "z-big": 10_000}
    slots = render.token_slots(many)
    assert slots["m-tiny"] == 0 and slots["m0"] == 0 and slots["z-big"] == render.TOKEN_SLOTS - 1
    assert sorted(v for v in slots.values() if v) == list(range(1, render.TOKEN_SLOTS))


def test_render_usage_bars_on_secondary_axis(store, paths):
    from quota_burndown import ledger
    from quota_burndown.ledger import Event

    seed(store)
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("claude", "claude-code", ledger.REQUEST, "r1", NOW, model="claude-opus-5", total_tokens=1_000_000),
        Event("claude", "claude-code", ledger.REQUEST, "r3", NOW, model="claude-sonnet-5", total_tokens=500_000),
        Event("claude", "claude-code", ledger.REQUEST, "r2", NOW - timedelta(minutes=20), model="gpt-oss-20b-48k", total_tokens=9_000_000),
        Event("antigravity", "antigravity", ledger.REQUEST, "a1", NOW - timedelta(minutes=10), model="gemini-3.8-flash", input_tokens_inferred=5),
    ])
    conn.close()

    html = render.render_html(store, now=NOW, usage_db=paths.usage_db)

    claude_card, codex_card = html.split("<article")[1:3]
    rects = re.findall(r'<rect class="tok-bar (tok-\w+)"[^>]*><title>([^<]*)</title>', claude_card)
    assert rects == [
        ("tok-s1", f"claude-opus-5: 1.0M of 1.5M tokens, {rects[0][1].split(', ', 1)[1]}"),
        ("tok-s2", f"claude-sonnet-5: 500K of 1.5M tokens, {rects[0][1].split(', ', 1)[1]}"),
    ]
    assert "<td>1,500,000</td><td>claude-opus-5 1,000,000, claude-sonnet-5 500,000</td>" in claude_card
    assert '<li><i class="tok-s1"></i>claude-opus-5: 1.0M</li><li><i class="tok-s2"></i>claude-sonnet-5: 500K</li>' in claude_card
    assert ".tok-s1{fill:var(--tok-1)}" in html and html.count("--tok-7:") == 2  # light and dark palette
    assert 'class="lbl tok-lbl"' in claude_card and ">2M</text>" in claude_card and ">500K</text>" in claude_card
    assert "bars: tokens per 6h (right axis)" in claude_card and "<summary>tokens per 6h</summary>" in claude_card
    assert 'class="tok-bar"' not in codex_card and "tok-lbl" not in codex_card and "bars: tokens" not in codex_card and "tok-legend" not in codex_card
    payload = json.loads(re.search(r'class="chart-data" data-for="c1">(.*?)</script>', html).group(1))
    hover = payload["points"][-1]["k"]
    assert hover.startswith("1.5M tokens ") and hover.endswith("(claude-opus-5 1.0M, claude-sonnet-5 500K)")
    assert "tokens per interval by model (right axis)" in html
    assert 'class="tok-bar"' not in render.render_html(store, now=NOW)


def test_chart_usage_excludes_antigravity_partner_models_from_quota_charts(paths):
    from quota_burndown import ledger
    from quota_burndown.ledger import Event

    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("claude", "claude-code", ledger.REQUEST, "claude", NOW, model="claude-sonnet-5", total_tokens=10),
        Event("antigravity", "antigravity", ledger.REQUEST, "partner", NOW,
              model="claude-sonnet-5", total_tokens=999_999),
        Event("codex", "codex-desktop", ledger.REQUEST, "codex", NOW, model="gpt-6", total_tokens=20),
    ])
    conn.close()

    burndowns = [
        render.Burndown("claude", "7d", 10080, NOW, 0, "idle"),
        render.Burndown("codex", "7d", 10080, NOW, 0, "idle"),
    ]
    rows = render.chart_usage(paths.usage_db, NOW, burndowns)
    assert rows is not None
    assert {(model, tokens) for _, model, tokens in rows} == {("claude-sonnet-5", 10), ("gpt-6", 20)}


def test_history_and_daily_charts_draw_a_model_in_the_same_color(store, paths):
    from quota_burndown import ledger
    from quota_burndown.ledger import Event

    seed(store)
    conn = ledger.connect(paths.usage_db)
    ledger.upsert(conn, [
        Event("claude", "claude-code", ledger.REQUEST, "r1", NOW, model="claude-opus-5", total_tokens=1_000_000),
        Event("claude", "claude-code", ledger.REQUEST, "r2", NOW, model="claude-sonnet-5", total_tokens=500_000),
        # Sorts first among the provider's models, so per-chart slot orders would disagree.
        Event("claude", "claude-code", ledger.REQUEST, "r3", NOW - timedelta(minutes=20), model="aaa-review", total_tokens=9_000),
    ])
    conn.close()

    html = render.render_html(store, now=NOW, usage_db=paths.usage_db)
    claude_card = html.split("<article")[1]
    daily = html[html.index('<section class="model-tokens">'):]
    for model in ("claude-opus-5", "claude-sonnet-5"):
        slot = re.search(rf'<li><i class="(tok-\w+)"></i>{model}:', claude_card).group(1)
        assert f'<li><i class="{slot}"></i>{model}:' in daily
        assert re.search(rf'<rect class="tok-bar {slot}"[^>]*><title>[^<]*{model}:', daily)
    assert 'style="background:' not in daily


def test_cli_usage_round_trip(paths, monkeypatch, tmp_path, capsys):
    import pytest
    from test_usage_claude import make_home

    home, _, _, _ = make_home(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path / "missing-antigravity"))
    monkeypatch.setenv("QUOTA_BURNDOWN_CLAUDE_DESKTOP_HISTORY", str(tmp_path / "missing-desktop.json"))
    assert cli.main(["--home", str(paths.home), "collect", "--provider", "claude", "--usage-since-days", "3650", "--quiet"]) == 0
    args = ["--home", str(paths.home), "usage", "--days", "3650", "--by", "provider,model_effort", "--json", str(tmp_path / "u.json"), "--csv", str(tmp_path / "u.csv")]
    assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "claude claude-fable-5-1 @ xhigh" in out and "wrote 7 rows" in out
    data = json.loads((tmp_path / "u.json").read_text(encoding="utf-8"))
    assert len(data["rows"]) == 7 and (tmp_path / "u.csv").exists()
    assert cli.main(["--home", str(paths.home), "status"]) == 0 and "page:" in capsys.readouterr().out
    assert cli.main(["--home", str(paths.home), "where"]) == 0 and "usage db:" in capsys.readouterr().out
    assert cli.main(["--home", str(paths.home), "backfill", "--usage", "--provider", "claude", "--rescan"]) == 0
    out = capsys.readouterr().out
    assert "forgot 3 scan records" in out and '"files_parsed": 3' in out and paths.html.exists()
    assert cli.main(["--home", str(paths.home), "collect", "--provider", "claude", "--no-usage", "--quiet"]) == 0

    assert cli.main(["--home", str(paths.home), "collect", "--provider", "antigravity"]) == 0
    assert '"files_seen": 0' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["--home", str(paths.home), "usage", "--by", "bogus"])


def test_render_html_with_reset_credits(store, monkeypatch):
    weekly_reset = NOW + timedelta(days=5)
    store.append([
        Sample(NOW - timedelta(days=2), "codex", "7d", 20.0, weekly_reset, 10080, "app-server"),
        Sample(NOW, "codex", "7d", 80.0, weekly_reset, 10080, "app-server"),
    ])
    reset_file = store.paths.home / "reset_credits.json"
    reset_file.write_text(json.dumps({
        "codex": [
            {"id": "c1", "expires_at": (weekly_reset + timedelta(days=2)).isoformat()},
            {"id": "c2", "expires_at": (weekly_reset + timedelta(days=3)).isoformat()},
        ]
    }), encoding="utf-8")
    monkeypatch.setenv("QUOTA_BURNDOWN_HOME", str(store.paths.home))

    capacity = {
        "provider_groups": [{
            "provider": "codex",
            "label": "Codex",
            "limits": [{
                "id": "codex:primary",
                "label": "Codex 7d",
                "pool_id": "codex-pool",
                "models": ["gpt-5.6-sol"],
                "reset_credits": [{"id": "c1", "expires_at": (weekly_reset + timedelta(days=2)).isoformat()}],
                "window": {
                    "used_pct": 80,
                    "remaining_pct": 20,
                    "usable_pct": 10,
                    "resets_at": weekly_reset.isoformat(),
                    "freshness": "fresh",
                }
            }]
        }]
    }

    html = render.render_html(store, now=NOW, capacity=capacity)
    assert 'class="pace-reset"' in html
    assert 'class="proj-reset"' in html
    assert 'class="reset-marker"' in html
    assert 'class="reset-strip"' in html
    assert 'class="badge reset-badge"' in html
    assert "reset credit" in html
    assert "even pace (with resets)" in html
    assert "projection (with resets)" in html

def test_render_says_when_no_reset_credits_are_left(store, monkeypatch):
    """A reported zero has to be visible; omitting it is how a used credit went unnoticed."""
    weekly_reset = NOW + timedelta(days=5)
    store.append([
        Sample(NOW - timedelta(days=2), "codex", "7d", 20.0, weekly_reset, 10080, "app-server"),
        Sample(NOW, "codex", "7d", 80.0, weekly_reset, 10080, "app-server"),
    ])
    home = store.paths.home
    monkeypatch.setenv("QUOTA_BURNDOWN_HOME", str(home))
    (home / "capacity.json").write_text(json.dumps({"pools": [
        {"provider": "codex", "limit_id": "codex", "reset_credits": [], "reset_credits_known": True},
    ]}), encoding="utf-8")
    (home / "reset_credits.json").write_text(json.dumps({"codex": [
        {"id": "stale", "expires_at": (weekly_reset + timedelta(days=2)).isoformat()},
    ]}), encoding="utf-8")
    capacity = {"provider_groups": [{"provider": "codex", "label": "Codex", "limits": [{
        "id": "codex:primary", "label": "Codex 7d", "pool_id": "codex-pool", "models": ["gpt-6"],
        "reset_credits": [], "reset_credits_known": True,
        "window": {"used_pct": 80, "remaining_pct": 20, "usable_pct": 10,
                   "resets_at": weekly_reset.isoformat(), "freshness": "fresh"},
    }]}]}
    html = render.render_html(store, now=NOW, capacity=capacity)
    assert "no reset credits left" in html
    assert "reset credit available" not in html
    assert 'class="proj-reset"' not in html


def test_render_html_is_one_self_contained_view(store):
    seed(store)
    html = render.render_html(store, now=NOW)
    assert "<main>" in html
    assert 'role="tablist"' not in html and 'role="tabpanel"' not in html
    assert "<iframe" not in html
    assert "src=" not in html
    assert html.count("<script>") == 1


def test_render_html_includes_dark_mode_toggle(store):
    seed(store)
    html = render.render_html(store, now=NOW)
    assert '<meta name="color-scheme" content="light dark"><script id="theme-init">' in html
    assert "color-scheme:light dark" in html
    assert ':root:has(> head > meta[name="color-scheme"][content="dark"])' in html
    assert ':root:has(> head > meta[name="color-scheme"][content="light"])' in html
    assert "@supports (color: light-dark(white, black))" in html
    assert 'id="theme-toggle"' in html
    assert "Switch to dark theme" in html
    assert "Switch to light theme" in html
    assert 'id="theme-script"' in html


def test_theme_toggle_script_behavior():
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for the theme toggle JS regression")

    harness = r"""
let sysDark = false;
let mqListener = null;
let storageListener = null;
let blocked = false;
const store = new Map();
const localStorage = {
  getItem(k) { if (blocked) throw new Error('blocked'); return store.has(k) ? store.get(k) : null; },
  setItem(k, v) { if (blocked) throw new Error('blocked'); store.set(k, String(v)); },
  removeItem(k) { if (blocked) throw new Error('blocked'); store.delete(k); }
};
const meta = {
  content: 'light dark',
  getAttribute(k) { return k === 'content' ? this.content : null; },
  setAttribute(k, v) { if (k === 'content') this.content = v; }
};
const docEl = {
  attrs: {},
  style: {},
  setAttribute(k, v) { this.attrs[k] = v; },
  removeAttribute(k) { delete this.attrs[k]; }
};
const btn = {
  addEventListener(ev, fn) { this['on_' + ev] = fn; },
  click() { this.on_click(); }
};
const window = {
  matchMedia() {
    return {
      get matches() { return sysDark; },
      addEventListener(ev, fn) { if (ev === 'change') mqListener = fn; }
    };
  },
  addEventListener(ev, fn) { if (ev === 'storage') storageListener = fn; }
};
const document = {
  documentElement: docEl,
  querySelector(sel) { return sel === 'meta[name="color-scheme"]' ? meta : null; },
  getElementById(id) { return id === 'theme-toggle' ? btn : null; }
};
""" + render.THEME_SCRIPT + r"""
const out = [];
// 1. OS light -> user clicks toggle -> overrides to dark and stores 'dark'
btn.click();
out.push({step: 1, meta: meta.content, stored: store.get('color-scheme') || null, theme: docEl.attrs['data-theme'] || null});
// 2. OS changes to dark -> stored 'dark' is kept (not cleared retroactively)
sysDark = true;
if (mqListener) mqListener();
out.push({step: 2, meta: meta.content, stored: store.get('color-scheme') || null});
// 3. OS changes back to light -> stays dark
sysDark = false;
if (mqListener) mqListener();
out.push({step: 3, meta: meta.content, stored: store.get('color-scheme') || null});
// 4. User clicks toggle -> target is light (matches OS light), so stored override is removed and meta returns to 'light dark'
btn.click();
out.push({step: 4, meta: meta.content, stored: store.get('color-scheme') || null, theme: docEl.attrs['data-theme'] || null});
// 5. Blocked localStorage still applies theme to page
blocked = true;
btn.click();
out.push({step: 5, meta: meta.content, theme: docEl.attrs['data-theme'] || null});
// 6. Cross-tab storage event updates page
storageListener({key: 'color-scheme', newValue: 'light'});
out.push({step: 6, meta: meta.content, theme: docEl.attrs['data-theme'] || null});
console.log(JSON.stringify(out));
"""
    result = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    steps = json.loads(result.stdout)
    assert steps[0] == {"step": 1, "meta": "dark", "stored": "dark", "theme": "dark"}
    assert steps[1] == {"step": 2, "meta": "dark", "stored": "dark"}
    assert steps[2] == {"step": 3, "meta": "dark", "stored": "dark"}
    assert steps[3] == {"step": 4, "meta": "light dark", "stored": None, "theme": None}
    assert steps[4] == {"step": 5, "meta": "dark", "theme": "dark"}
    assert steps[5] == {"step": 6, "meta": "light", "theme": "light"}


def test_stale_reading_withholds_pace_verdict_and_names_collector_issue(store):
    weekly_reset = NOW + timedelta(days=3)
    store.append([
        Sample(NOW - timedelta(hours=22), "claude", "7d", 80.0, weekly_reset, 10080, "oauth-usage"),
        Sample(NOW - timedelta(hours=21), "claude", "7d", 93.0, weekly_reset, 10080, "oauth-usage"),
        Sample(NOW - timedelta(hours=1), "codex", "7d", 20.0, weekly_reset, 10080, "app-server"),
        Sample(NOW, "codex", "7d", 30.0, weekly_reset, 10080, "app-server"),
    ])
    capacity = {"collector_health": {
        "claude": {"state": "watching", "last_error": None},
        "claude_oauth": {"state": "unavailable", "last_error": "sign-in token expired"},
        "codex": {"state": "healthy", "last_error": None},
    }}
    html = render.render_html(store, now=NOW, capacity=capacity)
    claude, codex = re.findall(r'<article class="card[^"]*".*?</article>', html, re.S)
    assert 'class="card status-stale stale"' in claude and 'data-std-status="stale"' in claude
    assert "stale reading, 21h" in claude and "over pace" not in claude
    assert "no projection from a stale reading" in claude and "hits 100%" not in claude
    assert "93%</b><span>used as of" in claude and "(sign-in token expired)" in claude
    assert "status-stale" not in codex and "stale reading" not in codex
    assert "stdStatus === 'stale'" in html  # target mode leaves frozen cards alone


def test_stale_exhausted_and_expired_cards_keep_their_status(store):
    store.append([
        Sample(NOW - timedelta(hours=2), "claude", "7d", 100.0, NOW + timedelta(days=2), 10080, "oauth-usage"),
        Sample(NOW - timedelta(days=2), "codex", "7d", 40.0, NOW - timedelta(hours=1), 10080, "app-server"),
    ])
    html = render.render_html(store, now=NOW)
    assert "status-stale" not in html
    assert "budget exhausted" in html and "window ended" in html


def _claude_weekly(store, now, fable, *, main=30.0, fable_ts=None, fable_reset=None):
    """Both weekly limits as the service stores them, one reading an hour for six hours."""
    reset = now + timedelta(days=2)
    rows = []
    for hour in range(6, -1, -1):
        ts = now - timedelta(hours=hour)
        rows.append(Sample(ts, "claude", "10080m:claude", main - hour, reset, 10080, "oauth-usage"))
        if fable is not None and (fable_ts is None or ts <= fable_ts):
            rows.append(Sample(ts, "claude", "10080m:fable", max(0.0, fable - hour), fable_reset or reset, 10080, "oauth-usage"))
    store.append(rows)


def _claude_cards(html):
    return re.findall(r'<article class="card [^>]*data-provider="claude".*?</article>', html, re.S)


def test_fable_weekly_is_a_second_line_in_the_all_models_chart(store):
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    _claude_weekly(store, now, 12.0)
    cards = _claude_cards(render.render_html(store, now=now))
    assert len(cards) == 1
    card = cards[0]
    lines = {css: re.findall(rf'<path class="{css}" d="([^"]+)"', card) for css in ("used", "used used-2")}
    assert [len(paths) for paths in lines.values()] == [1, 1]
    last_y = {css: float(paths[0].split()[-1]) for css, paths in lines.items()}
    # The plot is 260 units tall from y=30, so each line must end at its own percentage.
    assert last_y == {"used": pytest.approx(30 + 260 * 0.70, abs=0.1), "used used-2": pytest.approx(30 + 260 * 0.88, abs=0.1)}
    assert ">All models 30%</text>" in card and ">Fable 12%</text>" in card
    assert "All models: 30% used" in card and "Fable: 12% used" in card
    points = json.loads(re.search(r'class="chart-data"[^>]*>(.*?)</script>', card, re.S).group(1))["points"]
    assert points[-1]["v"] == "All models 30% · Fable 12%"
    # The card's own figures stay those of the all-models limit.
    assert 'data-window="7d"' in card and 'data-used="30.00"' in card


def test_claude_chart_without_fable_readings_is_unchanged(store):
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    _claude_weekly(store, now, None)
    (card,) = _claude_cards(render.render_html(store, now=now))
    assert "used-2" not in card and "line-legend" not in card and "Fable" not in card
    assert ">30%</text>" in card


def test_fable_line_does_not_pass_off_an_old_reading_as_current(store):
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    _claude_weekly(store, now, 12.0, fable_ts=now - timedelta(hours=3))
    (card,) = _claude_cards(render.render_html(store, now=now))
    assert re.search(r"Fable: 9% used as of \w{3} \d\d:\d\d", card)
    points = json.loads(re.search(r'class="chart-data"[^>]*>(.*?)</script>', card, re.S).group(1))["points"]
    assert points[-1]["v"] == "30%"


def test_close_line_labels_do_not_overlap(store):
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
    for fable in (30.0, 29.0, 31.0):
        store.paths.samples.unlink(missing_ok=True)
        store.paths.latest.unlink(missing_ok=True)
        _claude_weekly(store, now, fable)
        (card,) = _claude_cards(render.render_html(store, now=now))
        ys = [float(y) for y in re.findall(r'<text class="end-lbl[^"]*" x="[^"]+" y="([^"]+)"', card)]
        assert len(ys) == 2 and abs(ys[0] - ys[1]) >= 20
