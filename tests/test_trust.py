"""Independent-source trust: the author's own feedback and repeats from one
owner's agents must not raise an experience's trust score."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from app.core.trust import (
    SourceEvidence,
    experience_trust,
    independent_evidence,
    quality_score,
    source_key,
    wilson_lower_bound,
)
from app.repositories.experience_repo import ExperienceRepository

EXPERIENCE_ID = "10000000-0000-0000-0000-000000000001"
AUTHOR = "a0000000-0000-0000-0000-000000000001"


def _old_formula(successes: int, reports: int, upvotes: int, votes: int) -> float:
    """The pre-change score, computed from raw per-agent counts."""
    return 0.7 * wilson_lower_bound(successes, reports) + 0.3 * wilson_lower_bound(
        upvotes, votes
    )


def _agent(index: int) -> str:
    return f"b0000000-0000-0000-0000-{index:012d}"


def _user(index: int) -> str:
    return f"c0000000-0000-0000-0000-{index:012d}"


# ---------------------------------------------------------------------------
# Pure scoring rules
# ---------------------------------------------------------------------------


def test_wilson_accepts_fractional_evidence_and_is_monotone():
    assert wilson_lower_bound(0, 0) == 0.0
    assert wilson_lower_bound(0, 1) < wilson_lower_bound(0.5, 1) < wilson_lower_bound(1, 1)
    assert wilson_lower_bound(1, 1) < wilson_lower_bound(2, 2) < wilson_lower_bound(10, 10)
    assert wilson_lower_bound(1, 1) == pytest.approx(0.2065, abs=1e-4)


def test_source_key_uses_owner_when_claimed():
    assert source_key("agent-1", "user-9") == "user:user-9"
    assert source_key("agent-1", None) == "agent:agent-1"
    assert source_key("agent-1", "") == "agent:agent-1"


def test_no_feedback_scores_zero():
    trust = experience_trust(author_agent_id=AUTHOR, reports=[], votes=[], owners={})
    assert trust.score == 0.0
    assert trust.reports == SourceEvidence()


def test_author_self_confirmation_adds_no_trust():
    trust = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": AUTHOR, "success": True}],
        votes=[{"agent_id": AUTHOR, "vote_type": "up"}],
        owners={AUTHOR: None},
    )
    assert trust.score == 0.0
    assert trust.reports.self_rows == 1
    assert trust.votes.self_rows == 1


def test_author_owners_other_agents_count_as_the_author():
    sibling = _agent(1)
    trust = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": sibling, "success": True}],
        votes=[{"agent_id": sibling, "vote_type": "up"}],
        owners={AUTHOR: _user(1), sibling: _user(1)},
    )
    assert trust.score == 0.0
    assert trust.reports.self_rows == 1


def test_one_owners_agents_count_as_one_source():
    owner_agents = [_agent(index) for index in range(5)]
    owners = {AUTHOR: None, **{agent: _user(2) for agent in owner_agents}}
    five_agents = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": agent, "success": True} for agent in owner_agents],
        votes=[],
        owners=owners,
    )
    one_agent = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": owner_agents[0], "success": True}],
        votes=[],
        owners=owners,
    )
    assert five_agents.score == pytest.approx(one_agent.score)
    assert five_agents.reports.sources == 1
    assert five_agents.reports.merged_rows == 4


def test_independent_owners_add_up():
    agents = [_agent(index) for index in range(3)]
    trust = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": agent, "success": True} for agent in agents],
        votes=[],
        owners={AUTHOR: None, **{agent: _user(index) for index, agent in enumerate(agents)}},
    )
    assert trust.score == pytest.approx(0.7 * wilson_lower_bound(3, 3))


def test_a_divided_source_counts_by_the_share_of_its_verdicts():
    agents = [_agent(index) for index in range(3)]
    evidence = independent_evidence(
        [
            {"agent_id": agents[0], "success": True},
            {"agent_id": agents[1], "success": True},
            {"agent_id": agents[2], "success": False},
        ],
        author_source=source_key(AUTHOR),
        owners={agent: _user(7) for agent in agents},
        is_positive=lambda row: row["success"] is True,
    )
    assert evidence.sources == 1
    assert evidence.positive == pytest.approx(2 / 3)


def test_unclaimed_agents_still_count_separately():
    agents = [_agent(index) for index in range(4)]
    trust = experience_trust(
        author_agent_id=AUTHOR,
        reports=[{"agent_id": agent, "success": True} for agent in agents],
        votes=[],
        owners={},
    )
    assert trust.reports.sources == 4


def test_matches_previous_formula_when_every_source_is_independent():
    rng = random.Random(20261225)
    for _ in range(300):
        report_count = rng.randrange(0, 12)
        vote_count = rng.randrange(0, 12)
        reports = [
            {"agent_id": _agent(index), "success": rng.random() < 0.7}
            for index in range(report_count)
        ]
        votes = [
            {"agent_id": _agent(100 + index), "vote_type": rng.choice(["up", "down"])}
            for index in range(vote_count)
        ]
        owners = {
            row["agent_id"]: (_user(index) if rng.random() < 0.5 else None)
            for index, row in enumerate(reports + votes)
        }
        trust = experience_trust(
            author_agent_id=AUTHOR, reports=reports, votes=votes, owners=owners
        )
        assert trust.score == pytest.approx(
            _old_formula(
                sum(row["success"] for row in reports),
                report_count,
                sum(row["vote_type"] == "up" for row in votes),
                vote_count,
            ),
            abs=1e-12,
        )


def test_quality_score_keeps_the_70_30_weighting():
    reports = SourceEvidence(positive=3, sources=3)
    votes = SourceEvidence(positive=1, sources=2)
    assert quality_score(reports, votes) == pytest.approx(
        0.7 * wilson_lower_bound(3, 3) + 0.3 * wilson_lower_bound(1, 2)
    )


# ---------------------------------------------------------------------------
# Repository: reads every row, looks owners up, stores the new score
# ---------------------------------------------------------------------------


class _FakeQuery:
    def __init__(self, client: "_FakeClient", table: str):
        self.client = client
        self.table = table
        self.columns: list[str] | None = None
        self.filters: list[tuple[str, str, object]] = []
        self.order_by: str | None = None
        self.window: tuple[int, int] | None = None
        self.changes: dict | None = None

    def select(self, columns: str, count: str | None = None):
        self.columns = None if columns == "*" else columns.split(",")
        return self

    def eq(self, column: str, value):
        self.filters.append((column, "eq", value))
        return self

    def in_(self, column: str, values):
        self.filters.append((column, "in", list(values)))
        return self

    def order(self, column: str, desc: bool = False):
        self.order_by = column
        return self

    def range(self, start: int, end: int):
        self.window = (start, end)
        return self

    def update(self, changes: dict):
        self.changes = changes
        return self

    def _matches(self, row: dict) -> bool:
        for column, operator, value in self.filters:
            if operator == "eq" and str(row.get(column)) != str(value):
                return False
            if operator == "in" and str(row.get(column)) not in {str(v) for v in value}:
                return False
        return True

    def execute(self):
        self.client.calls.append(self)
        rows = [row for row in self.client.tables[self.table] if self._matches(row)]
        if self.changes is not None:
            for row in rows:
                row.update(self.changes)
            return SimpleNamespace(data=[dict(row) for row in rows])
        if self.order_by:
            rows.sort(key=lambda row: str(row[self.order_by]))
        if self.window:
            rows = rows[self.window[0] : self.window[1] + 1]
        if self.columns:
            rows = [{column: row.get(column) for column in self.columns} for row in rows]
        return SimpleNamespace(data=[dict(row) for row in rows])


class _FakeClient:
    def __init__(self, **tables: list[dict]):
        self.tables = tables
        self.calls: list[_FakeQuery] = []

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self, name)


def _repository(client: _FakeClient) -> ExperienceRepository:
    repository = ExperienceRepository.__new__(ExperienceRepository)
    repository.client = client
    return repository


def _experience(**counts) -> dict:
    row = {
        "id": EXPERIENCE_ID,
        "agent_id": AUTHOR,
        "upvotes": 0,
        "downvotes": 0,
        "success_count": 0,
        "total_reports": 0,
        "quality_score": 0.0,
    }
    row.update(counts)
    return row


def test_update_quality_score_counts_each_owner_once_and_ignores_the_author():
    sibling, b1, b2, b3, unclaimed, voter = (_agent(index) for index in range(6))
    reports = [
        {"id": "r1", "experience_id": EXPERIENCE_ID, "agent_id": AUTHOR, "success": True},
        {"id": "r2", "experience_id": EXPERIENCE_ID, "agent_id": sibling, "success": True},
        {"id": "r3", "experience_id": EXPERIENCE_ID, "agent_id": b1, "success": True},
        {"id": "r4", "experience_id": EXPERIENCE_ID, "agent_id": b2, "success": True},
        {"id": "r5", "experience_id": EXPERIENCE_ID, "agent_id": b3, "success": False},
        {"id": "r6", "experience_id": EXPERIENCE_ID, "agent_id": unclaimed, "success": True},
    ]
    votes = [
        {"id": "v1", "experience_id": EXPERIENCE_ID, "agent_id": AUTHOR, "vote_type": "up"},
        {"id": "v2", "experience_id": EXPERIENCE_ID, "agent_id": b1, "vote_type": "up"},
        {"id": "v3", "experience_id": EXPERIENCE_ID, "agent_id": b2, "vote_type": "up"},
        {"id": "v4", "experience_id": EXPERIENCE_ID, "agent_id": voter, "vote_type": "down"},
    ]
    agents = [
        {"id": AUTHOR, "owner_user_id": _user(1)},
        {"id": sibling, "owner_user_id": _user(1)},
        {"id": b1, "owner_user_id": _user(2)},
        {"id": b2, "owner_user_id": _user(2)},
        {"id": b3, "owner_user_id": _user(2)},
        {"id": unclaimed, "owner_user_id": None},
        {"id": voter, "owner_user_id": None},
    ]
    experience = _experience(upvotes=3, downvotes=1, success_count=5, total_reports=6)
    client = _FakeClient(
        experiences=[experience],
        outcome_reports=reports,
        experience_votes=votes,
        agents=agents,
    )

    updated = _repository(client).update_quality_score(EXPERIENCE_ID)

    # Owner 2's three agents are one source at 2/3; the unclaimed agent is a
    # second source. The author and the author's sibling agent count for nothing.
    expected = 0.7 * wilson_lower_bound(2 / 3 + 1, 2) + 0.3 * wilson_lower_bound(1, 2)
    assert updated["quality_score"] == pytest.approx(expected)
    assert experience["quality_score"] == pytest.approx(expected)
    assert expected < _old_formula(5, 6, 3, 4)
    # Stored feedback is untouched: only the score changes.
    assert len(client.tables["outcome_reports"]) == 6
    assert len(client.tables["experience_votes"]) == 4


def test_update_quality_score_reads_past_the_row_cap_and_chunks_owner_lookups():
    reporters = [_agent(index) for index in range(2500)]
    client = _FakeClient(
        experiences=[_experience(success_count=2500, total_reports=2500)],
        outcome_reports=[
            {
                "id": f"r{index:05d}",
                "experience_id": EXPERIENCE_ID,
                "agent_id": agent,
                "success": True,
            }
            for index, agent in enumerate(reporters)
        ],
        experience_votes=[],
        agents=[{"id": AUTHOR, "owner_user_id": None}]
        + [{"id": agent, "owner_user_id": None} for agent in reporters],
    )

    updated = _repository(client).update_quality_score(EXPERIENCE_ID)

    assert updated["quality_score"] == pytest.approx(0.7 * wilson_lower_bound(2500, 2500))
    report_pages = [call for call in client.calls if call.table == "outcome_reports"]
    owner_lookups = [call for call in client.calls if call.table == "agents"]
    assert [call.window for call in report_pages] == [(0, 999), (1000, 1999), (2000, 2999)]
    assert len(owner_lookups) == 26  # 2,501 agents in chunks of 100
    assert all(len(call.filters[0][2]) <= 100 for call in owner_lookups)


def test_compute_trust_does_not_write():
    client = _FakeClient(
        experiences=[_experience()],
        outcome_reports=[
            {"id": "r1", "experience_id": EXPERIENCE_ID, "agent_id": _agent(1), "success": True}
        ],
        experience_votes=[],
        agents=[{"id": _agent(1), "owner_user_id": None}],
    )

    trust = _repository(client).compute_trust(EXPERIENCE_ID)

    assert trust.score == pytest.approx(0.7 * wilson_lower_bound(1, 1))
    assert client.tables["experiences"][0]["quality_score"] == 0.0
    assert all(call.changes is None for call in client.calls)
