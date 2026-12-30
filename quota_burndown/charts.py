"""Data behind each window's usage chart: dates and percentages only, no markup, no pixels.

One chart per window spans exactly two allowance intervals, ending at the active
window's reset or at now when no active window is known. Every window instance (one 5-hour
session, one 7-day period) is its own segment; segments never join across a reset, and
past instances end at their last reading instead of being held flat.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from .config import default_home
from .model import Burndown, WindowInstance, canonical_samples, find_instance, group_instances
from .providers.codex import model_family
from .store import Sample
from .util import fmt_local, parse_iso, read_json, to_local

TARGET_POINTS = 300
ACTIVE_STATUSES = ("over", "under", "on-pace", "early", "exhausted")
PROJECTED_STATUSES = ("over", "under", "on-pace")
MAX_TOKEN_BARS = 60
TOKEN_BAR_STEPS = tuple(timedelta(minutes=m) for m in (5, 10, 15, 30, 60, 120, 180, 360, 720, 1440))
TOKEN_SCALE_STEPS = (1, 2, 4, 5, 8, 10)


@dataclass(frozen=True)
class Point:
    ts: datetime
    used: float


@dataclass
class Segment:
    points: list[Point]
    current: bool


@dataclass(frozen=True)
class ResetMark:
    ts: datetime
    current: bool


@dataclass(frozen=True)
class Line:
    start: tuple[datetime, float]
    end: tuple[datetime, float]


@dataclass(frozen=True)
class Tick:
    ts: datetime
    label: str


@dataclass(frozen=True)
class TokenBar:
    start: datetime
    end: datetime
    tokens: int
    by_model: tuple[tuple[str, int], ...] = ()  # (model, tokens), stacked in model-name order


@dataclass(frozen=True)
class TokenEfficiency:
    start: datetime
    end: datetime
    tokens: int
    percentage_points: float

    @property
    def tokens_per_point(self) -> float:
        return self.tokens / self.percentage_points


@dataclass(frozen=True)
class TokenHistorySummary:
    provider: str
    cycle_start: datetime
    cycle_end: datetime
    current_tokens: int
    previous_tokens: int
    current_requests: int
    remaining_min: float
    rate_per_hour: float
    projected_end: float | None


@dataclass
class Overlay:
    """A second limit of the same provider drawn as its own line in another window's chart."""
    bd: Burndown
    segments: list[Segment]

    @property
    def end_point(self) -> Point | None:
        return _end_point(self.segments)


@dataclass
class ChartData:
    key: str
    provider: str
    window: str
    span_start: datetime
    span_end: datetime
    now: datetime
    segments: list[Segment] = field(default_factory=list)
    resets: list[ResetMark] = field(default_factory=list)
    pace: Line | None = None
    projection: Line | None = None
    reset_pace: list[Line] = field(default_factory=list)
    reset_projections: list[Line] = field(default_factory=list)
    reset_markers: list[tuple[datetime, float, str]] = field(default_factory=list)
    credit_expiries: list[ResetMark] = field(default_factory=list)
    reset_credits_count: int = 0
    # True when the credit count is a report rather than an absence of data, so a
    # zero can be shown as "none left" instead of being silently omitted.
    reset_credits_known: bool = False
    next_reset_time: datetime | None = None
    runway_with_resets_min: float | None = None
    x_ticks: list[Tick] = field(default_factory=list)
    y_ticks: tuple[float, ...] = (0, 25, 50, 75, 100)
    token_bars: list[TokenBar] = field(default_factory=list)
    token_step: timedelta | None = None
    token_max: int = 0
    token_efficiency: TokenEfficiency | None = None
    span_key: str = ""
    span_label: str = ""
    # The page-wide color slot per model; None leaves the chart to assign its own.
    model_slots: dict[str, int] | None = None
    y_max: float = 100.0
    y_unit: str = "percent"
    overlay: Overlay | None = None

    @property
    def active(self) -> bool:
        return self.pace is not None

    @property
    def end_point(self) -> Point | None:
        return _end_point(self.segments)


def _end_point(segments: list[Segment]) -> Point | None:
    return next((segment.points[-1] for segment in segments if segment.current and segment.points), None)


def default_span_key(window_min: int) -> str:
    minutes = 2 * window_min
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def span_for(window_min: int) -> timedelta:
    return timedelta(minutes=2 * window_min)


def bucket(points: list[Point], width: timedelta) -> list[Point]:
    """At most one point per bucket of `width`, keeping the highest reading in each bucket
    (used % only rises inside one window, so the peak is also the latest value). The first
    point is always kept so a segment starts where its data starts."""
    if len(points) <= 2 or width <= timedelta(0):
        return list(points)
    out = [points[0]]
    origin = points[0].ts
    index: int | None = None
    best: Point | None = None
    for point in points[1:]:
        slot = int((point.ts - origin) / width)
        if slot != index:
            if best is not None:
                out.append(best)
            index, best = slot, point
        elif point.used >= best.used:
            best = point
    if best is not None:
        out.append(best)
    return out


def x_ticks(span_start: datetime, span_end: datetime, span: timedelta) -> list[Tick]:
    """Clock-aligned local ticks with spacing suited to the exact plotted domain."""
    local_start = to_local(span_start)
    if span <= timedelta(hours=12):
        step, fmt, hours = timedelta(hours=2), "%H:%M", 2
    elif span <= timedelta(hours=36):
        step, fmt, hours = timedelta(hours=6), "%H:%M", 6
    elif span <= timedelta(days=4):
        step, fmt, hours = timedelta(hours=12), "%a %H:%M", 12
    elif span <= timedelta(days=8):
        step, fmt, hours = timedelta(days=1), "%a %d", 24
    elif span <= timedelta(days=16):
        step, fmt, hours = timedelta(days=2), "%d %b", 48
    else:
        step, fmt, hours = timedelta(days=5), "%d %b", 120
    first = local_start.replace(minute=0, second=0, microsecond=0)
    if hours >= 24:
        first = first.replace(hour=0)
    while first < local_start or (hours < 24 and first.hour % hours):
        first += timedelta(hours=1) if hours < 24 else timedelta(days=1)
    ticks: list[Tick] = []
    stamp = first
    while stamp <= to_local(span_end):
        ticks.append(Tick(stamp.astimezone(span_start.tzinfo), stamp.strftime(fmt)))
        stamp += step
    return ticks


def pool_member(provider: str, window: str) -> Callable[[str], bool]:
    """Whether a ledger model's tokens count against this window's allowance pool. Claude
    windows cover Claude models only (not local models routed through Claude Code), Codex
    windows follow the collector's pool mapping (numeric GPTs share `codex`, Spark is its own),
    and any other scope matches models containing it."""
    if provider == "antigravity":
        return lambda model: True
    scope = window.partition(":")[2].lower()
    if provider == "claude":
        if scope in ("", "claude"):
            return lambda model: model.lower().startswith("claude")
        return lambda model: model.lower().startswith("claude") and scope in model.lower()
    if provider == "codex":
        return lambda model: bool(model) and model_family(model) == scope
    return lambda model: bool(scope) and scope in model.lower()


def token_step(span: timedelta) -> timedelta:
    """The shortest clock-friendly interval that keeps the domain within MAX_TOKEN_BARS bars."""
    for step in TOKEN_BAR_STEPS:
        if span / step <= MAX_TOKEN_BARS:
            return step
    return TOKEN_BAR_STEPS[-1]


def token_efficiency(
    samples: list[Sample], usage: Iterable[tuple[datetime, str, int]],
    provider: str, window: str,
) -> TokenEfficiency | None:
    """Estimate from one window's latest monotonic run of actual quota readings.

    Include flat readings so rounded percentages do not discard recorded tokens.
    A downward correction starts a new baseline. Request timestamps use (start, end].
    Missing local tokens cannot establish a zero-token conversion rate.
    """
    points = sorted(samples, key=lambda s: s.ts)
    if len(points) < 2:
        return None
    start = points[0]
    previous = start
    for point in points[1:]:
        if point.used < previous.used or point.ts == previous.ts:
            start = point
        previous = point
    end = points[-1]
    delta = end.used - start.used
    if end.ts <= start.ts or delta <= 0:
        return None
    member = pool_member(provider, window)
    tokens = sum(int(n) for ts, model, n in usage
                 if start.ts < ts <= end.ts and n > 0 and member(model or ""))
    return TokenEfficiency(start.ts, end.ts, tokens, delta) if tokens else None


def token_scale(peak: int) -> int:
    """A round axis maximum at or above `peak` whose quarters are readable (1, 2, 4, 5, 8 x 10^k)."""
    if peak <= 0:
        return 0
    magnitude = 1
    while magnitude * 10 < peak:
        magnitude *= 10
    return next(step * magnitude for step in TOKEN_SCALE_STEPS if step * magnitude >= peak)


def token_bars(
    usage: Iterable[tuple[datetime, str, int]], provider: str, window: str,
    span_start: datetime, span_end: datetime,
) -> tuple[list[TokenBar], timedelta]:
    """Recorded tokens of the window's pool summed per interval. Intervals are aligned to
    local midnight so bars line up with the day ticks; the first bar may start before the
    domain and is clipped when drawn. Empty intervals are omitted. Each bar keeps its
    per-model split so it can be drawn stacked."""
    step = token_step(span_end - span_start)
    local_start = to_local(span_start)
    origin = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
    origin += step * int((local_start - origin) / step)
    member = pool_member(provider, window)
    sums: dict[int, dict[str, int]] = {}
    for ts, model, tokens in usage:
        model = model or ""
        if not tokens or ts < origin or ts >= span_end or not member(model):
            continue
        models = sums.setdefault(int((ts - origin) / step), {})
        models[model] = models.get(model, 0) + int(tokens)
    bars = [
        TokenBar(origin + slot * step, origin + (slot + 1) * step, sum(models.values()), tuple(sorted(models.items())))
        for slot, models in sorted(sums.items())
    ]
    return bars, step


def build_token_history(
    provider: str, usage: Iterable[tuple[datetime, str, int]], now: datetime,
    slots: dict[str, int] | None = None,
) -> tuple[ChartData, TokenHistorySummary] | None:
    """Build two local Monday-aligned weekly cycles from exact ledger tokens."""
    local_now = to_local(now)
    local_mon = (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    cycle_start = local_mon.astimezone(timezone.utc)
    prev_start = cycle_start - timedelta(days=7)
    cycle_end = cycle_start + timedelta(days=7)
    span_start, span_end = prev_start, cycle_end
    valid_rows = sorted(
        ((ts, model or "", int(tokens)) for ts, model, tokens in usage
         if span_start <= ts <= now and tokens > 0),
        key=lambda row: row[0],
    )
    if not valid_rows:
        return None

    previous = [row for row in valid_rows if prev_start <= row[0] < cycle_start]
    current = [row for row in valid_rows if cycle_start <= row[0] <= now]
    width = (cycle_end - cycle_start) / TARGET_POINTS
    segments: list[Segment] = []

    if previous:
        running = 0
        points = [Point(prev_start, 0.0)]
        for ts, _, tokens in previous:
            running += tokens
            points.append(Point(ts, float(running)))
        segments.append(Segment(bucket(points, width), False))

    running = 0
    points = [Point(cycle_start, 0.0)]
    for ts, _, tokens in current:
        running += tokens
        points.append(Point(ts, float(running)))
    if not current or current[-1][0] < now:
        points.append(Point(now, float(running)))
    segments.append(Segment(bucket(points, width), True))

    prev_total = sum(tokens for _, _, tokens in previous)
    curr_total = sum(tokens for _, _, tokens in current)
    curr_requests = len(current)
    elapsed_h = max((now - cycle_start).total_seconds() / 3600.0, 0.0)
    remaining_min = max((cycle_end - now).total_seconds() / 60.0, 0.0)
    rate_per_hour = curr_total / elapsed_h if elapsed_h > 0 else 0.0
    too_early = elapsed_h < 0.03 * 168
    projected_end = (
        curr_total + rate_per_hour * (remaining_min / 60.0)
        if not too_early and curr_total > 0 and remaining_min > 0 else None
    )
    pace = Line((cycle_start, 0.0), (cycle_end, float(prev_total))) if prev_total > 0 else None
    projection = (
        Line((now, float(curr_total)), (cycle_end, float(projected_end)))
        if projected_end is not None else None
    )
    peak = max(prev_total, curr_total, int(round(projected_end or 0)), 1)
    y_max = float(token_scale(peak))
    y_ticks_vals = (0.0, y_max * 0.25, y_max * 0.5, y_max * 0.75, y_max)
    bars, step = token_bars(valid_rows, provider, "7d", span_start, span_end)
    token_max = token_scale(max((bar.tokens for bar in bars), default=0))
    data = ChartData(
        key=f"{provider}:7d:tokens", provider=provider, window="7d:tokens",
        span_start=span_start, span_end=span_end, now=now,
        segments=segments,
        resets=[ResetMark(cycle_start, False), ResetMark(cycle_end, True)],
        pace=pace, projection=projection,
        x_ticks=x_ticks(span_start, span_end, span_end - span_start),
        y_ticks=y_ticks_vals, y_max=y_max, y_unit="tokens",
        span_key="14d", span_label="two cycles (14d)",
        token_bars=bars, token_step=step if bars else None,
        token_max=token_max, token_efficiency=None, model_slots=slots,
    )
    summary = TokenHistorySummary(
        provider=provider, cycle_start=cycle_start, cycle_end=cycle_end,
        current_tokens=curr_total, previous_tokens=prev_total,
        current_requests=curr_requests, remaining_min=remaining_min,
        rate_per_hour=rate_per_hour, projected_end=projected_end,
    )
    return data, summary


def _dedupe(samples: list[Sample]) -> list[Sample]:
    seen: set[tuple] = set()
    out: list[Sample] = []
    for sample in sorted(samples, key=lambda s: s.ts):
        ident = (sample.key, sample.ts, sample.used, sample.resets_at)
        if ident in seen:
            continue
        seen.add(ident)
        out.append(sample)
    return out



def load_credits_for(bd: Burndown, now: datetime) -> list[dict]:
    """Retrieve and normalize unexpired reset credits applicable to this burndown."""
    return load_credit_state(bd, now)[0]


def load_credit_state(bd: Burndown, now: datetime) -> tuple[list[dict], bool]:
    """Unexpired reset credits for this burndown, and whether that list is known.

    Sources are tried in order, but a source that *reports* a state ends the search
    even when it reports zero. The previous chain treated every empty result as
    "look further", so a live report of no credits fell through to a stale file
    that still listed one.
    """
    candidates = list(bd.reset_credits)
    known = bool(candidates)
    if not candidates:
        try:
            home = default_home()
            cap = read_json(home / "capacity.json", {})
            if isinstance(cap, dict):
                for pool in cap.get("pools", []):
                    if isinstance(pool, dict) and pool.get("provider") == bd.provider:
                        limit_id = pool.get("limit_id") or ""
                        if limit_id in bd.window or bd.provider == "codex":
                            candidates = list(pool.get("reset_credits", []))
                            if candidates or pool.get("reset_credits_known"):
                                known = True
                                break
            if not candidates and not known:
                res_cr = read_json(home / "reset_credits.json", {})
                if isinstance(res_cr, dict):
                    raw = res_cr.get(bd.provider) or res_cr.get(f"{bd.provider}:{bd.window}") or []
                    if isinstance(raw, list):
                        candidates = list(raw)
            if not candidates and not known:
                pol = read_json(home / "capacity-policy.json", {})
                if isinstance(pol, dict):
                    raw = pol.get("reset_credits", {}).get(bd.provider, [])
                    if isinstance(raw, list):
                        candidates = list(raw)
        except Exception:
            pass

    out: list[dict] = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        c = dict(item)
        if c.get("status") not in (None, "available"):
            continue
        exp = c.get("expires_at")
        if isinstance(exp, str):
            exp = parse_iso(exp)
            c["expires_at"] = exp
        if exp is not None and exp <= now:
            continue
        out.append(c)

    out.sort(key=lambda c: (c.get("expires_at") is None, c.get("expires_at")))
    return out, known


def _is_active(bd: Burndown, now: datetime) -> bool:
    return (bd.status in ACTIVE_STATUSES and bd.start is not None
            and bd.resets_at is not None and bd.resets_at > now)


def _reading_segments(
    bd: Burndown, samples: list[Sample], now: datetime, span_start: datetime, span_end: datetime,
) -> tuple[list[Segment], list[WindowInstance], WindowInstance | None]:
    """One window key's readings inside the domain as drawable segments, with every instance
    of that window and the one that is running now."""
    span = span_end - span_start
    # Apply the same provider normalization as the burndown selection. In particular,
    # Spark's rolling idle sentinel must not be reconstructed as dozens of windows here.
    history = _dedupe(canonical_samples([s for s in samples if s.key == bd.key] + list(bd.samples)))
    all_instances = group_instances(history).get(bd.key, [])
    current_inst = find_instance(all_instances, bd.resets_at) if _is_active(bd, now) else None
    width = span / TARGET_POINTS

    segments: list[Segment] = []
    for inst in all_instances:
        inside = [Point(s.ts, s.used) for s in inst.samples if span_start <= s.ts <= span_end]
        earlier = [s for s in inst.samples if s.ts < span_start]
        if earlier and inst.samples[-1].ts >= span_start:
            inside.insert(0, Point(span_start, earlier[-1].used))
        if inside:
            segments.append(Segment(bucket(inside, width), inst is current_inst))
    # Readings with no reset time (idle 0 % readings, or a weekly reading before any reset is
    # known) belong to no instance; draw them too, as runs split at long gaps.
    loose = [Point(s.ts, s.used) for s in history if s.resets_at is None and span_start <= s.ts <= span_end]
    gap = span / 24
    run: list[Point] = []
    for point in loose:
        if run and point.ts - run[-1].ts > gap:
            segments.append(Segment(bucket(run, width), False))
            run = []
        run.append(point)
    if run:
        segments.append(Segment(bucket(run, width), False))
    segments.sort(key=lambda seg: seg.points[0].ts)
    return segments, all_instances, current_inst


def with_overlay(data: ChartData, bd: Burndown, samples: list[Sample]) -> ChartData:
    """The chart with a second limit's readings drawn over the same domain."""
    segments, _, _ = _reading_segments(bd, samples, data.now, data.span_start, data.span_end)
    return replace(data, overlay=Overlay(bd, segments))


def build(
    bd: Burndown, samples: list[Sample], now: datetime, span_key: str | None = None,
    credits: list[dict] | None = None, usage: Iterable[tuple[datetime, str, int]] | None = None,
) -> ChartData | None:
    """Chart data for one window from its burndown and its sample history (the burndown's
    own samples are merged in). Legacy `span_key` arguments cannot override the fixed
    two-cycle domain. `usage` is (ts, model, total tokens) per recorded request; when given,
    tokens per interval become bars. None when the interval is unknown or there is nothing
    to draw."""
    if bd.window_min <= 0:
        return None
    span_key = default_span_key(bd.window_min)
    span = span_for(bd.window_min)
    active = _is_active(bd, now)
    span_end = bd.resets_at if active else now
    span_start = span_end - span
    segments, all_instances, current_inst = _reading_segments(bd, samples, now, span_start, span_end)
    instances = [
        inst for inst in all_instances
        if inst.samples and inst.samples[-1].ts >= span_start and inst.samples[0].ts <= span_end
    ]
    # A reset on a domain boundary remains visible even when the preceding
    # instance's final reading is outside the plotted domain.
    resets = [ResetMark(inst.resets_at, inst is current_inst) for inst in all_instances
              if span_start <= inst.resets_at <= span_end]
    if not segments:
        return None

    pace = projection = None
    reset_pace: list[Line] = []
    reset_projections: list[Line] = []
    reset_markers: list[tuple[datetime, float, str]] = []
    credit_expiries: list[ResetMark] = []
    next_reset_time: datetime | None = None
    runway_with_resets_min: float | None = None

    credits_known = credits is not None
    if credits is None:
        credits, credits_known = load_credit_state(bd, now)
    else:
        parsed = []
        for c in credits:
            cd = dict(c)
            if isinstance(cd.get("expires_at"), str):
                cd["expires_at"] = parse_iso(cd["expires_at"])
            parsed.append(cd)
        credits = sorted(parsed, key=lambda c: (c.get("expires_at") is None, c.get("expires_at")))

    k = len(credits)
    for c in credits:
        exp = c.get("expires_at")
        if exp is not None and span_start <= exp <= span_end:
            credit_expiries.append(ResetMark(exp, False))

    if active:
        pace = Line((bd.start, 0.0), (bd.resets_at, 100.0))
        if k > 0 and bd.start is not None and bd.resets_at is not None:
            duration = bd.resets_at - bd.start
            dt = duration / (k + 1)
            t_cur = bd.start
            for i in range(k):
                t_next = bd.start + (i + 1) * dt
                exp = credits[i].get("expires_at")
                if exp is not None and t_next > exp:
                    t_next = max(t_cur + timedelta(minutes=1), exp)
                reset_pace.append(Line((t_cur, 0.0), (t_next, 100.0)))
                reset_pace.append(Line((t_next, 100.0), (t_next, 0.0)))
                t_cur = t_next
            reset_pace.append(Line((t_cur, 0.0), (bd.resets_at, 100.0)))
            reset_pace.append(Line((bd.resets_at, 100.0), (bd.resets_at, 0.0)))

        if bd.status in PROJECTED_STATUSES and bd.rate_per_hour > 0:
            if bd.exhausts_before_reset and bd.exhaust_at is not None:
                end = (bd.exhaust_at, 100.0)
            else:
                end = (bd.resets_at, min(bd.projected_end, 100.0))
            projection = Line((now, bd.used), end)

            if k > 0:
                r = bd.rate_per_hour
                points_avail = (100.0 - bd.used) + k * 100.0
                runway_with_resets_min = (points_avail / r) * 60.0

                t_cur = now
                u_cur = bd.used
                rem_credits = list(credits)
                credit_idx = 1

                while t_cur < bd.resets_at:
                    h_to_100 = (100.0 - u_cur) / r
                    t_exhaust = t_cur + timedelta(hours=h_to_100)

                    if t_exhaust < bd.resets_at and rem_credits:
                        c = rem_credits.pop(0)
                        exp = c.get("expires_at")
                        if exp is not None and t_exhaust > exp:
                            t_use = max(t_cur, exp)
                            u_use = min(100.0, u_cur + (t_use - t_cur).total_seconds() / 3600.0 * r)
                            reset_projections.append(Line((t_cur, u_cur), (t_use, u_use)))
                            reset_projections.append(Line((t_use, u_use), (t_use, 0.0)))
                            label = f"Reset {credit_idx} ({u_use:.0f}% pre-expiry)"
                            reset_markers.append((t_use, u_use, label))
                            if next_reset_time is None:
                                next_reset_time = t_use
                            t_cur, u_cur = t_use, 0.0
                        else:
                            reset_projections.append(Line((t_cur, u_cur), (t_exhaust, 100.0)))
                            reset_projections.append(Line((t_exhaust, 100.0), (t_exhaust, 0.0)))
                            label = f"Reset {credit_idx} (100% capacity)"
                            reset_markers.append((t_exhaust, 100.0, label))
                            if next_reset_time is None:
                                next_reset_time = t_exhaust
                            t_cur, u_cur = t_exhaust, 0.0
                        credit_idx += 1
                    else:
                        if rem_credits:
                            c = rem_credits[0]
                            exp = c.get("expires_at")
                            if exp is not None and t_cur < exp < bd.resets_at:
                                rem_credits.pop(0)
                                t_use = exp
                                u_use = min(100.0, u_cur + (t_use - t_cur).total_seconds() / 3600.0 * r)
                                reset_projections.append(Line((t_cur, u_cur), (t_use, u_use)))
                                reset_projections.append(Line((t_use, u_use), (t_use, 0.0)))
                                label = f"Reset {credit_idx} ({u_use:.0f}% pre-expiry)"
                                reset_markers.append((t_use, u_use, label))
                                if next_reset_time is None:
                                    next_reset_time = t_use
                                t_cur, u_cur = t_use, 0.0
                                credit_idx += 1
                                continue
                        u_end = min(100.0, u_cur + (bd.resets_at - t_cur).total_seconds() / 3600.0 * r)
                        reset_projections.append(Line((t_cur, u_cur), (bd.resets_at, u_end)))
                        if u_end > 0.0:
                            reset_projections.append(Line((bd.resets_at, u_end), (bd.resets_at, 0.0)))
                        break

    bars: list[TokenBar] = []
    step: timedelta | None = None
    efficiency = None
    if usage is not None:
        usage = list(usage)
        bars, step = token_bars(usage, bd.provider, bd.window, span_start, span_end)
        latest_inst = current_inst or max(instances, key=lambda inst: inst.samples[-1].ts, default=None)
        if latest_inst is not None:
            observed = [s for s in latest_inst.samples if span_start <= s.ts <= min(now, span_end)]
            efficiency = token_efficiency(observed, usage, bd.provider, bd.window)

    return ChartData(
        key=bd.key, provider=bd.provider, window=bd.window,
        span_start=span_start, span_end=span_end, now=now,
        segments=segments, resets=resets, pace=pace, projection=projection,
        reset_pace=reset_pace, reset_projections=reset_projections,
        reset_markers=reset_markers, credit_expiries=credit_expiries,
        reset_credits_count=k, reset_credits_known=credits_known, next_reset_time=next_reset_time,
        runway_with_resets_min=runway_with_resets_min,
        x_ticks=x_ticks(span_start, span_end, span),
        span_key=span_key, span_label=f"two cycles ({span_key})",
        token_bars=bars, token_step=step if bars else None,
        token_max=token_scale(max((bar.tokens for bar in bars), default=0)),
        token_efficiency=efficiency,
    )


def local_label(ts: datetime) -> str:
    return fmt_local(ts, "%a %H:%M")
