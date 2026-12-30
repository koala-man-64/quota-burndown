"""Antigravity live quota provider via the official `agy usage --json` CLI."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any

from ..capacity import Observation
from ..store import Sample
from ..util import now_utc, parse_iso

PROVIDER = "antigravity"
SOURCE = "agy-cli"
# Cold-starting `agy usage --json` boots and tears down an embedded language server
# (~10-13s warm, >30s cold under memory pressure); the poller runs on its own 5-min thread.
DEFAULT_TIMEOUT_S = 60.0
_WINDOW_MINUTES = {"5h": 300, "weekly": 10080, "7d": 10080}


class Unavailable(Exception):
    """The `agy` CLI is missing, unauthenticated, or returned an unusable payload."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def find_agy_cli() -> str | None:
    """Locate the `agy` CLI binary, checking env override, PATH, and Windows default install."""
    override = os.environ.get("QUOTA_BURNDOWN_AGY_BIN")
    if override:
        path = Path(override).expanduser()
        return str(path) if path.is_file() else None
    found = shutil.which("agy")
    if found:
        return found
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidate = Path(local) / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def fetch(binary: str | None = None, timeout: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """Run `agy usage --json` and return the parsed JSON object."""
    exe = binary or find_agy_cli()
    if not exe:
        raise Unavailable("agy CLI not found; install from https://antigravity.google/cli/install.ps1")
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "stdin": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run([exe, "usage", "--json"], **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise Unavailable(f"agy usage timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise Unavailable(f"failed to run agy CLI ({exc.__class__.__name__})") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[0][:160] if detail else f"exit code {proc.returncode}"
        raise Unavailable(f"agy usage failed: {msg}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise Unavailable("agy usage returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise Unavailable("agy usage returned unexpected payload")
    status = data.get("status")
    if status is not None and str(status).upper() != "SUCCESS":
        raise Unavailable(f"agy usage returned status {status!r}")
    return data


def _group_models(description: Any) -> tuple[str, ...]:
    text = str(description or "").strip()
    prefix = "Models within this group:"
    if not text.lower().startswith(prefix.lower()):
        return ()
    raw = text[len(prefix):]
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def observations_from_usage(
    data: dict[str, Any],
    *,
    account_scope: str = "local",
    observed_at: datetime | None = None,
) -> list[Observation]:
    """Parse `agy usage --json` output into Gemini capacity Observations."""
    if not isinstance(data, dict):
        return []
    command = data.get("command")
    payload = command.get("data") if isinstance(command, dict) else None
    if not isinstance(payload, dict):
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        return []

    now = observed_at or now_utc()
    out: list[Observation] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = str(group.get("name") or group.get("displayName") or "").lower()
        models = _group_models(group.get("description"))
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = str(bucket.get("id") or bucket.get("bucketId") or "").lower()
            window_kind = str(bucket.get("window") or "").lower()
            if "gemini" in bucket_id or ("gemini" in group_name and "3p" not in bucket_id):
                limit_id = "gemini"
            else:
                continue

            minutes = _WINDOW_MINUTES.get(window_kind)
            if minutes is None:
                if "5h" in bucket_id:
                    minutes = 300
                elif "weekly" in bucket_id or "7d" in bucket_id:
                    minutes = 10080
                else:
                    continue

            remaining = bucket.get("remaining_fraction")
            if remaining is None:
                remaining = bucket.get("remainingFraction")
            used_pct = None
            if remaining is not None and not isinstance(remaining, bool):
                try:
                    frac = float(remaining)
                    used_pct = round(max(0.0, min(100.0, (1.0 - frac) * 100.0)), 2)
                except (TypeError, ValueError):
                    pass

            reset_raw = bucket.get("reset_time") or bucket.get("resetTime")
            resets_at = parse_iso(reset_raw) if isinstance(reset_raw, str) else None
            out.append(
                Observation(
                    provider=PROVIDER,
                    account_scope=account_scope,
                    limit_id=limit_id,
                    window=f"{minutes}m",
                    window_min=minutes,
                    used_pct=used_pct,
                    resets_at=resets_at,
                    observed_at=now,
                    received_at=now,
                    source=SOURCE,
                    reset_provenance="reported" if resets_at else "unknown",
                    models=models,
                    mapping_confidence="reported",
                    complete_snapshot=True,
                    observation_time_provenance="polled",
                )
            )
    return out


def collect(binary: str | None = None, *, timeout: float = DEFAULT_TIMEOUT_S) -> tuple[list[Sample], list[str], dict]:
    """One-shot CLI collection returning `(samples, warnings, stats)`."""
    try:
        data = fetch(binary=binary, timeout=timeout)
    except Unavailable as exc:
        return [], [f"antigravity: {exc.reason}"], {"ok": False}
    obs = observations_from_usage(data)
    samples = [
        Sample(o.observed_at, o.provider, f"{o.window}:{o.limit_id}", o.used_pct, o.resets_at, o.window_min, o.source)
        for o in obs
        if o.used_pct is not None
    ]
    return samples, [], {"ok": True, "windows": len(samples)}
