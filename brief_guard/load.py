"""Load and evaluate a committed .agent/brief.toml from Git."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
import hashlib
import os
from pathlib import Path
import subprocess
import tomllib
from typing import Any

from brief_guard.model import (
    BriefDocument,
    BriefError,
    IntentGap,
    Objective,
    is_protected,
    validate_brief_dict,
)
from brief_guard.vocabulary import (
    BRIEF_DIR,
    BRIEF_PATH,
    DEFAULT_STRICTNESS,
    FIXED_STRICTNESS,
)

_GIT_REDIRECT_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


def clean_git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment stripped of Git repository-redirection variables."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECT_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def _run_git(repo: Path, args: Sequence[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo,
        env=env or clean_git_env(),
        capture_output=True,
        check=False,
    )


@dataclass(frozen=True)
class BriefSource:
    path: str
    commit: str
    digest: str
    text: str
    author_commit: str
    author_email: str
    author_name: str
    authored_at: str
    uncommitted_edits: bool


@dataclass(frozen=True)
class EffectiveBounds:
    objective_ids: tuple[str, ...]
    protected: tuple[str, ...]
    read_only: tuple[str, ...]
    ask_first_paths: tuple[str, ...]
    allowed_paths: tuple[str, ...] | None
    max_changed_lines: int | None
    strictness: dict[str, str]
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class LoadedBrief:
    source: BriefSource
    document: BriefDocument
    as_of: date
    owners_checked: tuple[str, ...]
    active: tuple[str, ...]
    frozen: tuple[str, ...]
    ended: tuple[str, ...]
    report_first: tuple[str, ...]
    gaps: tuple[IntentGap, ...]
    bounds: EffectiveBounds
    notices: tuple[str, ...]

    def report(self) -> dict[str, Any]:
        return {
            "source_path": self.source.path,
            "source_commit": self.source.commit,
            "source_digest": self.source.digest,
            "author_email": self.source.author_email,
            "author_name": self.source.author_name,
            "authored_at": self.source.authored_at,
            "uncommitted_edits": self.source.uncommitted_edits,
            "as_of": self.as_of.isoformat(),
            "active_objectives": list(self.active),
            "frozen_objectives": list(self.frozen),
            "ended_objectives": list(self.ended),
            "report_first_objectives": list(self.report_first),
            "intent_gaps": [
                {"objective_id": g.objective_id, "kind": g.kind, "detail": g.detail}
                for g in self.gaps
            ],
            "bounds": {
                "protected": list(self.bounds.protected),
                "read_only": list(self.bounds.read_only),
                "ask_first_paths": list(self.bounds.ask_first_paths),
                "allowed_paths": (
                    None if self.bounds.allowed_paths is None else list(self.bounds.allowed_paths)
                ),
                "max_changed_lines": self.bounds.max_changed_lines,
                "strictness": dict(self.bounds.strictness),
            },
            "notices": list(self.notices),
        }


def parse_brief(text: str) -> BriefDocument:
    """Parse TOML text and validate into a ``BriefDocument``."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise BriefError(f"TOML syntax error: {exc}") from exc
    return validate_brief_dict(raw)


def read_committed_brief(repo: str | Path, commit: str = "HEAD", path: str = BRIEF_PATH) -> BriefSource:
    """Read a brief exclusively from a committed Git tree (never trusting an uncommitted working copy)."""
    root = Path(repo).resolve()
    rel = path.strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    if ".." in rel.split("/") or not is_protected(rel, (BRIEF_DIR,)):
        raise BriefError(f"brief path {path!r} must reside inside {BRIEF_DIR}")

    rev = _run_git(root, ["rev-parse", "--verify", f"{commit}^{{commit}}"])
    if rev.returncode != 0:
        raise BriefError(f"cannot resolve commit {commit!r} in {root}")
    sha = rev.stdout.decode("utf-8", "replace").strip()

    blob = _run_git(root, ["show", f"{sha}:{rel}"])
    if blob.returncode != 0:
        hint = ""
        if (root / rel).exists():
            hint = " (a working-tree copy exists: commit it first; only committed briefs count)"
        raise BriefError(f"missing {rel} at commit {sha[:12]}{hint}")

    text = blob.stdout.decode("utf-8")
    digest = "sha256:" + hashlib.sha256(blob.stdout).hexdigest()

    log = _run_git(root, ["log", "-1", "--format=%H%x00%ae%x00%an%x00%aI", sha, "--", rel])
    author_commit, author_email, author_name, authored_at = sha, "", "", ""
    if log.returncode == 0 and log.stdout.strip():
        parts = log.stdout.decode("utf-8", "replace").strip().split("\x00")
        if len(parts) == 4:
            author_commit, author_email, author_name, authored_at = parts

    head_rev = _run_git(root, ["rev-parse", "--verify", "HEAD^{commit}"])
    uncommitted = False
    if head_rev.returncode == 0 and head_rev.stdout.decode("utf-8", "replace").strip() == sha:
        diff_q = _run_git(root, ["diff", "--quiet", sha, "--", rel])
        uncommitted = diff_q.returncode != 0

    return BriefSource(
        path=rel,
        commit=sha,
        digest=digest,
        text=text,
        author_commit=author_commit,
        author_email=author_email,
        author_name=author_name,
        authored_at=authored_at,
        uncommitted_edits=uncommitted,
    )


def _intersect_prefixes(left: Sequence[str], right: Sequence[str]) -> list[str]:
    narrowed: list[str] = []
    for a in left:
        for b in right:
            if is_protected(a, (b,)):
                if a not in narrowed:
                    narrowed.append(a)
            elif is_protected(b, (a,)):
                if b not in narrowed:
                    narrowed.append(b)
    return narrowed


def combined_bounds(
    document: BriefDocument,
    objective_ids: Sequence[str] | None = None,
) -> EffectiveBounds:
    """Combine standing and objective bounds under protected-wins narrowing rules."""
    if objective_ids is None:
        selected: tuple[Objective, ...] = document.objectives
    else:
        wanted = set(objective_ids)
        selected = tuple(o for o in document.objectives if o.id in wanted)
        missing = sorted(wanted - {o.id for o in selected})
        if missing:
            raise BriefError(f"unknown objective id(s): {', '.join(missing)}")

    notices: list[str] = []
    protected: list[str] = [BRIEF_DIR.rstrip("/") + "/"]
    for p in document.standing.protected:
        if p not in protected:
            protected.append(p)
    for obj in selected:
        for p in obj.protected:
            if p not in protected:
                protected.append(p)

    read_only: list[str] = []
    for p in (*document.standing.read_only, *(p for obj in selected for p in obj.read_only)):
        if not is_protected(p, protected) and p not in read_only:
            read_only.append(p)

    ask_first: list[str] = []
    for p in (
        *document.standing.ask_first_paths,
        *(p for obj in selected for p in obj.ask_first_paths),
    ):
        if not is_protected(p, protected) and not is_protected(p, read_only) and p not in ask_first:
            ask_first.append(p)

    allowed: list[str] | None = None
    for obj in selected:
        if not obj.allowed_paths:
            continue
        if allowed is None:
            allowed = list(obj.allowed_paths)
        else:
            allowed = _intersect_prefixes(allowed, obj.allowed_paths)

    if allowed is not None:
        filtered: list[str] = []
        for p in allowed:
            if is_protected(p, protected) or is_protected(p, read_only):
                notices.append(f"allowed path {p!r} lies inside protected/read_only; protected wins")
            elif p not in filtered:
                filtered.append(p)
        for p in ask_first:
            if not is_protected(p, filtered) and p not in filtered:
                filtered.append(p)
        allowed = filtered

    caps = [obj.max_changed_lines for obj in selected if obj.max_changed_lines is not None]
    max_lines = min(caps) if caps else None

    strictness = {
        **DEFAULT_STRICTNESS,
        **document.standing.strictness(),
        **FIXED_STRICTNESS,
    }

    return EffectiveBounds(
        objective_ids=tuple(o.id for o in selected),
        protected=tuple(protected),
        read_only=tuple(read_only),
        ask_first_paths=tuple(ask_first),
        allowed_paths=None if allowed is None else tuple(allowed),
        max_changed_lines=max_lines,
        strictness=strictness,
        notices=tuple(notices),
    )


def evaluate_brief(
    document: BriefDocument,
    source: BriefSource,
    *,
    owners: Sequence[str] = (),
    today: date,
    objective_ids: Sequence[str] | None = None,
) -> LoadedBrief:
    """Evaluate author authorization, freeze windows, intent gaps, and combined bounds."""
    owner_set = tuple(dict.fromkeys(o.strip().lower() for o in owners if o.strip()))
    if owner_set and source.author_email.lower() not in owner_set:
        raise BriefError(
            f"brief author {source.author_email!r} is not in authorized owners: {', '.join(owner_set)}"
        )

    frozen: list[str] = []
    ended: list[str] = []
    report_first: list[str] = []
    gaps: list[IntentGap] = []
    notices: list[str] = []

    if source.uncommitted_edits:
        notices.append(
            f"working tree has uncommitted edits to {source.path}; evaluating committed {source.commit[:12]}"
        )

    for obj in document.objectives:
        if obj.ended_on(today):
            ended.append(obj.id)
        elif obj.frozen_on(today):
            frozen.append(obj.id)

        obj_gaps: list[IntentGap] = []
        if not obj.success:
            obj_gaps.append(
                IntentGap(obj.id, "no_success_criteria", f"objective {obj.id!r} defines no [[objective.success]]")
            )
        for crit in obj.success:
            if crit.how == "measured" and crit.command is None:
                obj_gaps.append(
                    IntentGap(
                        obj.id,
                        "unmeasurable_criterion",
                        f"metric {crit.metric!r} is 'measured' without a command",
                    )
                )
        gaps.extend(obj_gaps)
        if obj.report_first or obj_gaps:
            report_first.append(obj.id)

    active = tuple(o.id for o in document.objectives if o.id not in (*frozen, *ended))
    if not active:
        raise BriefError(
            f"all objectives are frozen or ended as of {today.isoformat()}"
        )

    target_ids = tuple(objective_ids) if objective_ids else active
    bounds = combined_bounds(document, target_ids)
    notices.extend(bounds.notices)

    return LoadedBrief(
        source=source,
        document=document,
        as_of=today,
        owners_checked=owner_set,
        active=active,
        frozen=tuple(frozen),
        ended=tuple(ended),
        report_first=tuple(report_first),
        gaps=tuple(gaps),
        bounds=bounds,
        notices=tuple(notices),
    )


def load_brief(
    repo: str | Path,
    commit: str = "HEAD",
    *,
    path: str = BRIEF_PATH,
    owners: Sequence[str] = (),
    today: date | None = None,
    objective_ids: Sequence[str] | None = None,
) -> LoadedBrief:
    """Read, parse, and evaluate ``.agent/brief.toml`` committed at ``commit``."""
    source = read_committed_brief(repo, commit, path)
    document = parse_brief(source.text)
    return evaluate_brief(
        document,
        source,
        owners=owners,
        today=today or date.today(),
        objective_ids=objective_ids,
    )
