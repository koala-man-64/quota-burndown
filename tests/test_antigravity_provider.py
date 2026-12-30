"""Tests for the agy CLI Antigravity quota provider and poller."""
from __future__ import annotations

import json
import subprocess
import threading
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from quota_burndown import integrations
from quota_burndown.capacity import CapacityState
from quota_burndown.model import current
from quota_burndown.providers import antigravity
from quota_burndown.store import Sample

NOW = datetime(2026, 12, 9, 16, 20, 0, tzinfo=timezone.utc)

SAMPLE_PAYLOAD = {
    "conversation_id": "",
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Models within this group: Gemini 4 Neon, Gemini 4 Carbon",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.01718263328075409,
                            "reset_time": "2026-12-12T22:55:00Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.9771174192428589,
                            "reset_time": "2026-12-09T20:44:38Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Models within this group: Claude Opus 5.5",
                    "buckets": [
                        {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                        {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                    ],
                },
            ],
        },
    },
}


def test_observations_from_usage_parses_gemini_windows():
    obs = antigravity.observations_from_usage(SAMPLE_PAYLOAD, account_scope="acct-local", observed_at=NOW)
    assert len(obs) == 2
    by_window = {o.window: o for o in obs}
    weekly = by_window["10080m"]
    five_h = by_window["300m"]

    assert weekly.provider == "antigravity"
    assert weekly.limit_id == "gemini"
    assert weekly.source == "agy-cli"
    assert weekly.used_pct == pytest.approx(98.28)
    assert weekly.resets_at == datetime(2026, 12, 12, 22, 55, 0, tzinfo=timezone.utc)
    assert weekly.models == ("Gemini 4 Neon", "Gemini 4 Carbon")
    assert weekly.complete_snapshot is True

    assert five_h.used_pct == pytest.approx(2.29)
    assert five_h.resets_at == datetime(2026, 12, 9, 20, 44, 38, tzinfo=timezone.utc)


def test_fetch_parses_cli_json_and_handles_errors(tmp_path):
    fake = tmp_path / "agy.exe"
    fake.write_text("", encoding="utf-8")

    ok = subprocess.CompletedProcess([str(fake), "usage", "--json"], 0, stdout=json.dumps(SAMPLE_PAYLOAD), stderr="")
    with patch("quota_burndown.providers.antigravity.subprocess.run", return_value=ok) as run_mock:
        assert antigravity.fetch(binary=str(fake))["status"] == "SUCCESS"
        assert antigravity.DEFAULT_TIMEOUT_S == 60.0
        _, kwargs = run_mock.call_args
        assert kwargs["timeout"] == 60.0
        assert kwargs["stdin"] is subprocess.DEVNULL

    with patch(
        "quota_burndown.providers.antigravity.subprocess.run",
        side_effect=subprocess.TimeoutExpired([str(fake), "usage", "--json"], 60.0),
    ):
        with pytest.raises(antigravity.Unavailable, match="timed out after 60s"):
            antigravity.fetch(binary=str(fake))

    bad = subprocess.CompletedProcess([str(fake), "usage", "--json"], 1, stdout="", stderr="not signed in")
    with patch("quota_burndown.providers.antigravity.subprocess.run", return_value=bad):
        with pytest.raises(antigravity.Unavailable, match="not signed in"):
            antigravity.fetch(binary=str(fake))

    with patch("quota_burndown.providers.antigravity.find_agy_cli", return_value=None):
        with pytest.raises(antigravity.Unavailable, match="agy CLI not found"):
            antigravity.fetch()


def test_capacity_state_and_model_accept_agy_cli_and_ignore_legacy(tmp_path):
    state = CapacityState(tmp_path, clock=lambda: NOW)
    obs = antigravity.observations_from_usage(SAMPLE_PAYLOAD, account_scope="acct-local", observed_at=NOW)
    assert state.ingest(obs) is True
    snap = state.publish()

    assert snap["provider_states"]["antigravity"] == "observed"
    ag_group = next(g for g in snap["provider_groups"] if g["provider"] == "antigravity")
    assert [lim["window"]["used_pct"] for lim in ag_group["limits"]] == [pytest.approx(2.29), pytest.approx(98.28)]
    assert all(lim["window"]["freshness"] == "fresh" for lim in ag_group["limits"])

    samples = [
        Sample(NOW, "antigravity", "10080m:gemini", 98.28, datetime(2026, 12, 12, 22, 55, 0, tzinfo=timezone.utc), 10080, "agy-cli"),
        Sample(NOW, "antigravity", "7d:gemini", 94.0, datetime(2026, 12, 12, 22, 55, 0, tzinfo=timezone.utc), 10080, "ledger"),
    ]
    bds = current(samples, {s.key: s for s in samples}, NOW)
    assert len(bds) == 1
    assert bds[0].provider == "antigravity"
    assert bds[0].window == "7d:gemini"
    assert bds[0].used == pytest.approx(98.28)


def test_run_antigravity_publishes_and_reports_health():
    stop = threading.Event()
    published = []
    health_events = []

    def publish(items):
        published.extend(items)
        stop.set()

    def health(provider, state, error=None):
        health_events.append((provider, state, error))

    integrations.run_antigravity(stop, publish, health, fetch=lambda: SAMPLE_PAYLOAD)
    assert len(published) == 2
    assert ("antigravity", "healthy", None) in health_events
