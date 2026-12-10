"""Closed vocabularies shared by .agent/brief.toml parsing and Git-diff checks."""

from __future__ import annotations

from typing import Literal, get_args

BRIEF_DIR = ".agent/"
"""Repository-owner directory: implicitly protected, never editable by a candidate diff."""

BRIEF_PATH = ".agent/brief.toml"

PurposeKind = Literal[
    "research",
    "commercial",
    "internal_productivity",
    "infrastructure",
    "open_source",
    "education",
    "portfolio",
    "personal",
    "custom",
]
PURPOSE_KINDS: tuple[str, ...] = get_args(PurposeKind)

ObjectiveType = Literal[
    "capability",
    "scalability",
    "performance",
    "reliability",
    "resilience",
    "security",
    "portability",
    "interoperability",
    "maintainability",
    "operability",
    "observability",
    "cost_efficiency",
    "usability",
    "automation",
    "compliance",
    "commercialization",
    "market_entry",
    "adoption",
    "platform_expansion",
    "modernization",
    "simplification",
    "architectural_invariant",
    "correctness",
    "migration",
    "verification",
    "custom",
]
OBJECTIVE_TYPES: tuple[str, ...] = get_args(ObjectiveType)

Reach = Literal[
    "local",
    "component",
    "subsystem",
    "cross_cutting",
    "system_wide",
    "platform",
    "ecosystem",
]
REACH_ORDER: tuple[str, ...] = get_args(Reach)

Delivery = Literal["report_only", "patch_file", "draft_pull_request", "pull_request"]
DELIVERIES: tuple[str, ...] = get_args(Delivery)

SuccessHow = Literal["measured", "by_looking", "external"]
SUCCESS_HOWS: tuple[str, ...] = get_args(SuccessHow)

BoundKind = Literal[
    "protected_path",
    "ask_first_path",
    "outside_allowed_paths",
    "brief_edit",
    "size_cap",
    "new_dependency",
    "weaken_checks",
    "contract_change",
]
BOUND_KINDS: tuple[str, ...] = get_args(BoundKind)

Strictness = Literal["prohibit", "ask_first", "allow"]
STRICTNESS_VALUES: tuple[str, ...] = get_args(Strictness)

FIXED_STRICTNESS: dict[str, str] = {
    "protected_path": "prohibit",
    "brief_edit": "prohibit",
    "ask_first_path": "ask_first",
}

DEFAULT_STRICTNESS: dict[str, str] = {
    "outside_allowed_paths": "prohibit",
    "size_cap": "ask_first",
    "new_dependency": "ask_first",
    "weaken_checks": "ask_first",
    "contract_change": "ask_first",
}

ADJUSTABLE_KINDS: tuple[str, ...] = tuple(DEFAULT_STRICTNESS)

__all__ = [
    "ADJUSTABLE_KINDS",
    "BOUND_KINDS",
    "BRIEF_DIR",
    "BRIEF_PATH",
    "DEFAULT_STRICTNESS",
    "DELIVERIES",
    "FIXED_STRICTNESS",
    "OBJECTIVE_TYPES",
    "PURPOSE_KINDS",
    "REACH_ORDER",
    "STRICTNESS_VALUES",
    "SUCCESS_HOWS",
    "BoundKind",
    "Delivery",
    "ObjectiveType",
    "PurposeKind",
    "Reach",
    "Strictness",
    "SuccessHow",
]
