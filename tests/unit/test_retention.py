"""Stage 9 retention (Checkpoint 9): expired data is removed, everything else stays."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from hr_assistant.auth.rbac import UserProfile
from hr_assistant.hitl.documents import document_subject
from hr_assistant.hitl.repository import iso, utc_now
from hr_assistant.hitl.service import ReviewRequest
from hr_assistant.ingestion.service import IngestionService
from tests.conftest import VALID_RUNTIME, FakeContainer
from tests.unit.retrieval_fakes import DIM, FakeDense, FakeSparse, memory_repository

USER = UserProfile(user_id="emp-1", role="employee")


class _Documents:
    def __init__(self, rows=(), error: Exception | None = None) -> None:
        self.rows, self.error, self.purged = list(rows), error, []
        self.stamped: list[tuple[str, str]] = []

    async def inventory(self):
        if self.error:
            raise self.error
        return self.rows

    async def purge_version(self, doc_id, version):
        self.purged.append((doc_id, version))

    async def stamp_version(self, doc_id, version, field, when):
        self.stamped.append((doc_id, field))
        for row in self.rows:
            if row["doc_id"] == doc_id:
                row[field] = when.isoformat()


@pytest.fixture
async def app(make_settings, fake_graph):
    container = FakeContainer(make_settings(**VALID_RUNTIME, assistant_warmup=False))
    await container.chat_service()
    yield container
    await container.shutdown()


async def _ask(container, question: str, *, sensitive: bool = False):
    service = await container.chat_service()
    container.fake_adapters.route_result = "sensitive" if sensitive else "kb"
    try:
        return await service.chat(question, user=USER, request_id="r-1")
    finally:
        container.fake_adapters.route_result = "kb"


async def _later(container, days: int, **options):
    retention = await container.retention_service()
    moment = utc_now() + timedelta(days=days)
    retention._clock = lambda: moment
    options.setdefault("include_documents", False)
    return await retention.run(**options)


async def _count(container, table: str) -> int:
    row = await container._memory.database.fetchone(f"SELECT count(*) AS n FROM {table}")  # noqa: S608
    return int(row["n"])


async def _has_thread(container, thread_id: str) -> bool:
    config = {"configurable": {"thread_id": thread_id}}
    return any([True async for _ in container._memory.checkpointer.alist(config)])


async def test_a_dry_run_counts_and_deletes_nothing(app):
    result = await _ask(app, "How much annual leave do I get?")
    report = await _later(app, 91)
    assert report.dry_run and report.threads == 1 and not report.errors
    assert await _has_thread(app, result.thread_id)
    assert await _count(app, "conversation_threads") == 1


async def test_idle_conversations_and_their_feedback_are_deleted(app):
    old = await _ask(app, "How much annual leave do I get?")
    recent = await _ask(app, "How many sick days are there?")
    feedback = await app.feedback_service()
    await feedback.submit(
        user=USER,
        thread_id=old.thread_id,
        message_id=old.message_id,
        rating=1,
        reported=False,
        comment="",
        request_id="r-2",
    )
    await app._memory.database.execute(
        "UPDATE conversation_threads SET updated_at = ? WHERE thread_id = ?",
        (iso(utc_now() + timedelta(days=60)), recent.thread_id),
    )
    report = await _later(app, 91, dry_run=False)
    assert report.threads == 1
    assert not await _has_thread(app, old.thread_id) and await _has_thread(app, recent.thread_id)
    assert await _count(app, "feedback") == 0 and await _count(app, "conversation_threads") == 1


async def test_a_conversation_waiting_for_hr_is_never_expired(app):
    held = await _ask(app, "I want to report harassment.", sensitive=True)
    report = await _later(app, 4000, dry_run=False)
    assert report.threads == 0 and report.threads_waiting_for_review == 1
    assert await _has_thread(app, held.thread_id)
    assert await _count(app, "hitl_reviews") == 1  # an open review never expires


async def test_a_conversation_used_since_the_list_was_read_is_kept(app):
    result = await _ask(app, "How much annual leave do I get?")
    service = await app.chat_service()
    assert await service.purge_thread(result.thread_id, idle_before=utc_now() - timedelta(days=1)) is False
    assert await _has_thread(app, result.thread_id)


async def test_conversations_saved_before_the_index_expire_too(app):
    result = await _ask(app, "How much annual leave do I get?")
    await app._memory.database.execute("DELETE FROM conversation_threads")
    report = await _later(app, 91, dry_run=False)
    assert report.threads == 1 and not await _has_thread(app, result.thread_id)


@pytest.mark.parametrize(
    ("days", "feedback", "reviews", "audit"),
    [(100, 1, 1, False), (181, 0, 1, False), (366, 0, 0, False), (731, 0, 0, True)],
)
async def test_each_record_expires_after_its_own_period(app, days, feedback, reviews, audit):
    answered = await _ask(app, "How much annual leave do I get?")
    service = await app.feedback_service()
    await service.submit(
        user=USER,
        thread_id=answered.thread_id,
        message_id=answered.message_id,
        rating=1,
        reported=False,
        comment="",
        request_id="r-2",
    )
    # Keep the conversation, so only the records' own periods apply.
    await app._memory.database.execute(
        "UPDATE conversation_threads SET updated_at = ?", (iso(utc_now() + timedelta(days=days)),)
    )
    held = await _ask(app, "I want to report harassment.", sensitive=True)
    await (await app.review_service()).decide(held.review_id, action="reject", actor="hr-1")
    audit_rows = await _count(app, "audit_log")

    await _later(app, days, dry_run=False)
    assert await _count(app, "feedback") == feedback
    assert await _count(app, "hitl_reviews") == reviews
    if audit:
        # Only the row recording this retention run is left.
        assert await _count(app, "audit_log") == 1 and await _count(app, "hitl_audit") == 0
    else:
        assert await _count(app, "audit_log") == audit_rows + 1 and await _count(app, "hitl_audit") > 0


async def test_a_retention_run_is_audited(app):
    await _ask(app, "How much annual leave do I get?")
    await _later(app, 91, dry_run=False)
    row = await app._memory.database.fetchone("SELECT * FROM audit_log WHERE actor = 'system'")
    assert (row["event"], row["subject"], row["outcome"]) == ("delete", "retention", "completed")
    assert "threads=1" in row["detail"]


async def test_only_old_dated_log_folders_are_removed(app):
    logs = app.settings.logs_dir
    today = utc_now().date()
    old = (today - timedelta(days=31)).isoformat()
    fresh = (today - timedelta(days=29)).isoformat()
    for name in (old, fresh, "keep-me", "2020-13-99", "2020-01-01-backup"):
        (logs / name / "app").mkdir(parents=True)
    (logs / "2020-01-01").write_text("a file, not a folder", encoding="utf-8")

    assert (await _later(app, 0)).log_days == 1 and (logs / old).exists()
    report = await _later(app, 0, dry_run=False)
    assert report.log_days == 1 and not (logs / old).exists()
    for name in (fresh, "keep-me", "2020-13-99", "2020-01-01-backup", "2020-01-01"):
        assert (logs / name).exists(), name


async def test_only_expired_document_versions_are_removed(app):
    today = utc_now().date()

    def day(days_ago: int) -> str:
        return (today - timedelta(days=days_ago)).isoformat()

    def row(doc_id, status, **dates):
        return {"doc_id": doc_id, "version": 1, "status": status, **dates}

    documents = _Documents(
        [
            row("in-force", "published", effective_from=day(2000)),
            row("replaced-long-ago", "published", effective_from=day(900), effective_to=day(400)),
            row("replaced-recently", "published", effective_to=day(10)),
            row("withdrawn-long-ago", "archived", status_changed_at=day(400) + "T00:00:00+00:00"),
            row("withdrawn-recently", "archived", status_changed_at=day(5), effective_from=day(900)),
            row("never-approved", "pending", stored_at=day(31)),
            row("just-uploaded", "pending", stored_at=day(2), effective_from=day(500)),
            row("awaiting-hr", "pending", stored_at=day(200)),
            row("no-dates", "archived"),
            # Stored before Stage 9: an old effective date says nothing about when they left.
            row("old-archive", "archived", effective_from=day(900), stored_at=day(900)),
            row("old-upload", "pending", effective_from=day(900)),
        ]
    )
    reviews = await app.review_service()
    await reviews.open(
        ReviewRequest(
            kind="document",
            reason="new_document",
            thread_id="doc-thread",
            subject=document_subject("awaiting-hr", 1),
            owner_id="hr-1",
            interrupt_id="interrupt-1",
            question="Title",
            draft="",
            request_id="r-3",
        )
    )
    (await app.retention_service())._documents = documents

    dry = await _later(app, 0, include_documents=True)
    assert dry.document_versions == 3 and documents.purged == []
    assert dry.undated_document_versions == 3 and documents.stamped == []
    report = await _later(app, 0, include_documents=True, dry_run=False)
    assert report.document_versions == 3
    assert sorted(doc for doc, _ in documents.purged) == [
        "never-approved",
        "replaced-long-ago",
        "withdrawn-long-ago",
    ]
    # The undated ones are dated now and kept; their period starts today.
    assert sorted(documents.stamped) == [
        ("no-dates", "status_changed_at"),
        ("old-archive", "status_changed_at"),
        ("old-upload", "stored_at"),
    ]
    documents.purged.clear()
    documents.rows = [r for r in documents.rows if r["doc_id"].startswith(("no-", "old-"))]
    assert (await _later(app, 20, include_documents=True, dry_run=False)).document_versions == 0
    await _later(app, 366, include_documents=True, dry_run=False)
    assert sorted(doc for doc, _ in documents.purged) == ["no-dates", "old-archive", "old-upload"]


async def test_one_failing_category_is_reported_and_the_others_still_run(app):
    await _ask(app, "How much annual leave do I get?")
    (await app.retention_service())._documents = _Documents(error=ConnectionError("qdrant down"))
    report = await _later(app, 91, include_documents=True, dry_run=False)
    assert report.errors == ["documents: ConnectionError"] and report.threads == 1
    row = await app._memory.database.fetchone("SELECT * FROM audit_log WHERE actor = 'system'")
    assert row["outcome"] == "failed"


async def test_the_job_runs_the_service_and_closes_the_app(make_settings, fake_graph):
    from hr_assistant.scripts import retention_job

    settings = make_settings(**VALID_RUNTIME, assistant_warmup=False)
    container = FakeContainer(settings)
    report = await retention_job.run(settings, apply=False, documents=False, container=container)
    assert report.dry_run and not report.errors and container.shutdown_called


def test_the_job_does_not_act_as_the_app(make_settings):
    from hr_assistant.scripts.retention_job import job_settings

    settings = job_settings(make_settings(online_eval_sample_rate=0.5, hitl_enabled=True))
    assert settings.online_eval_sample_rate == 0 and settings.hitl_enabled is False


async def test_the_job_starts_no_overdue_review_loop_and_still_keeps_waiting_threads(
    make_settings, fake_graph
):
    from hr_assistant.scripts.retention_job import job_settings

    container = FakeContainer(job_settings(make_settings(**VALID_RUNTIME, assistant_warmup=False)))
    try:
        await container.chat_service()
        assert container._sla_task is None
        await (await container.review_service()).open(
            ReviewRequest(
                kind="chat",
                reason="sensitive",
                thread_id="waiting-thread",
                subject="thread:waiting-thread",
                owner_id=USER.user_id,
                interrupt_id="interrupt-9",
                question="q",
                draft="",
                request_id="r-9",
            )
        )
        await container._memory.database.execute(
            "INSERT INTO conversation_threads VALUES ('waiting-thread', ?, ?, ?)",
            (USER.user_id, iso(utc_now()), iso(utc_now())),
        )
        report = await _later(container, 400, dry_run=False)
        assert (report.threads, report.threads_waiting_for_review) == (0, 1)
    finally:
        await container.shutdown()


async def test_reindex_records_what_it_publishes(make_settings, monkeypatch):
    from hr_assistant.observability.audit import AuditService
    from hr_assistant.retrieval.vector_store import QdrantRepository
    from hr_assistant.scripts import reindex as script
    from tests.graph_fakes import FakeIngestion

    ingestion = FakeIngestion()
    ingestion.status = "published"
    recorded: list[tuple[str, str, str]] = []

    class _Container:
        settings = make_settings()
        qdrant = None

        def __init__(self) -> None:
            self.ingestion = ingestion

        async def shutdown(self) -> None:
            return None

    async def nothing(self) -> None:
        return None

    async def record(self, event, **fields):
        recorded.append((event, fields["actor"], fields["outcome"]))

    monkeypatch.setattr(script, "AppContainer", _Container)
    monkeypatch.setattr(QdrantRepository, "ensure_collection", nothing)
    monkeypatch.setattr(AuditService, "record_safely", record)
    await script.reindex()
    assert ingestion.ingested and recorded == [("publish", "system", "published")] * len(ingestion.ingested)


# ---- the knowledge base records what retention needs -------------------------------------------
async def test_stored_versions_carry_their_dates_and_can_be_purged(tmp_path, make_settings):
    settings = make_settings(jina_embedding_dimensions=DIM)
    client, repository = await memory_repository(settings)
    changes: list[int] = []

    async def changed():
        changes.append(1)

    ingestion = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse(), on_change=changed
    )
    path = tmp_path / "leave.md"
    path.write_text("# Leave\nAnnual leave is 20 days.", encoding="utf-8")
    try:
        result = await ingestion.ingest(path)
        meta = result.metadata
        [row] = await repository.inventory()
        assert row["status"] == "pending" and row["stored_at"] and row["status_changed_at"] is None
        await ingestion.archive(meta.doc_id, meta.version)
        [row] = await repository.inventory()
        assert row["status"] == "archived" and row["status_changed_at"][:4] >= str(date.today().year)
        moment = utc_now() - timedelta(days=3)
        await repository.stamp(meta.doc_id, meta.version, "stored_at", moment)
        [row] = await repository.inventory()
        assert row["stored_at"] == moment.isoformat()
        with pytest.raises(ValueError):
            await repository.stamp(meta.doc_id, meta.version, "status", moment)
        before = len(changes)
        await ingestion.purge_version(meta.doc_id, meta.version)
        assert await repository.inventory() == [] and len(changes) == before + 1
    finally:
        await client.close()


async def test_document_catalogue_lists_each_version_once_with_its_title(tmp_path, make_settings):
    settings = make_settings(jina_embedding_dimensions=DIM)
    client, repository = await memory_repository(settings)
    ingestion = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse()
    )
    path = tmp_path / "leave.md"
    path.write_text("# Leave\nAnnual leave is 20 days.\n\n# Sick leave\nTen days.", encoding="utf-8")
    try:
        meta = (await ingestion.ingest(path, title="Leave Policy", language="ms")).metadata
        [row] = await repository.catalogue()
        assert row["doc_id"] == meta.doc_id and row["version"] == 1
        assert row["title"] == "Leave Policy" and row["language"] == "ms"
        assert row["status"] == "pending" and row["effective_from"] and row["held_reason"] is None
    finally:
        await client.close()


async def test_reindex_finds_conversations_written_after_the_first_run(app):
    await _later(app, 0)  # the first run builds the index once
    result = await _ask(app, "How much annual leave do I get?")
    await app._memory.database.execute("DELETE FROM conversation_threads")  # as an older version would
    assert (await _later(app, 91)).threads == 0
    assert (await _later(app, 91, reindex=True)).threads == 1
    assert await _has_thread(app, result.thread_id)  # still a dry run


async def test_a_conversation_hr_answered_late_is_kept_for_its_full_period(app):
    held = await _ask(app, "I want to report harassment.", sensitive=True)
    await _later(app, 0)  # the thread index is already built, as on a running system
    await app._memory.database.execute(
        "UPDATE conversation_threads SET updated_at = ?", (iso(utc_now() - timedelta(days=95)),)
    )
    await (await app.review_service()).decide(held.review_id, action="approve", actor="hr-1")
    report = await _later(app, 0, dry_run=False)
    assert report.threads == 0 and await _has_thread(app, held.thread_id)
    assert (await _later(app, 91, dry_run=False)).threads == 1


async def test_one_conversation_that_cannot_be_deleted_does_not_block_the_others(app, monkeypatch):
    first = await _ask(app, "How much annual leave do I get?")
    second = await _ask(app, "How many sick days are there?")
    checkpointer = app._memory.checkpointer
    real = checkpointer.adelete_thread

    async def flaky(thread_id):
        if thread_id == first.thread_id:
            raise ConnectionError("broken thread")
        await real(thread_id)

    monkeypatch.setattr(checkpointer, "adelete_thread", flaky)
    report = await _later(app, 91, dry_run=False)
    assert report.threads == 1 and report.errors == ["threads: 1 failed (ConnectionError)"]
    assert await _has_thread(app, first.thread_id) and not await _has_thread(app, second.thread_id)


async def test_one_document_that_cannot_be_purged_does_not_block_the_others(app):
    class _Flaky(_Documents):
        async def purge_version(self, doc_id, version):
            if doc_id == "broken":
                raise ConnectionError("qdrant")
            await super().purge_version(doc_id, version)

    old = (utc_now() - timedelta(days=400)).isoformat()
    rows = [
        {"doc_id": doc_id, "version": 1, "status": "archived", "status_changed_at": old}
        for doc_id in ("broken", "fine")
    ]
    (await app.retention_service())._documents = documents = _Flaky(rows)
    report = await _later(app, 0, include_documents=True, dry_run=False)
    assert documents.purged == [("fine", 1)] and report.document_versions == 1
    assert report.errors == ["documents: 1 failed (ConnectionError)"]


@pytest.mark.parametrize("days", [91, 181])
async def test_a_dry_run_and_the_real_run_report_the_same_counts(app, days):
    answered = await _ask(app, "How much annual leave do I get?")
    await (await app.feedback_service()).submit(
        user=USER,
        thread_id=answered.thread_id,
        message_id=answered.message_id,
        rating=1,
        reported=False,
        comment="",
        request_id="r-2",
    )
    dry = await _later(app, days)
    real = await _later(app, days, dry_run=False)
    assert (dry.threads, dry.feedback) == (real.threads, real.feedback) == (1, 1)


async def test_rebuilding_the_index_notices_later_activity(app):
    """A conversation continued by an older app version must not expire by its stale date."""
    result = await _ask(app, "How much annual leave do I get?")
    await app._memory.database.execute(
        "UPDATE conversation_threads SET updated_at = ?", (iso(utc_now() - timedelta(days=200)),)
    )
    report = await _later(app, 0, reindex=True, dry_run=False)
    assert report.threads == 0 and await _has_thread(app, result.thread_id)
