# Copyright 2026 Tauric Research
# SPDX-License-Identifier: Apache-2.0

"""Capability taxonomy: family/domain classification for tools and skills."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trading_r1.contract.spec import ToolSpec
    from trading_r1.runtime.skill_registry import SkillRegistry
from trading_r1.runtime.tool_registry import ToolRegistry

FAMILIES: frozenset[str] = frozenset({"web", "core", "data", "compute", "workflow"})
FOUNDATION_FAMILIES: frozenset[str] = frozenset({"web", "core"})


@dataclass(frozen=True)
class DomainSpec:
    """One subject domain: its display title and catalog ordering."""

    title: str
    order: int


DOMAIN_SPECS: dict[str, DomainSpec] = {
    "equity": DomainSpec("Equity", 10),
    "valuation": DomainSpec("Valuation", 20),
    "modeling": DomainSpec("Financial modeling", 25),
    "statistics": DomainSpec("Statistics", 30),
    "technical": DomainSpec("Technical analysis", 35),
    "risk": DomainSpec("Risk", 40),
    "portfolio": DomainSpec("Portfolio", 50),
    "fixed_income": DomainSpec("Fixed income", 60),
    "derivatives": DomainSpec("Derivatives", 70),
    "market": DomainSpec("Markets", 80),
    "macro": DomainSpec("Economics", 85),
}
DOMAINS: frozenset[str] = frozenset(DOMAIN_SPECS)


def classify_tool(spec: ToolSpec) -> tuple[str, str | None]:
    """Return ``(family, domain)`` derived from a tool's ``display_name``."""
    parts = spec.display_name.split(".")
    family = parts[0]
    domain = parts[1] if family in ("data", "compute") and len(parts) >= 3 else None
    return family, domain


def classify_issues(
    registry: ToolRegistry, skill_registry: SkillRegistry | None = None
) -> list[str]:
    """Validate that every tool and skill resolves to a known family and domain."""
    issues: list[str] = []
    for spec in [*registry.core_tools(), *registry.deferred_tools()]:
        family, domain = classify_tool(spec)
        if family not in FAMILIES:
            issues.append(f"tool {spec.display_name!r}: unknown family {family!r}")
        if family in ("data", "compute"):
            if domain is None:
                issues.append(f"tool {spec.display_name!r}: {family} tool without a domain segment")
            elif domain not in DOMAINS:
                issues.append(f"tool {spec.display_name!r}: unknown domain {domain!r}")
    if skill_registry is not None:
        for name in skill_registry.names():
            sk = skill_registry.get(name)
            if not sk.domain:
                issues.append(f"skill {name!r}: no `domain` declared")
            elif sk.domain not in DOMAINS:
                issues.append(f"skill {name!r}: unknown domain {sk.domain!r}")
    return issues
