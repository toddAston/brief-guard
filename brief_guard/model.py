"""Pure-stdlib .agent/brief.toml schema validation.

Unknown keys are never silently ignored: a misspelled fence is collected into
``BriefError`` alongside every other schema problem found in the document.
"""

from __future__ import annotations

import calendar
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
import re
from typing import Any

from brief_guard.vocabulary import (
    ADJUSTABLE_KINDS,
    DELIVERIES,
    OBJECTIVE_TYPES,
    PURPOSE_KINDS,
    REACH_ORDER,
    SUCCESS_HOWS,
)

_OBJECTIVE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_GLOB_CHARS = set("*?[]{}")
_DRIVE_PATH = re.compile(r"^[A-Za-z]:/")
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class BriefError(ValueError):
    """Raised when a brief cannot be trusted, parsed, or authorized."""

    def __init__(self, problems: Sequence[str] | str) -> None:
        if isinstance(problems, str):
            items = (problems,)
        else:
            items = tuple(problems)
        self.problems: tuple[str, ...] = items or ("invalid brief",)
        joined = "\n".join(f"  - {item}" for item in self.problems)
        super().__init__(f"brief refused:\n{joined}")


def is_protected(relative: str, protected_paths: Sequence[str]) -> bool:
    """Return True when ``relative`` equals or lies inside any prefix in ``protected_paths``."""
    normalized = relative.replace("\\", "/").strip("/")
    for prefix in protected_paths:
        clean = prefix.replace("\\", "/").rstrip("/")
        if not clean:
            continue
        if normalized == clean or normalized.startswith(clean + "/"):
            return True
    return False


def normalize_brief_path(value: str) -> str:
    """Validate and normalize a repository-relative path prefix (no globs, no escapes)."""
    if not isinstance(value, str):
        raise TypeError("path entry must be a string")
    text = value.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text in (".", "/"):
        raise ValueError("an empty path covers the whole repository; leave the list empty instead")
    if text.startswith("/") or _DRIVE_PATH.match(text):
        raise ValueError(f"absolute path refused: {value!r}")
    if ".." in text.split("/"):
        raise ValueError(f"path leaves repository: {value!r}")
    if _GLOB_CHARS & set(text):
        raise ValueError(
            f"glob characters refused in {value!r}; brief paths are directory or file prefixes"
        )
    return text


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_date_value(raw: Any, loc: str, errors: list[str]) -> date | None:
    if isinstance(raw, datetime):
        errors.append(f"{loc}: expected YYYY-MM-DD date, got datetime")
        return None
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            errors.append(f"{loc}: invalid ISO date {raw!r}")
            return None
    errors.append(f"{loc}: expected YYYY-MM-DD date")
    return None


def _check_unknown_keys(table: Mapping[str, Any], allowed: set[str], loc: str, errors: list[str]) -> None:
    for key in sorted(set(table) - allowed):
        prefix = f"{loc}.{key}" if loc else key
        errors.append(f"{prefix}: unknown key (check the spelling; unknown keys are never ignored)")


def _parse_paths(raw: Any, loc: str, errors: list[str]) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        errors.append(f"{loc}: expected a list of path strings")
        return ()
    seen: list[str] = []
    for idx, item in enumerate(raw):
        try:
            norm = normalize_brief_path(item)
        except (TypeError, ValueError) as exc:
            errors.append(f"{loc}[{idx}]: {exc}")
            continue
        if norm not in seen:
            seen.append(norm)
    return tuple(seen)


def _parse_command(raw: Any, loc: str, errors: list[str]) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw:
        errors.append(f"{loc}: command must be a non-empty argument list (never a shell string)")
        return None
    parts: list[str] = []
    for idx, part in enumerate(raw):
        if not isinstance(part, str) or not part.strip():
            errors.append(f"{loc}[{idx}]: command arguments must be non-empty strings")
            return None
        parts.append(part)
    return tuple(parts)


@dataclass(frozen=True)
class Purpose:
    kind: str
    statement: str


@dataclass(frozen=True)
class Standing:
    protected: tuple[str, ...] = ()
    read_only: tuple[str, ...] = ()
    ask_first_paths: tuple[str, ...] = ()
    prohibit: tuple[str, ...] = ()
    ask_first: tuple[str, ...] = ()
    allow: tuple[str, ...] = ()
    max_open_prs: int | None = None
    models: str = "any"
    budget_usd_per_month: float | None = None
    questions_per_week: int = 3

    def strictness(self) -> dict[str, str]:
        result: dict[str, str] = {}
        for level, entries in (
            ("prohibit", self.prohibit),
            ("ask_first", self.ask_first),
            ("allow", self.allow),
        ):
            for kind in entries:
                result[kind] = level
        return result


@dataclass(frozen=True)
class Direction:
    directed_share: float = 0.5


@dataclass(frozen=True)
class Landing:
    delivery: str = "draft_pull_request"
    merged_by: str = "owner"
    silence_days: int = 14
    escalate_after_denials: int = 3


@dataclass(frozen=True)
class SuccessCriterion:
    metric: str
    how: str = "measured"
    command: tuple[str, ...] | None = None
    current: str | int | float | None = None
    desired: str | int | float | None = None
    direction: str | None = None


@dataclass(frozen=True)
class PreserveItem:
    what: str
    command: tuple[str, ...] | None = None


@dataclass(frozen=True)
class FreezeWindow:
    start: date | None = None
    end: date | None = None
    weekdays: tuple[str, ...] = ()
    month_end_days: int | None = None

    def covers(self, day: date) -> bool:
        if self.weekdays:
            return _WEEKDAYS[day.weekday()] in self.weekdays
        if self.month_end_days is not None:
            last_day = calendar.monthrange(day.year, day.month)[1]
            return day.day > last_day - self.month_end_days
        assert self.start is not None and self.end is not None
        return self.start <= day <= self.end


@dataclass(frozen=True)
class Objective:
    id: str
    type: str
    statement: str
    priority: int = 1
    success: tuple[SuccessCriterion, ...] = ()
    preserve: tuple[PreserveItem, ...] = ()
    suggested_files: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    protected: tuple[str, ...] = ()
    read_only: tuple[str, ...] = ()
    ask_first_paths: tuple[str, ...] = ()
    max_reach: str | None = None
    max_changed_lines: int | None = None
    max_open_prs: int | None = None
    freeze: tuple[FreezeWindow, ...] = ()
    delivery: str | None = None
    evidence: tuple[str, ...] = ()
    ends_on: date | None = None
    report_first: bool = False

    def frozen_on(self, day: date) -> bool:
        return any(window.covers(day) for window in self.freeze)

    def ended_on(self, day: date) -> bool:
        return self.ends_on is not None and day > self.ends_on


@dataclass(frozen=True)
class IntentGap:
    objective_id: str
    kind: str
    detail: str


@dataclass(frozen=True)
class BriefDocument:
    version: int
    purpose: Purpose
    objectives: tuple[Objective, ...]
    standing: Standing = field(default_factory=Standing)
    direction: Direction = field(default_factory=Direction)
    landing: Landing = field(default_factory=Landing)


def _parse_freeze_item(raw: Any, loc: str, errors: list[str]) -> FreezeWindow | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return FreezeWindow(start=raw, end=raw)
    if isinstance(raw, str):
        left, sep, right = raw.strip().partition("/")
        start = _parse_date_value(left, loc, errors)
        end = _parse_date_value(right, loc, errors) if sep else start
        if start and end:
            if end < start:
                errors.append(f"{loc}: freeze end {end} precedes start {start}")
                return None
            return FreezeWindow(start=start, end=end)
        return None
    if not isinstance(raw, Mapping):
        errors.append(f"{loc}: expected date, 'YYYY-MM-DD/YYYY-MM-DD', or freeze table")
        return None

    _check_unknown_keys(raw, {"start", "end", "weekdays", "month_end_days"}, loc, errors)
    has_range = "start" in raw or "end" in raw
    has_weekdays = "weekdays" in raw
    has_month_end = "month_end_days" in raw
    if sum((has_range, has_weekdays, has_month_end)) != 1:
        errors.append(
            f"{loc}: freeze table must set exactly one of start/end, weekdays, or month_end_days"
        )
        return None
    if has_range:
        if "start" not in raw or "end" not in raw:
            errors.append(f"{loc}: ranged freeze window requires both start and end")
            return None
        start = _parse_date_value(raw["start"], f"{loc}.start", errors)
        end = _parse_date_value(raw["end"], f"{loc}.end", errors)
        if start and end:
            if end < start:
                errors.append(f"{loc}: freeze end {end} precedes start {start}")
                return None
            return FreezeWindow(start=start, end=end)
        return None
    if has_weekdays:
        wraw = raw["weekdays"]
        if not isinstance(wraw, list) or not wraw:
            errors.append(f"{loc}.weekdays: expected non-empty list of weekday names")
            return None
        days: list[str] = []
        for idx, item in enumerate(wraw):
            if not isinstance(item, str) or item not in _WEEKDAYS:
                errors.append(f"{loc}.weekdays[{idx}]: expected one of {', '.join(_WEEKDAYS)}")
            elif item not in days:
                days.append(item)
        return FreezeWindow(weekdays=tuple(days)) if days else None
    mraw = raw["month_end_days"]
    if not _is_int(mraw) or not (1 <= mraw <= 31):
        errors.append(f"{loc}.month_end_days: expected integer between 1 and 31")
        return None
    return FreezeWindow(month_end_days=mraw)


def validate_brief_dict(data: Mapping[str, Any]) -> BriefDocument:
    """Validate a parsed TOML mapping into a ``BriefDocument``, collecting all errors."""
    errors: list[str] = []
    if not isinstance(data, Mapping):
        raise BriefError("brief root must be a TOML table")

    _check_unknown_keys(
        data, {"version", "purpose", "standing", "direction", "landing", "objective"}, "", errors
    )

    version = data.get("version")
    if not _is_int(version) or version != 1:
        errors.append("version: must be the integer 1")

    # [purpose]
    praw = data.get("purpose")
    purpose = Purpose(kind="custom", statement="invalid")
    if not isinstance(praw, Mapping):
        errors.append("purpose: required table [purpose] is missing")
    else:
        _check_unknown_keys(praw, {"kind", "statement"}, "purpose", errors)
        pkind = praw.get("kind")
        pstmt = praw.get("statement")
        if not isinstance(pkind, str) or pkind not in PURPOSE_KINDS:
            errors.append(f"purpose.kind: must be one of {', '.join(PURPOSE_KINDS)}")
        if not isinstance(pstmt, str) or not (1 <= len(pstmt) <= 2000) or not pstmt.strip():
            errors.append("purpose.statement: must be a non-empty string up to 2000 characters")
        if isinstance(pkind, str) and isinstance(pstmt, str):
            purpose = Purpose(kind=pkind, statement=pstmt)

    # [standing]
    sraw = data.get("standing", {})
    standing = Standing()
    if not isinstance(sraw, Mapping):
        errors.append("standing: must be a table")
    else:
        _check_unknown_keys(
            sraw,
            {
                "protected",
                "read_only",
                "ask_first_paths",
                "prohibit",
                "ask_first",
                "allow",
                "max_open_prs",
                "models",
                "budget_usd_per_month",
                "questions_per_week",
            },
            "standing",
            errors,
        )
        s_protected = _parse_paths(sraw.get("protected"), "standing.protected", errors)
        s_read_only = _parse_paths(sraw.get("read_only"), "standing.read_only", errors)
        s_ask_paths = _parse_paths(sraw.get("ask_first_paths"), "standing.ask_first_paths", errors)

        level_lists: dict[str, tuple[str, ...]] = {}
        seen_level: dict[str, str] = {}
        for level in ("prohibit", "ask_first", "allow"):
            lraw = sraw.get(level, [])
            if not isinstance(lraw, list):
                errors.append(f"standing.{level}: expected list of adjustable bound kinds")
                level_lists[level] = ()
                continue
            items: list[str] = []
            for idx, item in enumerate(lraw):
                if not isinstance(item, str) or item not in ADJUSTABLE_KINDS:
                    errors.append(
                        f"standing.{level}[{idx}]: must be one of {', '.join(ADJUSTABLE_KINDS)}"
                    )
                    continue
                prev = seen_level.get(item)
                if prev is not None and prev != level:
                    errors.append(
                        f"standing.{level}: {item!r} is listed under both {prev!r} and {level!r}"
                    )
                seen_level[item] = level
                if item not in items:
                    items.append(item)
            level_lists[level] = tuple(items)

        max_prs = sraw.get("max_open_prs")
        if max_prs is not None and (not _is_int(max_prs) or max_prs < 1):
            errors.append("standing.max_open_prs: expected integer >= 1")
            max_prs = None

        models = sraw.get("models", "any")
        if models not in ("any", "local_only"):
            errors.append("standing.models: must be 'any' or 'local_only'")

        budget = sraw.get("budget_usd_per_month")
        if budget is not None and (not _is_number(budget) or float(budget) <= 0):
            errors.append("standing.budget_usd_per_month: expected number > 0")
            budget = None

        qpw = sraw.get("questions_per_week", 3)
        if not _is_int(qpw) or not (0 <= qpw <= 20):
            errors.append("standing.questions_per_week: expected integer between 0 and 20")
            qpw = 3

        standing = Standing(
            protected=s_protected,
            read_only=s_read_only,
            ask_first_paths=s_ask_paths,
            prohibit=level_lists["prohibit"],
            ask_first=level_lists["ask_first"],
            allow=level_lists["allow"],
            max_open_prs=max_prs,
            models=models if isinstance(models, str) else "any",
            budget_usd_per_month=float(budget) if budget is not None else None,
            questions_per_week=qpw,
        )

    # [direction]
    draw = data.get("direction", {})
    direction = Direction()
    if not isinstance(draw, Mapping):
        errors.append("direction: must be a table")
    else:
        _check_unknown_keys(draw, {"directed_share"}, "direction", errors)
        share = draw.get("directed_share", 0.5)
        if not _is_number(share) or not (0.0 <= float(share) <= 1.0):
            errors.append("direction.directed_share: expected number between 0.0 and 1.0")
        else:
            direction = Direction(directed_share=float(share))

    # [landing]
    lraw = data.get("landing", {})
    landing = Landing()
    if not isinstance(lraw, Mapping):
        errors.append("landing: must be a table")
    else:
        _check_unknown_keys(
            lraw,
            {"delivery", "merged_by", "silence_days", "escalate_after_denials"},
            "landing",
            errors,
        )
        ldel = lraw.get("delivery", "draft_pull_request")
        if ldel not in DELIVERIES:
            errors.append(f"landing.delivery: must be one of {', '.join(DELIVERIES)}")
        lmerged = lraw.get("merged_by", "owner")
        if lmerged != "owner":
            errors.append("landing.merged_by: must be 'owner'")
        lsilence = lraw.get("silence_days", 14)
        if not _is_int(lsilence) or not (1 <= lsilence <= 365):
            errors.append("landing.silence_days: expected integer between 1 and 365")
            lsilence = 14
        lesc = lraw.get("escalate_after_denials", 3)
        if not _is_int(lesc) or not (1 <= lesc <= 50):
            errors.append("landing.escalate_after_denials: expected integer between 1 and 50")
            lesc = 3
        landing = Landing(
            delivery=ldel if isinstance(ldel, str) else "draft_pull_request",
            merged_by="owner",
            silence_days=lsilence,
            escalate_after_denials=lesc,
        )

    # [[objective]]
    oraw = data.get("objective")
    objectives: list[Objective] = []
    if not isinstance(oraw, list) or not (1 <= len(oraw) <= 20):
        errors.append("objective: must declare between 1 and 20 [[objective]] tables")
    else:
        seen_ids: list[str] = []
        repeated_ids: list[str] = []
        for idx, item in enumerate(oraw):
            loc = f"objective[{idx}]"
            if not isinstance(item, Mapping):
                errors.append(f"{loc}: must be a table")
                continue
            _check_unknown_keys(
                item,
                {
                    "id",
                    "type",
                    "statement",
                    "priority",
                    "success",
                    "preserve",
                    "suggested_files",
                    "allowed_paths",
                    "protected",
                    "read_only",
                    "ask_first_paths",
                    "max_reach",
                    "max_changed_lines",
                    "max_open_prs",
                    "freeze",
                    "delivery",
                    "evidence",
                    "ends_on",
                    "report_first",
                },
                loc,
                errors,
            )
            oid = item.get("id")
            if not isinstance(oid, str) or not _OBJECTIVE_ID.match(oid):
                errors.append(
                    f"{loc}.id: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$ (got {oid!r})"
                )
                oid = f"invalid-{idx}"
            else:
                if oid in seen_ids and oid not in repeated_ids:
                    repeated_ids.append(oid)
                seen_ids.append(oid)

            otype = item.get("type")
            if not isinstance(otype, str) or otype not in OBJECTIVE_TYPES:
                errors.append(f"{loc}.type: must be one of {', '.join(OBJECTIVE_TYPES)}")
                otype = "custom"

            ostmt = item.get("statement")
            if not isinstance(ostmt, str) or not (1 <= len(ostmt) <= 2000) or not ostmt.strip():
                errors.append(f"{loc}.statement: must be a non-empty string up to 2000 characters")
                ostmt = ""

            prio = item.get("priority", 1)
            if not _is_int(prio) or not (1 <= prio <= 99):
                errors.append(f"{loc}.priority: expected integer between 1 and 99")
                prio = 1

            # success
            succ_list: list[SuccessCriterion] = []
            sitems = item.get("success", [])
            if not isinstance(sitems, list):
                errors.append(f"{loc}.success: expected list of [[objective.success]] tables")
            else:
                for sidx, sitem in enumerate(sitems):
                    sloc = f"{loc}.success[{sidx}]"
                    if not isinstance(sitem, Mapping):
                        errors.append(f"{sloc}: must be a table")
                        continue
                    _check_unknown_keys(
                        sitem,
                        {"metric", "how", "command", "current", "desired", "direction"},
                        sloc,
                        errors,
                    )
                    metric = sitem.get("metric")
                    if not isinstance(metric, str) or not (1 <= len(metric) <= 200) or not metric.strip():
                        errors.append(f"{sloc}.metric: expected non-empty string up to 200 chars")
                        metric = ""
                    how = sitem.get("how", "measured")
                    if how not in SUCCESS_HOWS:
                        errors.append(f"{sloc}.how: must be one of {', '.join(SUCCESS_HOWS)}")
                        how = "measured"
                    cmd = _parse_command(sitem.get("command"), f"{sloc}.command", errors)
                    if cmd is not None and how != "measured":
                        errors.append(f"{sloc}.command: only permitted when how = 'measured'")
                    sdir = sitem.get("direction")
                    if sdir is not None and sdir not in ("increase", "decrease", "reach"):
                        errors.append(f"{sloc}.direction: must be 'increase', 'decrease', or 'reach'")
                    succ_list.append(
                        SuccessCriterion(
                            metric=metric,
                            how=how,
                            command=cmd,
                            current=sitem.get("current"),
                            desired=sitem.get("desired"),
                            direction=sdir,
                        )
                    )

            # preserve
            pres_list: list[PreserveItem] = []
            pitems = item.get("preserve", [])
            if not isinstance(pitems, list):
                errors.append(f"{loc}.preserve: expected list of [[objective.preserve]] tables")
            else:
                for pidx, pitem in enumerate(pitems):
                    ploc = f"{loc}.preserve[{pidx}]"
                    if not isinstance(pitem, Mapping):
                        errors.append(f"{ploc}: must be a table")
                        continue
                    _check_unknown_keys(pitem, {"what", "command"}, ploc, errors)
                    what = pitem.get("what")
                    if not isinstance(what, str) or not (1 <= len(what) <= 200) or not what.strip():
                        errors.append(f"{ploc}.what: expected non-empty string up to 200 chars")
                        what = ""
                    pcmd = _parse_command(pitem.get("command"), f"{ploc}.command", errors)
                    pres_list.append(PreserveItem(what=what, command=pcmd))

            suggested = _parse_paths(item.get("suggested_files"), f"{loc}.suggested_files", errors)
            allowed = _parse_paths(item.get("allowed_paths"), f"{loc}.allowed_paths", errors)
            oprot = _parse_paths(item.get("protected"), f"{loc}.protected", errors)
            oro = _parse_paths(item.get("read_only"), f"{loc}.read_only", errors)
            oask = _parse_paths(item.get("ask_first_paths"), f"{loc}.ask_first_paths", errors)

            reach = item.get("max_reach")
            if reach is not None and reach not in REACH_ORDER:
                errors.append(f"{loc}.max_reach: must be one of {', '.join(REACH_ORDER)}")
                reach = None

            mcl = item.get("max_changed_lines")
            if mcl is not None and (not _is_int(mcl) or mcl < 1):
                errors.append(f"{loc}.max_changed_lines: expected integer >= 1")
                mcl = None

            mop = item.get("max_open_prs")
            if mop is not None and (not _is_int(mop) or mop < 1):
                errors.append(f"{loc}.max_open_prs: expected integer >= 1")
                mop = None

            freeze_list: list[FreezeWindow] = []
            fraw = item.get("freeze", [])
            if not isinstance(fraw, list):
                errors.append(f"{loc}.freeze: expected list of freeze windows")
            else:
                for fidx, fitem in enumerate(fraw):
                    fw = _parse_freeze_item(fitem, f"{loc}.freeze[{fidx}]", errors)
                    if fw is not None:
                        freeze_list.append(fw)

            odel = item.get("delivery")
            if odel is not None and odel not in DELIVERIES:
                errors.append(f"{loc}.delivery: must be one of {', '.join(DELIVERIES)}")
                odel = None

            ev_raw = item.get("evidence", [])
            evidence: list[str] = []
            if not isinstance(ev_raw, list) or len(ev_raw) > 20:
                errors.append(f"{loc}.evidence: expected list of at most 20 strings")
            else:
                for eidx, entry in enumerate(ev_raw):
                    if not isinstance(entry, str) or len(entry.strip()) > 500:
                        errors.append(f"{loc}.evidence[{eidx}]: expected string <= 500 chars")
                    elif entry.strip():
                        evidence.append(entry.strip())

            ends_on = None
            if "ends_on" in item and item["ends_on"] is not None:
                ends_on = _parse_date_value(item["ends_on"], f"{loc}.ends_on", errors)

            rep_first = item.get("report_first", False)
            if not isinstance(rep_first, bool):
                errors.append(f"{loc}.report_first: expected boolean")
                rep_first = False

            objectives.append(
                Objective(
                    id=oid,
                    type=otype,
                    statement=ostmt,
                    priority=prio,
                    success=tuple(succ_list),
                    preserve=tuple(pres_list),
                    suggested_files=suggested,
                    allowed_paths=allowed,
                    protected=oprot,
                    read_only=oro,
                    ask_first_paths=oask,
                    max_reach=reach,
                    max_changed_lines=mcl,
                    max_open_prs=mop,
                    freeze=tuple(freeze_list),
                    delivery=odel,
                    evidence=tuple(evidence),
                    ends_on=ends_on,
                    report_first=rep_first,
                )
            )
        if repeated_ids:
            errors.append(f"objective ids must be unique; repeated: {', '.join(repeated_ids)}")

    if errors:
        raise BriefError(errors)

    return BriefDocument(
        version=1,
        purpose=purpose,
        standing=standing,
        direction=direction,
        landing=landing,
        objectives=tuple(objectives),
    )
