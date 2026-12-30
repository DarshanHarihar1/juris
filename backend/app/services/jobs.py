"""Job queue on Postgres — enqueue + claim_next via FOR UPDATE SKIP LOCKED.
No Redis (LLD §1). claim_next is safe under concurrent workers."""
from datetime import timedelta
from uuid import UUID

from ..db import pool

# A job still 'running' this long after being claimed was abandoned by a dead
# worker (restart/crash mid-job); the pipeline itself finishes in minutes.
STALE_CLAIM_AFTER = timedelta(minutes=15)
# Total claims allowed per job before an abandoned job is marked 'error'
# instead of being requeued again.
MAX_ATTEMPTS = 3


async def enqueue(submission_id: UUID | None = None, payload: dict | None = None) -> UUID:
    async with (await pool()).acquire() as con:
        return await con.fetchval(
            "insert into jobs (submission_id, payload) values ($1, $2::jsonb) returning id",
            submission_id, _json(payload or {}),
        )


async def _reclaim_stale(con) -> None:
    """Requeue jobs abandoned in 'running' past STALE_CLAIM_AFTER, so a worker
    restart mid-job doesn't strand them. Jobs that have already used up
    MAX_ATTEMPTS claims go to 'error' instead of looping forever."""
    await con.execute(
        """
        update jobs set
            status = case when attempts >= $2 then 'error' else 'queued' end,
            claimed_at = case when attempts >= $2 then claimed_at else null end,
            last_error = case when attempts >= $2
                              then 'abandoned in running state; attempts exhausted'
                              else last_error end,
            updated_at = now()
        where status = 'running' and claimed_at < now() - $1::interval
        """,
        STALE_CLAIM_AFTER, MAX_ATTEMPTS,
    )


async def claim_next() -> dict | None:
    """Atomically claim one queued job. Returns the row dict or None if queue empty.
    SKIP LOCKED means two workers never claim the same job. Stale 'running'
    jobs are reclaimed first (see _reclaim_stale)."""
    async with (await pool()).acquire() as con:
        await _reclaim_stale(con)
        row = await con.fetchrow(
            """
            update jobs set status = 'running', attempts = attempts + 1, claimed_at = now(), updated_at = now()
            where id = (
                select id from jobs where status = 'queued'
                order by created_at
                for update skip locked
                limit 1
            )
            returning *
            """
        )
        return dict(row) if row else None


async def mark_done(job_id: UUID) -> None:
    await _set_status(job_id, "done")


async def mark_error(job_id: UUID, error: str) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            "update jobs set status = 'error', last_error = $2, updated_at = now() where id = $1",
            job_id, error,
        )


async def _set_status(job_id: UUID, status: str) -> None:
    async with (await pool()).acquire() as con:
        await con.execute(
            "update jobs set status = $2, updated_at = now() where id = $1", job_id, status
        )


def _json(d: dict) -> str:
    import json
    return json.dumps(d)
