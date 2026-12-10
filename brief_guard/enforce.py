"""Glue between .agent/brief.toml bounds and candidate Git-diff enforcement."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from pathlib import Path

from brief_guard.diffcheck import (
    BoundHit,
    BoundsReport,
    BoundsSpec,
    build_bounds_report,
    check_contract_command,
    diff_facts,
    digest_text,
)
from brief_guard.load import EffectiveBounds, LoadedBrief, load_brief
from brief_guard.vocabulary import BRIEF_DIR, BRIEF_PATH


class BoundsDivergence(ValueError):
    """Raised when a committed candidate patch diverges from the diff that was checked."""


def bounds_spec(
    bounds: EffectiveBounds,
    *,
    contract_command: Sequence[str] | None = None,
) -> BoundsSpec:
    """Convert ``EffectiveBounds`` into a ``BoundsSpec`` for ``diffcheck``."""
    protected = tuple(dict.fromkeys((*bounds.protected, *bounds.read_only)))
    if bounds.allowed_paths is None:
        allowed: tuple[str, ...] = ()
    elif len(bounds.allowed_paths) == 0:
        # Disjoint objectives share no allowed paths: lock to BRIEF_DIR (which is protected),
        # so every possible edit hits either outside_allowed_paths or brief_edit.
        allowed = (BRIEF_DIR,)
    else:
        allowed = tuple(bounds.allowed_paths)

    return BoundsSpec(
        protected=protected,
        ask_first_paths=tuple(bounds.ask_first_paths),
        allowed_paths=allowed,
        max_changed_lines=bounds.max_changed_lines,
        strictness=dict(bounds.strictness),
        contract_command=tuple(contract_command) if contract_command else None,
    )


def check_diff_against_brief(
    repo: str | Path,
    *,
    base_commit: str = "HEAD",
    head_commit: str | None = None,
    brief_commit: str | None = None,
    brief_path: str = BRIEF_PATH,
    owners: Sequence[str] = (),
    today: date | None = None,
    objective_ids: Sequence[str] | None = None,
    contract_command: Sequence[str] | None = None,
    parent_contract_dir: str | Path | None = None,
) -> tuple[LoadedBrief, BoundsReport]:
    """Load the committed brief at ``brief_commit`` (defaults to ``base_commit``) and evaluate diff bounds."""
    loaded = load_brief(
        repo,
        commit=brief_commit or base_commit,
        path=brief_path,
        owners=owners,
        today=today,
        objective_ids=objective_ids,
    )
    spec = bounds_spec(loaded.bounds, contract_command=contract_command)
    facts = diff_facts(repo, base_commit=base_commit, head_commit=head_commit)

    contract_hit: BoundHit | None = None
    if spec.applies("contract_change") and spec.contract_command and parent_contract_dir is not None:
        contract_hit = check_contract_command(
            spec.contract_command,
            parent_dir=parent_contract_dir,
            candidate_dir=repo,
            strictness=spec.level("contract_change"),
        )

    report = build_bounds_report(facts, spec, contract_hit=contract_hit)
    return loaded, report


def verify_committed(
    repo: str | Path,
    base_commit: str,
    candidate_commit: str,
    checked_report: BoundsReport,
) -> None:
    """Confirm the committed candidate tree matches the exact patch digest evaluated earlier."""
    committed_facts = diff_facts(repo, base_commit=base_commit, head_commit=candidate_commit)
    actual_digest = digest_text(committed_facts.patch)
    if actual_digest != checked_report.diff_digest:
        raise BoundsDivergence(
            f"committed diff digest {actual_digest} diverged from checked report {checked_report.diff_digest}"
        )
