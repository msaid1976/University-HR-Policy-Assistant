"""Review queue, deadline escalation, notifiers, ticketing and document approvals (no network)."""

from __future__ import annotations

from datetime import timedelta
from email.message import EmailMessage

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from hr_assistant.core.exceptions import (
    ConflictError,
    DependencyUnavailableError,
    InvalidRequestError,
)
from hr_assistant.hitl import notifier as notifier_module
from hr_assistant.hitl.documents import DocumentApprovals, build_document_graph
from hr_assistant.hitl.notifier import (
    CompositeNotifier,
    EmailNotifier,
    MemoryNotifier,
    Notification,
    WebhookNotifier,
    build_notifier,
    render,
)
from hr_assistant.hitl.repository import ReviewRepository, utc_now
from hr_assistant.hitl.service import ReviewRequest, ReviewService
from hr_assistant.hitl.ticketing import JiraTicketing, NoopTicketing, ServiceNowTicketing, build_ticketing
from hr_assistant.memory.sql import SqliteDatabase, _pg
from tests.graph_fakes import FakeIngestion

SECRET_QUESTION = "I was harassed by Alice on 3 March"


def _request(**overrides) -> ReviewRequest:
    values = {
        "kind": "chat",
        "reason": "sensitive",
        "thread_id": "thread-0001",
        "subject": "thread:thread-0001",
        "owner_id": "dev-user",
        "interrupt_id": "intr-1",
        "question": SECRET_QUESTION,
        "draft": "a draft answer",
        "request_id": "req-1",
    }
    values.update(overrides)
    return ReviewRequest(**values)


@pytest.fixture
async def queue(make_settings):
    db = await SqliteDatabase.open(":memory:")
    repo = ReviewRepository(db)
    await repo.setup()
    memory = MemoryNotifier()

    def _service(notifier=None, ticketing=None, **settings):
        return ReviewService(
            repo,
            make_settings(**settings),
            notifier=notifier or CompositeNotifier([memory]),
            ticketing=ticketing,
        )

    yield _service, repo, memory
    await db.aclose()


async def test_open_is_idempotent_per_paused_run(queue):
    make, repo, memory = queue
    service = make()
    first = await service.open(_request())
    again = await service.open(_request())
    assert again.id == first.id and len(memory.sent) == 1
    assert [e.action for e in await repo.audit_trail(first.id)] == ["created", "notified"]


async def test_deadline_is_the_sla_from_creation(queue):
    make, _, _ = queue
    review = await make(hitl_review_sla_minutes=30).open(_request())
    from datetime import datetime

    created = datetime.fromisoformat(review.created_at)
    assert datetime.fromisoformat(review.due_at) - created == timedelta(minutes=30)


async def test_overdue_reviews_are_escalated_and_notified_once(queue):
    make, repo, memory = queue
    service = make(hitl_review_sla_minutes=1)
    review = await service.open(_request())
    assert await service.escalate_overdue(utc_now()) == []  # not due yet
    overdue = await service.escalate_overdue(utc_now() + timedelta(minutes=2))
    assert [r.id for r in overdue] == [review.id]
    assert (await repo.get(review.id)).status == "escalated"
    assert [n.event for n in memory.sent] == ["created", "overdue"]
    assert await service.escalate_overdue(utc_now() + timedelta(minutes=5)) == []  # once only
    assert "escalated" in [e.action for e in await repo.audit_trail(review.id)]


async def test_an_overdue_review_can_still_be_decided(queue):
    make, repo, _ = queue
    service = make(hitl_review_sla_minutes=1)
    resumed = []

    async def resumer(review, decision):
        resumed.append(decision["action"])

    service.register_resumer("chat", resumer)
    review = await service.open(_request())
    await service.escalate_overdue(utc_now() + timedelta(minutes=2))
    await service.decide(review.id, action="approve", actor="hr-1")
    assert resumed == ["approve"] and (await repo.get(review.id)).status == "resolved"


async def test_notification_failure_is_audited_not_raised(queue):
    make, repo, _ = queue

    class Broken:
        name = "email"

        async def notify(self, note):
            raise ConnectionRefusedError("smtp down")

    review = await make(notifier=CompositeNotifier([Broken()])).open(_request())
    trail = await repo.audit_trail(review.id)
    assert trail[-1].action == "notify_failed" and "email" in trail[-1].detail


async def test_no_notification_channel_is_audited(queue):
    make, repo, _ = queue
    review = await make(notifier=CompositeNotifier([])).open(_request())
    assert (await repo.audit_trail(review.id))[-1].detail.startswith("event=created channels=0")


async def test_audit_never_holds_the_question_or_answer(queue):
    make, repo, _ = queue
    service = make()

    async def resumer(review, decision):
        return None

    service.register_resumer("chat", resumer)
    review = await service.open(_request())
    await service.decide(review.id, action="edit", actor="hr-1", answer="Private edited reply")
    text = repr(await repo.audit_trail(review.id))
    assert SECRET_QUESTION not in text and "Private edited reply" not in text and "a draft answer" not in text


async def test_decision_validation(queue):
    make, _, _ = queue
    service = make()
    review = await service.open(_request(draft=""))
    with pytest.raises(InvalidRequestError):
        await service.decide(review.id, action="approve", actor="hr-1")  # nothing to approve
    with pytest.raises(InvalidRequestError):
        await service.decide(review.id, action="edit", actor="hr-1", answer="   ")
    with pytest.raises(InvalidRequestError):
        await service.decide(review.id, action="edit", actor="hr-1", answer="x" * 4001)
    with pytest.raises(InvalidRequestError):
        await service.decide(review.id, action="delete", actor="hr-1")
    assert (await service.get(review.id)).status == "pending"  # nothing was claimed


async def test_missing_resumer_reopens_and_reports_unavailable(queue):
    make, repo, _ = queue
    service = make()
    review = await service.open(_request())
    with pytest.raises(DependencyUnavailableError):
        await service.decide(review.id, action="reject", actor="hr-1")
    assert (await repo.get(review.id)).status == "pending"


async def test_ticket_reference_is_stored_when_created(queue):
    make, repo, _ = queue

    class Ticketing:
        name = "fake"

        async def create(self, *, review_id, kind, reason):
            return "INC0012345"

    review = await make(ticketing=Ticketing()).open(_request())
    assert (await repo.get(review.id)).ticket_ref == "INC0012345"
    assert "ticket_created" in [e.action for e in await repo.audit_trail(review.id)]


async def test_ticketing_stubs_create_nothing(make_settings):
    assert isinstance(build_ticketing(make_settings()), NoopTicketing)
    assert isinstance(build_ticketing(make_settings(ticketing_backend="servicenow")), ServiceNowTicketing)
    assert isinstance(build_ticketing(make_settings(ticketing_backend="jira")), JiraTicketing)
    for stub in (NoopTicketing(), ServiceNowTicketing(), JiraTicketing()):
        assert await stub.create(review_id="r", kind="chat", reason="sensitive") is None


# ---- notifiers -----------------------------------------------------------------------------------
NOTE = Notification("a" * 32, "chat", "sensitive", "2026-12-01T10:00:00.000000+00:00", "created")


def test_rendered_notification_has_only_fixed_fields():
    subject, body = render(NOTE, "https://hr.example")
    assert "review needed: sensitive" in subject and NOTE.review_id in body
    assert "https://hr.example/admin/reviews" in body
    overdue_subject, _ = render(
        Notification(NOTE.review_id, "chat", "sensitive", "d", "overdue"), "https://h"
    )
    assert overdue_subject.startswith("[HR assistant] OVERDUE")


async def test_email_notifier_sends_through_smtp(make_settings, monkeypatch):
    sent: list[EmailMessage] = []
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls.append(f"connect {host}:{port}")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self):
            calls.append("starttls")

        def login(self, user, password):
            calls.append(f"login {user}")

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(notifier_module.smtplib, "SMTP", FakeSMTP)
    settings = make_settings(
        smtp_host="mail.local",
        smtp_port=2525,
        smtp_user="bot",
        smtp_password="pw",
        smtp_starttls=True,
        hitl_notify_email_to="hr@example.com, lead@example.com",
    )
    await EmailNotifier(settings).notify(NOTE)
    assert calls == ["connect mail.local:2525", "starttls", "login bot"]
    assert sent[0]["To"] == "hr@example.com, lead@example.com"
    assert NOTE.review_id in sent[0].get_content()


async def test_webhook_notifier_posts_text(make_settings):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    settings = make_settings(hitl_webhook_url="https://hooks.slack.example/T1/B2/abc")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await WebhookNotifier(settings, http).notify(NOTE)
    assert str(seen[0].url) == "https://hooks.slack.example/T1/B2/abc"
    import json

    assert NOTE.review_id in json.loads(seen[0].content)["text"]


async def test_composite_reports_failed_channels():
    class Fails:
        name = "teams"

        async def notify(self, note):
            raise httpx.ConnectError("down")

    ok = MemoryNotifier()
    assert await CompositeNotifier([ok, Fails()]).notify(NOTE) == ["teams"]
    assert ok.sent == [NOTE]


def test_build_notifier_picks_configured_channels(make_settings):
    assert build_notifier(make_settings(), None).notifiers == []
    both = build_notifier(
        make_settings(
            smtp_host="mail.local",
            hitl_notify_email_to="hr@example.com",
            hitl_webhook_url="https://hooks.example/x",
            hitl_webhook_kind="teams",
        ),
        None,
    )
    assert [n.name for n in both.notifiers] == ["email", "teams"]
    # SMTP host without recipients sends nothing.
    assert build_notifier(make_settings(smtp_host="mail.local"), None).notifiers == []


def test_settings_validation(make_settings):
    with pytest.raises(ValidationError):
        make_settings(hitl_webhook_url="http://hooks.example/x")  # https only
    with pytest.raises(ValidationError):
        make_settings(hitl_notify_email_to="not-an-email")
    with pytest.raises(ValidationError):
        make_settings(hitl_notify_email_to="a@b.com\nBcc: x@y.com")
    with pytest.raises(ValidationError):
        make_settings(hitl_review_sla_minutes=0)
    assert (
        make_settings(hitl_public_base_url="https://hr.example/").hitl_public_base_url == "https://hr.example"
    )


def test_postgres_placeholders_and_percent_guard():
    assert _pg("SELECT * FROM t WHERE a = ? AND b = ?") == "SELECT * FROM t WHERE a = %s AND b = %s"
    with pytest.raises(ValueError):
        _pg("SELECT * FROM t WHERE a LIKE '%x'")


# ---- document approvals ------------------------------------------------------------------------
@pytest.fixture
async def documents(queue):
    make, repo, memory = queue
    service = make()
    ingestion = FakeIngestion()
    approvals = DocumentApprovals(build_document_graph(ingestion, checkpointer=InMemorySaver()), service)
    service.register_resumer("document", approvals.resume)
    return approvals, service, ingestion, repo


async def _ingested(ingestion, tmp_path, held=None):
    path = tmp_path / "policy.md"
    path.write_text("# Leave\nEmployees get 20 days.", encoding="utf-8")
    ingestion.held_reason = held
    return await ingestion.ingest(path, title="Leave policy", source_name="leave.md")


async def test_document_approve_publishes_the_version(documents, tmp_path):
    approvals, service, ingestion, _ = documents
    result = await _ingested(ingestion, tmp_path)
    review = await approvals.submit(result, actor="hr-admin", request_id="req-1")
    assert (review.kind, review.reason) == ("document", "new_document") and ingestion.published == []
    await service.decide(review.id, action="approve", actor="hr-admin")
    assert ingestion.published == [(result.metadata.doc_id, 1)] and ingestion.archived == []


async def test_document_reject_archives_and_edit_is_refused(documents, tmp_path):
    approvals, service, ingestion, _ = documents
    result = await _ingested(ingestion, tmp_path, held="prompt_injection")
    review = await approvals.submit(result, actor="hr-admin", request_id="req-1")
    assert review.reason == "prompt_injection"
    with pytest.raises(InvalidRequestError):
        await service.decide(review.id, action="edit", actor="hr-admin", answer="x")
    await service.decide(review.id, action="reject", actor="hr-admin")
    assert ingestion.archived == [(result.metadata.doc_id, 1)] and ingestion.published == []


async def test_one_open_approval_per_document_version(documents, tmp_path):
    approvals, _, ingestion, repo = documents
    result = await _ingested(ingestion, tmp_path)
    first = await approvals.submit(result, actor="hr-admin", request_id="req-1")
    second = await approvals.submit(result, actor="hr-admin", request_id="req-2")
    assert first.id == second.id and len(await repo.list(("pending",))) == 1


async def test_failed_publish_can_be_retried_or_rejected(documents, tmp_path):
    approvals, service, ingestion, repo = documents
    result = await _ingested(ingestion, tmp_path)
    review = await approvals.submit(result, actor="hr-admin", request_id="req-1")
    ingestion.publish_error = ConnectionError("qdrant down")
    with pytest.raises(DependencyUnavailableError):
        await service.decide(review.id, action="approve", actor="hr-admin")
    assert (await repo.get(review.id)).status == "pending"
    ingestion.publish_error = None
    await service.decide(review.id, action="reject", actor="hr-admin")  # a different decision on retry
    assert ingestion.archived == [(result.metadata.doc_id, 1)] and ingestion.published == []
    with pytest.raises(ConflictError):
        await service.decide(review.id, action="approve", actor="hr-admin")


# ---- adversarial review fixes (R2, R3, R5, R6) ------------------------------------------------------
async def test_background_notifications_never_delay_the_caller(queue):
    """R2: a slow webhook must not delay (or cancel) the employee's chat turn."""
    import asyncio

    make, repo, _ = queue
    release = asyncio.Event()

    class Slow:
        name = "webhook"

        async def notify(self, note):
            await release.wait()

    service = ReviewService(
        repo, make()._settings, notifier=CompositeNotifier([Slow()]), notify_in_background=True
    )
    review = await asyncio.wait_for(service.open(_request()), timeout=1)
    assert [e.action for e in await repo.audit_trail(review.id)] == ["created"]
    release.set()
    await service.drain()
    assert [e.action for e in await repo.audit_trail(review.id)] == ["created", "notified"]


async def test_a_cancelled_sqlite_call_leaves_the_connection_usable():
    """R3: cancelling a query mid-transaction must not leave the shared connection in one."""
    import asyncio

    db = await SqliteDatabase.open(":memory:")
    try:
        await db.execute("CREATE TABLE t (x INTEGER)")
        for _ in range(20):
            task = asyncio.create_task(db.execute("INSERT INTO t VALUES (1)"))
            await asyncio.sleep(0)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await db.execute("INSERT INTO t VALUES (2)")
        assert (await db.fetchone("SELECT count(*) AS n FROM t WHERE x = 2"))["n"] == 1
    finally:
        await db.aclose()


async def test_concurrent_opens_of_one_pause_create_one_review(queue):
    """R6: two workers handing over the same paused run get the same review."""
    import asyncio

    make, repo, memory = queue
    service = make()
    first, second = await asyncio.gather(service.open(_request()), service.open(_request()))
    assert first.id == second.id and len(await repo.list(("pending",))) == 1 and len(memory.sent) == 1


@pytest.mark.parametrize(
    "sentence",
    [
        "Your claim will be rejected if receipts are missing.",
        "Your leave request will be approved in the system.",
        "We grant the standard 14 days of leave.",
        "Up to 2 days of remote work, with manager approval.",
        "Your request is approved once your manager signs it.",
        "You get 20 days of paid annual leave.",
    ],
)
def test_policy_statements_are_not_decisions(sentence):
    """R5: restating a rule is not a decision on the employee's case."""
    from hr_assistant.graph.review_rules import implies_decision

    assert implies_decision(sentence) is False


@pytest.mark.parametrize(
    "sentence",
    [
        "Your leave request is approved for next week.",
        "I have approved your request.",
        "An exception has been granted for you.",
        "Permohonan anda telah diluluskan.",
    ],
)
def test_completed_decisions_are_detected(sentence):
    from hr_assistant.graph.review_rules import implies_decision

    assert implies_decision(sentence) is True
