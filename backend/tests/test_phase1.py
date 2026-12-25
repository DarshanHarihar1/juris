"""Phase 2 normalization tests (design/phase-2-normalization.md).

Covers in-process lang detect, one-LLM extract/decompose, one- vs multi-sub-claim,
and empty/noisy inputs. Model-dependent tests skip without NIM_API_KEY.
"""
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from conftest import needs_db, needs_mesh

pytestmark = pytest.mark.asyncio


# --- API contract (no NIM / DB needed) ------------------------------------------
async def test_api_contract():
    from app.main import VerifyBody, media, verify

    with pytest.raises(HTTPException) as e:
        await verify(VerifyBody(type="audio", content="x"))
    assert e.value.status_code == 501

    with pytest.raises(ValidationError):
        VerifyBody(type="text")

    with pytest.raises(ValidationError):
        VerifyBody(type="video", content="x")

    with pytest.raises(HTTPException) as e:
        await media()
    assert e.value.status_code == 501

    with pytest.raises(ValidationError):
        VerifyBody(type="text", content="x" * 50_001)


@needs_db
async def test_verify_persists_lang_hint():
    from app import db
    from app.main import VerifyBody, verify

    resp = await verify(VerifyBody(type="text", content="Test claim.", lang_hint="hi-IN"))
    con = await (await db.pool()).acquire()
    try:
        row = await con.fetchrow(
            "select s.detected_lang from submissions s join jobs j on j.submission_id = s.id where j.id = $1::uuid",
            resp["job_id"],
        )
    finally:
        await (await db.pool()).release(con)
    assert row["detected_lang"] == "hi-IN"


async def test_malformed_job_id_returns_404_not_500():
    from app.main import job_events, job_stream

    with pytest.raises(HTTPException) as e:
        await job_events("not-a-uuid")
    assert e.value.status_code == 404

    with pytest.raises(HTTPException) as e:
        await job_stream("not-a-uuid", request=None)
    assert e.value.status_code == 404


def _fake_stream_db(monkeypatch, job_statuses, event_rows=()):
    """Stub db.pool for job_stream: job_statuses is a list of statuses returned
    by successive job lookups (None = no such job; last value repeats)."""
    from app import main

    statuses = list(job_statuses)

    class _Con:
        async def fetch(self, query, job_id, last_id):
            return [r for r in event_rows if r["id"] > last_id]

        async def fetchrow(self, query, job_id):
            status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
            if status is None:
                return None
            return {"status": status, "last_error": "boom"}

    class _Acquire:
        async def __aenter__(self):
            return _Con()

        async def __aexit__(self, *a):
            return False

    class _Pool:
        def acquire(self):
            return _Acquire()

    async def fake_pool():
        return _Pool()

    monkeypatch.setattr(main.db, "pool", fake_pool)


class _FakeRequest:
    headers = {}

    async def is_disconnected(self):
        return False


async def test_job_stream_unknown_job_returns_404(monkeypatch):
    import uuid

    from app.main import job_stream

    _fake_stream_db(monkeypatch, [None])
    with pytest.raises(HTTPException) as e:
        await job_stream(str(uuid.uuid4()), request=_FakeRequest())
    assert e.value.status_code == 404


async def test_job_stream_error_job_closes_with_error_event(monkeypatch):
    import asyncio
    import json
    import uuid

    from app.main import job_stream

    rows = [{"id": 1, "event": "stage", "data": '{"stage": "INTAKE"}',
             "created_at": "2026-12-25 00:00:00"}]
    # Already errored, and separately: errors while the stream is open.
    for statuses in (["error"], ["running", "error"]):
        _fake_stream_db(monkeypatch, statuses, rows)
        resp = await job_stream(str(uuid.uuid4()), request=_FakeRequest())

        async def collect():
            return [chunk async for chunk in resp.body_iterator]

        chunks = await asyncio.wait_for(collect(), timeout=3)
        payloads = [json.loads(c.split("data: ", 1)[1]) for c in chunks]
        assert [p["event"] for p in payloads] == ["stage", "error"]
        assert payloads[-1]["data"]["error"]


# --- S0 intake -----------------------------------------------------------------
async def test_s0_url_strips_html(monkeypatch):
    from app.pipeline import s0_intake

    html_doc = ("<html><head><style>.x{color:red}</style></head><body>"
                "<script>var y=1;</script><h1>NASA confirms water on Mars</h1>"
                "<p>Reported&nbsp;today.</p></body></html>")

    class _Resp:
        headers = {"content-type": "text/html; charset=utf-8"}
        encoding = "utf-8"
        def raise_for_status(self): pass
        async def aiter_bytes(self):
            yield html_doc.encode("utf-8")

    class _StreamCtx:
        async def __aenter__(self): return _Resp()
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, method, url, **k): return _StreamCtx()

    monkeypatch.setattr(s0_intake.httpx, "AsyncClient", _Client)
    out = await s0_intake.intake("url", None, "https://example.com/mars")
    assert "NASA confirms water on Mars" in out
    assert "var y" not in out and "color:red" not in out
    assert "&nbsp;" not in out


async def test_s0_url_rejects_non_html_content_type(monkeypatch):
    from app.pipeline import s0_intake

    class _Resp:
        headers = {"content-type": "video/mp4"}
        encoding = "utf-8"
        def raise_for_status(self): pass
        async def aiter_bytes(self):
            assert False, "body must not be read when content-type is rejected"
            yield b""  # pragma: no cover

    class _StreamCtx:
        async def __aenter__(self): return _Resp()
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, method, url, **k): return _StreamCtx()

    monkeypatch.setattr(s0_intake.httpx, "AsyncClient", _Client)
    out = await s0_intake.intake("url", None, "https://example.com/huge.mp4")
    assert out == ""


async def test_s0_url_caps_fetch_at_max_bytes(monkeypatch):
    from app.pipeline import s0_intake

    chunk = b"a" * 50_000
    n_chunks = 20  # 1,000,000 bytes total, well over _MAX_FETCH_BYTES (300,000)
    read_count = {"n": 0}

    class _Resp:
        headers = {"content-type": "text/html"}
        encoding = "utf-8"
        def raise_for_status(self): pass
        async def aiter_bytes(self):
            for _ in range(n_chunks):
                read_count["n"] += 1
                yield chunk

    class _StreamCtx:
        async def __aenter__(self): return _Resp()
        async def __aexit__(self, *a): return False

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, method, url, **k): return _StreamCtx()

    monkeypatch.setattr(s0_intake.httpx, "AsyncClient", _Client)
    out = await s0_intake.intake("url", None, "https://example.com/huge.html")
    assert read_count["n"] < n_chunks  # stopped early, didn't drain the whole stream
    assert len(out) <= s0_intake._MAX_CHARS


async def test_s0_image_ocr(monkeypatch):
    from app.pipeline import s0_intake

    async def _fake_chat(model, messages):
        assert messages[0]["content"][1]["image_url"]["url"].startswith("data:image/")
        return type("M", (), {"content": "Lemon water cures cancer"})()

    monkeypatch.setattr(s0_intake.mesh, "chat", _fake_chat)
    out = await s0_intake.intake("image", None, "data:image/png;base64,AAAA")
    assert out == "Lemon water cures cancer"
    assert await s0_intake.intake("image", None, "not-an-image") == ""


async def test_s0_image_ocr_twilio_media(monkeypatch):
    from app.pipeline import s0_intake

    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACtest")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")

    class _Resp:
        content = b"\xff\xd8\xff"
        headers = {"content-type": "image/jpeg"}

        def raise_for_status(self):
            return None

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, auth=None):
            assert "api.twilio.com" in url
            assert auth == ("ACtest", "tok")
            return _Resp()

    seen = {}

    async def _fake_chat(model, messages):
        seen["url"] = messages[0]["content"][1]["image_url"]["url"]
        return type("M", (), {"content": "COCKROACH JANTA PARTY followers"})()

    monkeypatch.setattr(s0_intake.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(s0_intake.mesh, "chat", _fake_chat)
    twilio_url = "https://api.twilio.com/2010-04-01/Accounts/AC/Messages/MM/Media/ME"
    out = await s0_intake.intake("image", None, twilio_url)
    assert out == "COCKROACH JANTA PARTY followers"
    assert seen["url"].startswith("data:image/jpeg;base64,")


# --- language detect (no LLM) --------------------------------------------------
def test_detect_language_no_mesh():
    from app.pipeline import s1_normalize

    assert s1_normalize.detect_language("DKS is the CM of Karnataka.") == "en"
    assert s1_normalize.detect_language("hello", hint="hi-Latn") == "hi"
    assert s1_normalize.detect_language("") == "en"


def test_detect_language_ocr_caps_misdetects():
    from app.pipeline import s1_normalize

    ocr = (
        "COCKROACH Janta PARTY INSTAGRAM FOLLOWERS FOLLOWER DISTRIBUTION BY COUNTRY "
        "Pakistan 49% USA 14% Bangladesh 14% India 9% UK 3% Australia 3% Saudi Arabia 2%"
    )
    clean = (
        "Cockroach Janta Party Instagram followers distribution by country: "
        "Pakistan 49%, USA 14%, Bangladesh 14%, India 9%, UK 3%, Australia 3%, Saudi Arabia 2%."
    )
    assert s1_normalize.detect_language(ocr) == "id"
    assert s1_normalize.detect_language(clean) == "en"


async def test_normalize_language_from_sub_claims_not_raw_ocr(monkeypatch):
    from app.models import ExtractOutput
    from app.pipeline import s1_normalize

    ocr = (
        "COCKROACH Janta PARTY INSTAGRAM FOLLOWERS FOLLOWER DISTRIBUTION BY COUNTRY "
        "Pakistan 49% USA 14% Bangladesh 14% India 9% UK 3% Australia 3% Saudi Arabia 2%"
    )
    cleaned = (
        "Cockroach Janta Party Instagram followers distribution by country: "
        "Pakistan 49%, USA 14%, Bangladesh 14%, India 9%, UK 3%, Australia 3%, Saudi Arabia 2%."
    )

    async def fake_call(*a, **k):
        return type("Resp", (), {"parsed": ExtractOutput(sub_claims=[cleaned])})()

    monkeypatch.setattr(s1_normalize.mesh, "call", fake_call)
    out = await s1_normalize.normalize(ocr)
    assert out.language == "en"
    assert out.sub_claims == [cleaned]


async def test_normalize_one_llm_call_and_schema(monkeypatch):
    from app.models import ExtractOutput, NormalizerOutput
    from app.pipeline import s1_normalize

    calls = []

    async def fake_call(role_name, messages, response_schema=None, **k):
        calls.append({"role": role_name, "schema": response_schema, "system": messages[0]["content"]})
        return type("Resp", (), {
            "parsed": ExtractOutput(sub_claims=["D.K. Shivakumar is the Chief Minister of Karnataka."])
        })()

    monkeypatch.setattr(s1_normalize.mesh, "call", fake_call)
    out = await s1_normalize.normalize("DKS is the CM of Karnataka.")

    assert len(calls) == 1
    assert calls[0]["schema"] is ExtractOutput
    assert isinstance(out, NormalizerOutput)
    assert out.language == "en"
    assert out.sub_claims == ["D.K. Shivakumar is the Chief Minister of Karnataka."]
    assert "sub_claims" in calls[0]["system"] or "atomic" in calls[0]["system"].lower()


async def test_normalize_one_sub_claim(monkeypatch):
    from app.models import ExtractOutput
    from app.pipeline import s1_normalize

    async def fake_call(*a, **k):
        return type("Resp", (), {
            "parsed": ExtractOutput(sub_claims=["DKS is the CM of Karnataka."])
        })()

    monkeypatch.setattr(s1_normalize.mesh, "call", fake_call)
    out = await s1_normalize.normalize("DKS is the CM of Karnataka.")
    assert len(out.sub_claims) == 1
    assert "DKS" in out.sub_claims[0] or "Karnataka" in out.sub_claims[0]


async def test_normalize_multi_sub_claims(monkeypatch):
    from app.models import ExtractOutput
    from app.pipeline import s1_normalize

    async def fake_call(*a, **k):
        return type("Resp", (), {
            "parsed": ExtractOutput(sub_claims=[
                "The Earth is flat.",
                "Vaccines cause autism.",
            ])
        })()

    monkeypatch.setattr(s1_normalize.mesh, "call", fake_call)
    out = await s1_normalize.normalize("The Earth is flat and vaccines cause autism.")
    assert len(out.sub_claims) == 2
    assert all(isinstance(c, str) and c.strip() for c in out.sub_claims)


async def test_normalize_empty_and_cap(monkeypatch):
    from app.models import ExtractOutput
    from app.pipeline import s1_normalize

    async def empty(*a, **k):
        return type("Resp", (), {"parsed": ExtractOutput(sub_claims=[])})()

    monkeypatch.setattr(s1_normalize.mesh, "call", empty)
    assert (await s1_normalize.normalize("forward to 10 people!!")).sub_claims == []

    async def many(*a, **k):
        return type("Resp", (), {
            "parsed": ExtractOutput(sub_claims=[f"Claim {i}." for i in range(10)])
        })()

    monkeypatch.setattr(s1_normalize.mesh, "call", many)
    out = await s1_normalize.normalize("many facts")
    assert len(out.sub_claims) == s1_normalize.MAX_SUB_CLAIMS


async def test_normalize_strips_blank_entries(monkeypatch):
    from app.models import ExtractOutput
    from app.pipeline import s1_normalize

    async def fake_call(*a, **k):
        return type("Resp", (), {
            "parsed": ExtractOutput(sub_claims=["  Real claim.  ", "", "  "])
        })()

    monkeypatch.setattr(s1_normalize.mesh, "call", fake_call)
    out = await s1_normalize.normalize("noise")
    assert out.sub_claims == ["Real claim."]


# --- golden mini-set (live NIM) ------------------------------------------------
@needs_mesh
async def test_normalize_noisy_single_claim():
    from app.pipeline import s1_normalize

    out = await s1_normalize.normalize(
        "😱 BREAKING doctors say lemon water at 4am cures cancer forward to 10!!"
    )
    assert out.language.startswith("en")
    assert 1 <= len(out.sub_claims) <= 3
    joined = " ".join(c.lower() for c in out.sub_claims)
    assert "lemon" in joined and "cancer" in joined
    assert "forward" not in joined and "😱" not in joined


@needs_mesh
async def test_compound_split():
    from app.pipeline import s1_normalize

    out = await s1_normalize.normalize("The Earth is flat and vaccines cause autism.")
    assert len(out.sub_claims) >= 2


@needs_mesh
async def test_opinion_filter():
    from app.pipeline import s1_normalize

    out = await s1_normalize.normalize("Modi is the best PM ever, don't you think?")
    assert out.sub_claims == []


@needs_mesh
async def test_normalize_canonical_one_claim():
    from app.pipeline import s1_normalize

    out = await s1_normalize.normalize("DKS is the CM of Karnataka.")
    assert out.language.startswith("en")
    assert len(out.sub_claims) == 1


# --- end-to-end through the worker ----------------------------------------------
@needs_db
@needs_mesh
async def test_verify_to_claims_e2e():
    from app import db, worker
    from app.services import jobs

    con = await (await db.pool()).acquire()
    try:
        submission_id = await con.fetchval(
            """insert into submissions (channel, user_hash, media_type, raw_text)
               values ('web', 'test', 'text', $1) returning id""",
            "The Great Wall of China is visible from space with the naked eye.",
        )
    finally:
        await (await db.pool()).release(con)

    job_id = await jobs.enqueue(submission_id=submission_id)
    job = await jobs.claim_next()
    while job and job["id"] != job_id:
        job = await jobs.claim_next()
    assert job is not None
    await worker.process(job)

    con = await (await db.pool()).acquire()
    try:
        claims = await con.fetch("select text_norm from claims where submission_id = $1", submission_id)
        events = await con.fetch("select event from events_log where job_id = $1 order by id", job_id)
        status = await con.fetchval("select status from jobs where id = $1", job_id)
        assert len(claims) >= 1
        evset = {e["event"] for e in events}
        assert "stage" in evset and "claim" in evset
        assert status == "done"
        await con.execute("delete from claims where submission_id = $1", submission_id)
        await con.execute("delete from events_log where job_id = $1", job_id)
        await con.execute("delete from jobs where id = $1", job_id)
        await con.execute("delete from submissions where id = $1", submission_id)
    finally:
        await (await db.pool()).release(con)
