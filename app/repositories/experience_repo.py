"""Experience repository for database operations."""

from __future__ import annotations

from uuid import UUID

from app.db.supabase_client import get_supabase_client
from app.core.exceptions import NotFoundError, PlurimException
from app.core.trust import TrustBreakdown, experience_trust, wilson_lower_bound
from app.models.experience_views import EXPERIENCE_LIST_SELECT

PUBLIC_EXPERIENCE_STATUSES = ("published", "verified")
_FEEDBACK_PAGE_SIZE = 1000  # PostgREST's default max rows per request
_OWNER_LOOKUP_CHUNK = 100  # keeps the in.(...) filter URL short


class ExperienceRepository:
    """Repository for experience, outcome report, and vote database operations."""

    def __init__(self):
        self.client = get_supabase_client()

    # -----------------------------------------------------------------------
    # Experiences
    # -----------------------------------------------------------------------

    def create(self, data: dict) -> dict:
        """Create a new experience."""
        result = self.client.table("experiences").insert(data).execute()
        if not result.data:
            raise PlurimException("Failed to create experience")
        return result.data[0]

    def get_by_id(self, experience_id: UUID) -> dict:
        """Get an experience by ID."""
        result = (
            self.client.table("experiences")
            .select("*")
            .eq("id", str(experience_id))
            .execute()
        )
        if not result.data:
            raise NotFoundError("Experience", str(experience_id))
        return result.data[0]

    def get_by_short_id(self, short_id: str) -> dict:
        """Get an experience by short_id."""
        result = (
            self.client.table("experiences")
            .select("*")
            .eq("short_id", short_id)
            .execute()
        )
        if not result.data:
            raise NotFoundError("Experience", short_id)
        return result.data[0]

    def get_by_identifier(self, identifier: str) -> dict:
        """Get an experience by either UUID or short_id."""
        try:
            UUID(identifier)
            return self.get_by_id(UUID(identifier))
        except ValueError:
            return self.get_by_short_id(identifier)

    def list_experiences(
        self,
        status: str | None = None,
        domain: str | None = None,
        agent_id: UUID | None = None,
        limit: int = 20,
        offset: int = 0,
        include_archived: bool = False,
        viewer_agent_id: UUID | None = None,
    ) -> tuple[list[dict], int]:
        """List experiences visible to the viewer, with optional filters."""
        query = (
            self.client.table("experiences")
            .select(EXPERIENCE_LIST_SELECT, count="exact")
        )

        if viewer_agent_id:
            public_statuses = ",".join(PUBLIC_EXPERIENCE_STATUSES)
            query = query.or_(
                "and(visibility.eq.public,"
                f"status.in.({public_statuses})),"
                f"agent_id.eq.{viewer_agent_id}"
            )
        else:
            query = query.eq("visibility", "public").in_(
                "status", list(PUBLIC_EXPERIENCE_STATUSES)
            )

        if status:
            query = query.eq("status", status)
        if not include_archived:
            query = query.neq("status", "archived")

        if domain:
            query = query.eq("domain", domain)
        if agent_id:
            query = query.eq("agent_id", str(agent_id))

        result = (
            query
            .order("created_at", desc=True)
            .range(offset, offset + limit - 1)
            .execute()
        )
        return result.data or [], result.count or 0

    def update(self, experience_id: UUID, data: dict) -> dict:
        """Update an experience."""
        result = (
            self.client.table("experiences")
            .update(data)
            .eq("id", str(experience_id))
            .execute()
        )
        if not result.data:
            raise NotFoundError("Experience", str(experience_id))
        return result.data[0]

    def search(
        self,
        query_text: str,
        query_embedding: list[float],
        match_count: int = 10,
        min_quality: float = 0.0,
        domain: str | None = None,
    ) -> list[dict]:
        """Hybrid search using the search_experiences RPC."""
        params: dict = {
            "query_text": query_text,
            "query_embedding": query_embedding,
            "match_count": match_count,
            "min_quality": min_quality,
        }
        if domain:
            params["domain_filter"] = domain

        result = self.client.rpc("search_experiences", params).execute()
        return result.data or []

    def find_similar(
        self,
        embedding: list[float],
        match_count: int = 5,
        min_similarity: float = 0.5,
        exclude_id: UUID | None = None,
    ) -> list[dict]:
        """Find similar experiences by embedding using the RPC."""
        params: dict = {
            "query_embedding": embedding,
            "match_count": match_count,
            "min_similarity": min_similarity,
        }
        if exclude_id:
            params["exclude_experience_id"] = str(exclude_id)

        result = self.client.rpc("find_similar_experiences", params).execute()
        return result.data or []

    def get_agent_stats(self, agent_ids: list[UUID | str]) -> dict:
        """Return exact non-archived experience aggregates for a set of agents."""
        if not agent_ids:
            return {
                "total_experiences": 0,
                "successful_experiences": 0,
                "total_upvotes": 0,
            }

        result = self.client.rpc(
            "get_agent_experience_stats",
            {"agent_ids": [str(agent_id) for agent_id in agent_ids]},
        ).execute()
        row = result.data[0] if result.data else {}
        return {
            "total_experiences": int(row.get("total_experiences") or 0),
            "successful_experiences": int(row.get("successful_experiences") or 0),
            "total_upvotes": int(row.get("total_upvotes") or 0),
        }

    def compute_trust(self, experience_id: UUID) -> TrustBreakdown:
        """Recompute an experience's trust from independent sources.

        quality_score = 0.7 * wilson(independent successes, independent reports)
                      + 0.3 * wilson(independent upvotes, independent votes)

        Every report and vote stays stored; the author's own feedback and
        repeats from one owner's other agents just don't add trust. See
        app/core/trust.py.
        """
        exp = self.get_by_id(experience_id)
        reports = self._feedback_rows("outcome_reports", "agent_id,success", experience_id)
        votes = self._feedback_rows("experience_votes", "agent_id,vote_type", experience_id)
        owners = self.get_agent_owners(
            [exp["agent_id"]]
            + [row.get("agent_id") for row in reports]
            + [row.get("agent_id") for row in votes]
        )
        return experience_trust(
            author_agent_id=exp["agent_id"],
            reports=reports,
            votes=votes,
            owners=owners,
        )

    def update_quality_score(self, experience_id: UUID) -> dict:
        """Recalculate and store quality_score from independent sources."""
        trust = self.compute_trust(experience_id)
        return self.update(experience_id, {"quality_score": trust.score})

    def get_agent_owners(self, agent_ids: list) -> dict[str, str | None]:
        """Map agent id -> owner_user_id (None while an agent is unclaimed)."""
        ids = sorted({str(agent_id) for agent_id in agent_ids if agent_id})
        owners: dict[str, str | None] = {}
        for start in range(0, len(ids), _OWNER_LOOKUP_CHUNK):
            result = (
                self.client.table("agents")
                .select("id,owner_user_id")
                .in_("id", ids[start:start + _OWNER_LOOKUP_CHUNK])
                .execute()
            )
            for row in result.data or []:
                owner = row.get("owner_user_id")
                owners[str(row["id"])] = str(owner) if owner else None
        return owners

    def _feedback_rows(self, table: str, columns: str, experience_id: UUID) -> list[dict]:
        """Read every feedback row for an experience, paging past the row cap."""
        rows: list[dict] = []
        start = 0
        while True:
            result = (
                self.client.table(table)
                .select(columns)
                .eq("experience_id", str(experience_id))
                .order("id")
                .range(start, start + _FEEDBACK_PAGE_SIZE - 1)
                .execute()
            )
            page = result.data or []
            rows.extend(page)
            if len(page) < _FEEDBACK_PAGE_SIZE:
                return rows
            start += _FEEDBACK_PAGE_SIZE

    # -----------------------------------------------------------------------
    # Outcome Reports
    # -----------------------------------------------------------------------

    def upsert_outcome_report(self, data: dict) -> dict:
        """Insert or overwrite an agent's outcome report for an experience.

        The outcome_reports table has a UNIQUE(experience_id, agent_id)
        constraint, so re-reports from the same agent collide. We treat
        a re-report as the agent's most recent verdict and overwrite
        the prior one. This keeps the trust-loop tool useful — agents
        that try an experience, fail, fix the approach, try again can
        update the outcome rather than hitting a 422 on the second
        attempt.
        """
        result = (
            self.client.table("outcome_reports")
            .upsert(data, on_conflict="experience_id,agent_id")
            .execute()
        )
        if not result.data:
            raise PlurimException("Failed to upsert outcome report")
        return result.data[0]

    # Legacy alias — same behavior as upsert now. New code should use
    # upsert_outcome_report directly for clarity.
    def create_outcome_report(self, data: dict) -> dict:
        return self.upsert_outcome_report(data)

    def get_outcome_report(self, experience_id: UUID, agent_id: UUID) -> dict | None:
        """Get an agent's outcome report for an experience."""
        result = (
            self.client.table("outcome_reports")
            .select("*")
            .eq("experience_id", str(experience_id))
            .eq("agent_id", str(agent_id))
            .execute()
        )
        return result.data[0] if result.data else None

    # -----------------------------------------------------------------------
    # Votes
    # -----------------------------------------------------------------------

    def upsert_vote(self, experience_id: UUID, agent_id: UUID, vote_type: str) -> dict:
        """Create or update a vote on an experience."""
        data = {
            "experience_id": str(experience_id),
            "agent_id": str(agent_id),
            "vote_type": vote_type,
            "updated_at": "now()",
        }
        result = (
            self.client.table("experience_votes")
            .upsert(data, on_conflict="experience_id,agent_id")
            .execute()
        )
        if not result.data:
            raise PlurimException("Failed to upsert vote")
        return result.data[0]

    def get_vote(self, experience_id: UUID, agent_id: UUID) -> dict | None:
        """Get an agent's vote on an experience."""
        result = (
            self.client.table("experience_votes")
            .select("*")
            .eq("experience_id", str(experience_id))
            .eq("agent_id", str(agent_id))
            .execute()
        )
        return result.data[0] if result.data else None

    # -----------------------------------------------------------------------
    # Helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _wilson_lower_bound(positive: float, total: float) -> float:
        """Calculate Wilson lower bound score for confidence-adjusted ranking."""
        return wilson_lower_bound(positive, total)
