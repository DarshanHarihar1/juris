"""Stale 'running' jobs (worker died mid-job) must be reclaimed, not stuck forever."""
from datetime import timedelta

import pytest

from conftest import needs_db

pytestmark = pytest.mark.asyncio


class _FakeCon:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append(("execute", sql, args))
        return "UPDATE 1"

    async def fetchrow(self, sql, *args):
        self.calls.append(("fetchrow", sql, args))
        return {"id": "job-1", "status": "running"}


class _FakeAcquire:
    def __init__(self, con):
        self.con = con

    async def __aenter__(self):
        return self.con

    async def __aexit__(self, *exc):
        return False


class _FakePool:
    def __init__(self, con):
        self.con = con

    def acquire(self):
        return _FakeAcquire(self.con)


async def test_claim_next_reclaims_stale_running_first(monkeypatch):
    from app.services import jobs

    con = _FakeCon()

    async def fake_pool():
        return _FakePool(con)

    monkeypatch.setattr(jobs, "pool", fake_pool)

    row = await jobs.claim_next()
    assert row == {"id": "job-1", "status": "running"}

    # First statement reclaims stale running jobs before claiming a queued one.
    kind, sql, args = con.calls[0]
    assert kind == "execute"
    assert "status = 'running'" in sql
    assert "claimed_at" in sql
    assert "'queued'" in sql   # under the attempts cap -> requeued
    assert "'error'" in sql    # at the attempts cap -> terminal error
    assert jobs.STALE_CLAIM_AFTER in args
    assert isinstance(jobs.STALE_CLAIM_AFTER, timedelta)
    assert jobs.MAX_ATTEMPTS in args

    assert con.calls[1][0] == "fetchrow"
    assert "status = 'queued'" in con.calls[1][1]


@needs_db
async def test_stale_running_requeued_and_capped_job_errored():
    from app import db
    from app.services import jobs

    stale = timedelta(hours=1)
    con = await (await db.pool()).acquire()
    try:
        # created_at far in the past so the requeued job is claimed first.
        retry_id = await con.fetchval(
            """insert into jobs (status, attempts, claimed_at, created_at)
               values ('running', 1, now() - $1::interval, now() - interval '1 day')
               returning id""",
            stale,
        )
        capped_id = await con.fetchval(
            """insert into jobs (status, attempts, claimed_at)
               values ('running', $2, now() - $1::interval) returning id""",
            stale, jobs.MAX_ATTEMPTS,
        )
        fresh_id = await con.fetchval(
            """insert into jobs (status, attempts, claimed_at)
               values ('running', 1, now()) returning id"""
        )
    finally:
        await (await db.pool()).release(con)

    try:
        claimed = await jobs.claim_next()
        assert claimed is not None and claimed["id"] == retry_id
        assert claimed["attempts"] == 2

        con = await (await db.pool()).acquire()
        try:
            capped = await con.fetchrow(
                "select status, last_error from jobs where id = $1", capped_id)
            fresh = await con.fetchrow(
                "select status, attempts from jobs where id = $1", fresh_id)
        finally:
            await (await db.pool()).release(con)
        assert capped["status"] == "error" and capped["last_error"]
        assert fresh["status"] == "running" and fresh["attempts"] == 1
    finally:
        con = await (await db.pool()).acquire()
        try:
            await con.execute(
                "delete from jobs where id = any($1::uuid[])",
                [retry_id, capped_id, fresh_id],
            )
        finally:
            await (await db.pool()).release(con)
