"""Exact Antigravity token usage from local ``transcript.jsonl`` files."""
from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from pathlib import Path

from ..config import antigravity_home
from ..ledger import PROMPT, REQUEST, Event
from ..util import parse_iso

PROVIDER = "antigravity"
TOOL = "antigravity"
_EFFORTS = "low|medium|high|xhigh|max"
_MODEL_EFFORT = re.compile(rf"^(.*)-({_EFFORTS})$", re.IGNORECASE)
_SETTING_BLOCK = re.compile(
    r"<USER_SETTINGS_CHANGE>(.*?)</USER_SETTINGS_CHANGE>",
    re.IGNORECASE | re.DOTALL,
)
_SETTING_WITH_EFFORT = re.compile(
    rf"changed\s+setting\s+[`'\"]?Model\s+Selection[`'\"]?\s+from\s+.+?\s+to\s+"
    rf"(?P<model>[^()\n]+?)\s*\((?P<effort>{_EFFORTS})\)",
    re.IGNORECASE,
)
_SETTING_WITHOUT_EFFORT = re.compile(
    r"changed\s+setting\s+[`'\"]?Model\s+Selection[`'\"]?\s+from\s+.+?\s+to\s+"
    r"(?P<model>[^\n]+?)(?:\.(?:\s|$)|$)",
    re.IGNORECASE,
)
_USER_REQUEST = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.IGNORECASE | re.DOTALL)
_HAS_USER_REQUEST = re.compile(r"<USER_REQUEST>", re.IGNORECASE)
_STRIPPED_BLOCKS = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>",
    re.IGNORECASE | re.DOTALL,
)


def conversation_id_from_path(path: Path) -> str:
    if path.parent.name == "logs" and len(path.parents) >= 3:
        return path.parents[2].name
    return path.parent.name


def discover(home: Path | None = None, since_days: float | None = 30) -> list[tuple[Path, int, float]]:
    """Return Antigravity transcripts modified within ``since_days`` (``None`` = all)."""
    root = (home or antigravity_home()) / "brain"
    if not root.is_dir():
        return []
    cutoff = time.time() - since_days * 86400 if since_days is not None else None
    found: list[tuple[Path, int, float]] = []
    for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        if cutoff is not None and st.st_mtime < cutoff:
            continue
        found.append((path, st.st_size, st.st_mtime))
    return found


def split_model_effort(raw: str) -> tuple[str, str]:
    value = raw.strip()
    match = _MODEL_EFFORT.match(value)
    if match is None:
        return value, ""
    return match.group(1), match.group(2).lower()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", text.lower()).strip("-")


def model_from_setting(content: str) -> tuple[str, str]:
    blocks = _SETTING_BLOCK.findall(content)
    if not blocks and _HAS_USER_REQUEST.search(content) is not None:
        return "", ""
    scopes = blocks or [content]
    for pattern in (_SETTING_WITH_EFFORT, _SETTING_WITHOUT_EFFORT):
        for scope in scopes:
            match = pattern.search(scope)
            if match is not None:
                effort = match.groupdict().get("effort") or ""
                return _slug(match.group("model").strip()), effort.lower()
    return "", ""


def extract_user_request(content: str) -> str:
    match = _USER_REQUEST.search(content)
    if match is not None:
        return match.group(1).strip()
    return _STRIPPED_BLOCKS.sub("", content).strip()


def _token(value) -> int:
    return value if type(value) is int and value >= 0 else 0


def _has_explicit_tokens(entry: dict) -> bool:
    return any(
        type(entry.get(name)) is int and entry[name] >= 0
        for name in ("input_tokens", "cache_read_tokens", "output_tokens")
    )


def parse_file(path: Path, warnings: list[str] | None = None) -> list[Event]:
    """Parse prompts and exact model-step token counts from one transcript."""
    del warnings  # Reserved for the common provider interface.
    conversation = conversation_id_from_path(path)
    source = str(path)
    active_model = ""
    active_effort = ""
    requests: dict[str, Event] = {}
    prompts: dict[str, Event] = {}
    pending: set[str] = set()

    with path.open(encoding="utf-8", errors="replace") as transcript:
        for line in transcript:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue

            kind = entry.get("type")
            step_index = entry.get("step_index")
            ts = parse_iso(entry.get("created_at"))

            if kind == "USER_INPUT":
                content = entry.get("content")
                if isinstance(content, str):
                    model, effort = model_from_setting(content)
                    if model:
                        active_model = model
                        active_effort = effort
                if ts is None or type(step_index) is not int:
                    continue
                key = f"{conversation}:step:{step_index}"
                prompts[key] = Event(
                    PROVIDER, TOOL, PROMPT, key, ts,
                    session_id=conversation,
                    thread="main",
                    model=active_model,
                    effort=active_effort,
                    source_file=source,
                )
                pending.add(key)
                continue

            if kind not in ("PLANNER_RESPONSE", "CHECKPOINT"):
                continue

            raw_model = entry.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                model, effort = split_model_effort(raw_model)
                if not effort:
                    effort = active_effort
                active_model, active_effort = model, effort
            else:
                model, effort = active_model, active_effort

            if ts is None or type(step_index) is not int or not _has_explicit_tokens(entry):
                continue
            input_tokens = _token(entry.get("input_tokens"))
            cache_read_tokens = _token(entry.get("cache_read_tokens"))
            output_tokens = _token(entry.get("output_tokens"))
            total_tokens = input_tokens + cache_read_tokens + output_tokens
            if total_tokens == 0:
                continue

            key = f"{conversation}:step:{step_index}"
            event = Event(
                PROVIDER, TOOL, REQUEST, key, ts,
                session_id=conversation,
                thread="main",
                model=model,
                effort=effort,
                input_tokens=input_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=0,
                output_tokens=output_tokens,
                reasoning_tokens=None,
                total_tokens=total_tokens,
                input_tokens_inferred=None,
                context_window_inferred=None,
                source_file=source,
            )
            previous = requests.get(key)
            if previous is None:
                requests[key] = event
            elif output_tokens >= (previous.output_tokens or 0):
                requests[key] = replace(event, ts=min(event.ts, previous.ts))

            for prompt_key in pending:
                prompts[prompt_key] = prompts[prompt_key].with_model(model, effort)
            pending.clear()

    return list(requests.values()) + list(prompts.values())
