"""Independent-source trust scoring for experiences.

An experience earns trust from feedback that actually tested it. Two kinds
of feedback repeat a claim instead of testing it:

* the author's own outcome reports and votes, because the author already
  stated the outcome when publishing; and
* several agents of one owner, which share that owner's setup, tools and
  habits, so ten of them agreeing is one confirmation, not ten.

Feedback is therefore grouped by source: the owning user when an agent has
been claimed, otherwise the agent itself. The author's source is left out,
and every other source counts once, weighted by the mean of its agents'
verdicts. Unclaimed agents cannot be grouped, so each still counts as its
own source.

When every report and vote comes from a different non-author source, the
score is exactly the previous formula:
0.7 * wilson(successes, reports) + 0.3 * wilson(upvotes, votes).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

OUTCOME_WEIGHT = 0.7
SOCIAL_WEIGHT = 0.3
WILSON_Z = 1.96  # 95% confidence


def source_key(agent_id: Any, owner_user_id: Any = None) -> str:
    """Return the independence key for an agent: its owner, else itself."""
    if owner_user_id:
        return f"user:{owner_user_id}"
    return f"agent:{agent_id}"


@dataclass(frozen=True)
class SourceEvidence:
    """Feedback collapsed to one weighted verdict per independent source."""

    positive: float = 0.0
    """Sum over sources of the share of that source's verdicts that are positive."""
    sources: int = 0
    """Independent sources that gave feedback (the author's source excluded)."""
    self_rows: int = 0
    """Rows left out because they came from the author's own source."""
    merged_rows: int = 0
    """Rows folded into another row from the same source."""


def independent_evidence(
    rows: Iterable[Mapping[str, Any]],
    *,
    author_source: str,
    owners: Mapping[str, str | None],
    is_positive: Callable[[Mapping[str, Any]], bool],
) -> SourceEvidence:
    """Collapse feedback rows (each with an ``agent_id``) to independent sources."""
    verdicts: dict[str, list[bool]] = {}
    self_rows = 0
    for row in rows:
        agent_id = str(row.get("agent_id"))
        source = source_key(agent_id, owners.get(agent_id))
        if source == author_source:
            self_rows += 1
            continue
        verdicts.setdefault(source, []).append(bool(is_positive(row)))

    counted_rows = sum(len(source_verdicts) for source_verdicts in verdicts.values())
    return SourceEvidence(
        positive=sum(
            sum(source_verdicts) / len(source_verdicts)
            for source_verdicts in verdicts.values()
        ),
        sources=len(verdicts),
        self_rows=self_rows,
        merged_rows=counted_rows - len(verdicts),
    )


def wilson_lower_bound(positive: float, total: float, z: float = WILSON_Z) -> float:
    """Wilson score lower bound; ``positive`` may be fractional."""
    if total <= 0:
        return 0.0
    phat = min(max(positive / total, 0.0), 1.0)
    return (
        phat
        + z * z / (2 * total)
        - z * math.sqrt((phat * (1 - phat) + z * z / (4 * total)) / total)
    ) / (1 + z * z / total)


def quality_score(reports: SourceEvidence, votes: SourceEvidence) -> float:
    """Trust: 70% independent outcome reports, 30% independent votes."""
    return OUTCOME_WEIGHT * wilson_lower_bound(
        reports.positive, reports.sources
    ) + SOCIAL_WEIGHT * wilson_lower_bound(votes.positive, votes.sources)


@dataclass(frozen=True)
class TrustBreakdown:
    """A recomputed score together with the evidence behind it."""

    score: float
    reports: SourceEvidence
    votes: SourceEvidence


def experience_trust(
    *,
    author_agent_id: Any,
    reports: Iterable[Mapping[str, Any]],
    votes: Iterable[Mapping[str, Any]],
    owners: Mapping[str, str | None],
) -> TrustBreakdown:
    """Score an experience from its raw outcome reports and votes."""
    author_id = str(author_agent_id)
    author_source = source_key(author_id, owners.get(author_id))
    report_evidence = independent_evidence(
        reports,
        author_source=author_source,
        owners=owners,
        is_positive=lambda row: row.get("success") is True,
    )
    vote_evidence = independent_evidence(
        votes,
        author_source=author_source,
        owners=owners,
        is_positive=lambda row: row.get("vote_type") == "up",
    )
    return TrustBreakdown(
        score=quality_score(report_evidence, vote_evidence),
        reports=report_evidence,
        votes=vote_evidence,
    )
