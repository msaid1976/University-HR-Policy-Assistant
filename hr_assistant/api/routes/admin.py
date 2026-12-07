"""HR staff routes: the review queue, eval candidates, policy documents and costs.

Roles (Stage 11): ``hr_reviewer`` and ``hr_admin`` work the review queue and see the feedback
candidates; only ``hr_admin`` sees costs, manages documents and decides a document approval
(it publishes policy). The acting person is always the signed-in user, never a request value.

Document upload is ported from Code B's ``POST /ingest`` (``reference/code_b/app/api/routes.py``),
with these changes: signed-in administrators instead of a shared key, the file is validated by
``IngestionService`` (type, size, signature, zip-bomb check), and a new version is stored
``pending`` and only published when an administrator approves its review.
"""

from __future__ import annotations

import tempfile
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, Literal

import anyio
from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi import Path as PathParam

from hr_assistant.api.dependencies import get_container, get_request_id
from hr_assistant.api.schemas import (
    REVIEW_ID_PATTERN,
    AuditOut,
    BlockedQuestionOut,
    BlockedVerdict,
    CostReport,
    DocumentOut,
    DocumentUploadResponse,
    ErrorResponse,
    ReviewEdit,
    ReviewOut,
    WithdrawResponse,
)
from hr_assistant.auth.dependencies import current_user, require_role
from hr_assistant.auth.rbac import Principal, Role, UserProfile
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import (
    AuthorizationError,
    ConflictError,
    DependencyUnavailableError,
    DuplicateDocumentError,
    HRAssistantError,
    InvalidRequestError,
    NotFoundError,
)
from hr_assistant.hitl.documents import document_subject
from hr_assistant.hitl.repository import OPEN_STATUSES, STATUSES
from hr_assistant.ingestion.duplicates import base_version, similar_documents, widened
from hr_assistant.ingestion.loaders import SUPPORTED_SUFFIXES
from hr_assistant.ingestion.metadata import Audience, document_id, sha256_bytes
from hr_assistant.observability.logger import get_logger
from hr_assistant.retrieval.access_filter import normalise_values
from hr_assistant.retrieval.vector_store import utc_today

logger = get_logger(__name__)

UPLOAD_PATH = "/api/admin/documents"
UPLOAD_CHUNK = 64 * 1024
ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    413: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
    503: {"model": ErrorResponse},
}


async def acting_user(
    container: AppContainer = Depends(get_container), user: UserProfile = Depends(current_user)
) -> AsyncIterator[UserProfile]:
    """The acting HR user, for routes that store their id: counted as one of their turns, so
    it is refused while their data is being deleted and a deletion waits for it (Stage 9)."""
    try:
        chat = await container.chat_service()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"chat service unavailable: {type(exc).__name__}") from exc
    async with chat.turn(user.user_id):
        yield user


staff = require_role(Role.HR_REVIEWER, Role.HR_ADMIN)
admin_only = require_role(Role.HR_ADMIN)
ADMIN = [Depends(admin_only)]
router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(staff)])
ReviewId = PathParam(pattern=REVIEW_ID_PATTERN)


async def _reviews(container: AppContainer) -> Any:
    try:
        return await container.review_service()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"reviews unavailable: {type(exc).__name__}") from exc


def _out(review: Any) -> ReviewOut:
    return ReviewOut(**{name: getattr(review, name) for name in ReviewOut.model_fields})


# ---- reviews ---------------------------------------------------------------------------------
@router.get("/reviews", response_model=list[ReviewOut], responses=ERRORS)
async def list_reviews(
    status: Literal["open", "pending", "escalated", "resolved", "cancelled", "all"] = Query("open"),
    container: AppContainer = Depends(get_container),
) -> list[ReviewOut]:
    statuses = {"open": OPEN_STATUSES, "all": STATUSES}.get(status, (status,))
    return [_out(review) for review in await (await _reviews(container)).list(tuple(statuses))]


@router.get("/reviews/{review_id}", response_model=ReviewOut, responses=ERRORS)
async def get_review(
    review_id: str = ReviewId, container: AppContainer = Depends(get_container)
) -> ReviewOut:
    return _out(await (await _reviews(container)).get(review_id))


@router.get("/reviews/{review_id}/audit", response_model=list[AuditOut], responses=ERRORS)
async def review_audit(
    review_id: str = ReviewId, container: AppContainer = Depends(get_container)
) -> list[AuditOut]:
    trail = await (await _reviews(container)).audit_trail(review_id)
    return [AuditOut(actor=e.actor, action=e.action, detail=e.detail, at=e.at) for e in trail]


async def _decide(
    container: AppContainer,
    review_id: str,
    action: str,
    user: UserProfile,
    principal: Principal,
    answer: str | None,
) -> ReviewOut:
    service = await _reviews(container)
    if principal.role != Role.HR_ADMIN and (await service.get(review_id)).kind == "document":
        raise AuthorizationError(
            "document approval needs hr_admin",
            public_message="Only an administrator can decide a document approval.",
        )
    try:
        with anyio.fail_after(container.settings.chat_timeout_seconds):
            review = await service.decide(review_id, action=action, actor=user.user_id, answer=answer)
    except TimeoutError as exc:
        raise DependencyUnavailableError("review resume timed out") from exc
    return _out(review)


@router.post("/reviews/{review_id}/approve", response_model=ReviewOut, responses=ERRORS)
async def approve_review(
    review_id: str = ReviewId,
    container: AppContainer = Depends(get_container),
    principal: Principal = Depends(staff),
    user: UserProfile = Depends(acting_user),
) -> ReviewOut:
    return await _decide(container, review_id, "approve", user, principal, None)


@router.post("/reviews/{review_id}/edit", response_model=ReviewOut, responses=ERRORS)
async def edit_review(
    payload: ReviewEdit,
    review_id: str = ReviewId,
    container: AppContainer = Depends(get_container),
    principal: Principal = Depends(staff),
    user: UserProfile = Depends(acting_user),
) -> ReviewOut:
    return await _decide(container, review_id, "edit", user, principal, payload.answer)


@router.post("/reviews/{review_id}/reject", response_model=ReviewOut, responses=ERRORS)
async def reject_review(
    review_id: str = ReviewId,
    container: AppContainer = Depends(get_container),
    principal: Principal = Depends(staff),
    user: UserProfile = Depends(acting_user),
) -> ReviewOut:
    return await _decide(container, review_id, "reject", user, principal, None)


# ---- feedback -> eval candidates ------------------------------------------------------------
async def _blocked_log(container: AppContainer) -> Any:
    try:
        return await container.blocked_questions()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"blocked questions unavailable: {type(exc).__name__}") from exc


async def _blocked_out(container: AppContainer, items: list[Any]) -> list[BlockedQuestionOut]:
    users = (await container.identity()).users
    accounts = {user_id: await users.get(user_id) for user_id in {item.user_id for item in items}}
    out = []
    for item in items:
        account = accounts[item.user_id]
        fields = {
            name: getattr(item, name) for name in BlockedQuestionOut.model_fields if hasattr(item, name)
        }
        out.append(
            BlockedQuestionOut(
                **fields,
                user_email=account.email if account else "",
                user_active=bool(account.active) if account else None,
            )
        )
    return out


@router.get(
    "/blocked-questions", response_model=list[BlockedQuestionOut], responses=ERRORS, dependencies=ADMIN
)
async def list_blocked_questions(
    status: Literal["open", "attack", "false_alarm", "all"] = "open",
    container: AppContainer = Depends(get_container),
) -> list[BlockedQuestionOut]:
    """Review only: nothing here answers or releases a blocked question."""
    log = await _blocked_log(container)
    return await _blocked_out(container, await log.list(None if status == "all" else status))


@router.post(
    "/blocked-questions/{item_id}/decide",
    response_model=BlockedQuestionOut,
    responses=ERRORS,
    dependencies=ADMIN,
)
async def decide_blocked_question(
    payload: BlockedVerdict,
    item_id: str = PathParam(pattern=r"^[0-9a-f]{32}$"),
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(acting_user),
) -> BlockedQuestionOut:
    log = await _blocked_log(container)
    item = await log.decide(item_id, payload.verdict, decided_by=user.user_id)
    if item is None:
        raise NotFoundError("blocked question not found")
    await container.audit_safely(
        "review",
        actor=user.user_id,
        subject=f"blocked:{item_id}",
        request_id=request_id,
        outcome=payload.verdict,
    )
    return (await _blocked_out(container, [item]))[0]


@router.get("/costs", response_model=CostReport, responses=ERRORS, dependencies=ADMIN)
async def costs(
    days: int = Query(default=7, ge=1, le=90), container: AppContainer = Depends(get_container)
) -> CostReport:
    """Cost per day and the users with the highest cost (keyed hashes), from the gateway's usage."""
    from hr_assistant.gateway.pricing import PriceTable

    try:
        report = await container.cost_recorder.summary(days)
    except Exception as exc:
        raise DependencyUnavailableError(f"cost report unavailable: {type(exc).__name__}") from exc
    prices = PriceTable.build(container.settings.llm_prices).prices
    return CostReport(days=report, prices=prices)


@router.get("/feedback/candidates", responses=ERRORS)
async def eval_candidates(container: AppContainer = Depends(get_container)) -> list[dict[str, Any]]:
    """👎 or reported answers, for a person to promote into the eval dataset."""
    return await (await container.feedback_service()).eval_candidates()


# ---- documents ----------------------------------------------------------------------------------
async def _catalogue(container: AppContainer) -> list[dict[str, Any]]:
    try:
        with anyio.fail_after(container.settings.chat_timeout_seconds):
            return await container.document_catalogue()
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"document list unavailable: {type(exc).__name__}") from exc


def _invalid(message: str) -> InvalidRequestError:
    return InvalidRequestError("document rejected", public_message=message)


def _audience(fields: dict[str, str], inherited: dict[str, Any] | None) -> Audience | None:
    """The audience typed in the form (comma-separated; ``*`` is everyone). With every field
    left empty, a new version keeps its document's audience: an update never widens access."""
    if not any(value.strip() for value in fields.values()):
        return Audience(**inherited) if inherited else None
    values = {}
    for name, text in fields.items():
        if not text.strip():
            values[name] = list((inherited or {}).get(name) or ["*"])
            continue
        typed = [item for item in text.split(",") if item.strip()]
        if not typed:  # only separators: not "everyone"
            raise _invalid("Enter audience values, or * for everyone.")
        values[name] = normalise_values(name, typed)
    if any(len(items) > 50 or any(len(item) > 64 for item in items) for items in values.values()):
        raise _invalid("The audience is too long.")
    return Audience(**values)


def _approval_note(meta: Any, versions: list[dict[str, Any]]) -> str:
    """Who and when, for the approver; says loudly when the audience grows."""
    audience = meta.audience.model_dump()
    limits = [f"{k.replace('_', ' ')} {', '.join(v)}" for k, v in audience.items() if v != ["*"]]
    note = f" · audience: {'; '.join(limits) or 'everyone'} · from {meta.effective_from}"
    if meta.effective_to:
        note += f" to {meta.effective_to}"
    published = [row for row in versions if row.get("status") == "published"]
    current = max(published, key=lambda row: int(row.get("version") or 0), default=None)
    if str(meta.effective_from) <= str(utc_today()):
        scheduled = sorted(
            int(row.get("version") or 0)
            for row in published
            if str(row.get("effective_from") or "")[:10] > str(utc_today())
        )
        if scheduled:
            note += f" · WARNING: approving removes the scheduled version(s) {', '.join(map(str, scheduled))}"
    wider = widened(audience, (current or {}).get("audience"))
    if wider:
        note += f" · WARNING: wider audience than the published version ({', '.join(wider)})"
    return note


@router.get(
    UPLOAD_PATH.removeprefix("/api/admin"),
    response_model=list[DocumentOut],
    responses=ERRORS,
    dependencies=ADMIN,
)
async def list_documents(container: AppContainer = Depends(get_container)) -> list[DocumentOut]:
    """Every stored policy version, by title, newest version first."""
    rows = await _catalogue(container)
    documents = [
        DocumentOut(
            doc_id=str(row["doc_id"]),
            version=int(row["version"]),
            title=str(row.get("title") or "Untitled"),
            status=str(row.get("status") or "unknown"),
            language=str(row.get("language") or ""),
            effective_from=str(row.get("effective_from") or "")[:10],
            effective_to=str(row.get("effective_to") or "")[:10],
            held_reason=str(row.get("held_reason") or ""),
            audience=dict(row.get("audience") or {}),
        )
        for row in rows
    ]
    return sorted(documents, key=lambda d: (d.title.casefold(), d.doc_id, -d.version))


@router.post(
    UPLOAD_PATH.removeprefix("/api/admin"),
    status_code=201,
    response_model=DocumentUploadResponse,
    responses=ERRORS,
    dependencies=ADMIN,
)
async def upload_document(
    file: UploadFile = File(...),
    title: str | None = Form(default=None, max_length=200),
    language: Literal["en", "ms"] = Form(default="en"),
    replaces: str = Form(default="", max_length=64),  # the doc_id this file is a new version of
    confirm_new: bool = Form(default=False),  # "yes, it is a separate document"
    effective_from: date | None = Form(default=None),
    effective_to: date | None = Form(default=None),
    country: str = Form(default="", max_length=500),
    department: str = Form(default="", max_length=500),
    grade: str = Form(default="", max_length=500),
    employment_type: str = Form(default="", max_length=500),
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(acting_user),
) -> DocumentUploadResponse:
    """Store a policy document as ``pending`` and open an approval review for it."""
    name = Path(file.filename or "").name
    if not name or Path(name).suffix.lower() not in SUPPORTED_SUFFIXES or len(name) > 200:
        raise InvalidRequestError(
            "unsupported upload", public_message="Upload a PDF, DOCX, Markdown or text file."
        )
    if effective_to is not None and effective_to < max(effective_from or utc_today(), utc_today()):
        raise _invalid("The end date must be today or later, and not before the start date.")
    catalogue = await _catalogue(container)
    target = replaces or document_id(name)
    versions = [row for row in catalogue if str(row.get("doc_id")) == target]
    if replaces and not versions:
        raise _invalid("The document to replace no longer exists. Refresh the list.")
    contents = await file.read(container.settings.ingestion_max_upload_bytes + 1)
    await file.seek(0)
    digest = sha256_bytes(contents)
    base = base_version(versions, digest)
    wanted_title = (title or "").strip() or str((base or {}).get("title") or "") or Path(name).stem
    if not versions and not confirm_new:
        similar = similar_documents(wanted_title, target, catalogue, name=name, digest=digest)
        if similar:
            raise DuplicateDocumentError(
                "possible duplicate",
                public_message=(
                    f"This looks like a new copy of: {', '.join(similar[:3])}. To update it, choose it "
                    "under 'Replaces'. Otherwise confirm that this is a separate document."
                ),
            )
    audience = _audience(
        {"country": country, "department": department, "grade": grade, "employment_type": employment_type},
        (base or {}).get("audience"),
    )
    approvals = await container.document_approvals()
    limit = container.settings.ingestion_max_upload_bytes
    with tempfile.TemporaryDirectory(prefix="hr-upload-") as tmp:
        path = Path(tmp) / f"upload{Path(name).suffix.lower()}"
        size = 0
        with path.open("wb") as out:
            while chunk := await file.read(UPLOAD_CHUNK):
                size += len(chunk)
                if size > limit:
                    raise InvalidRequestError(
                        "upload too large", public_message="The document is larger than the upload limit."
                    )
                await anyio.to_thread.run_sync(out.write, chunk)
        try:
            # status=None: a new version is stored ``pending``; re-uploading an identical,
            # already published version leaves it published (it is not taken down).
            result = await container.ingestion.ingest(
                path,
                title=wanted_title,
                language=language,
                claimed_mime=file.content_type,
                source_name=name,
                doc_id=target,
                audience=audience,
                effective_from=effective_from,
                effective_to=effective_to,
            )
            if result.metadata.status == "archived":
                # A withdrawn version uploaded again: back to the approval queue.
                await container.ingestion.set_status(target, result.metadata.version, "pending")
                result = replace(result, metadata=result.metadata.model_copy(update={"status": "pending"}))
        except ValueError as exc:
            conflict = type(exc).__name__ == "VersionConflictError"
            logger.warning("document upload rejected: %s request_id=%s", type(exc).__name__, request_id)
            if type(exc).__name__ == "MetadataConflictError":
                raise ConflictError(
                    "same content, other metadata",
                    public_message=(
                        "This exact file is already stored with other dates or audience. "
                        "Change the file, or leave those fields empty."
                    ),
                ) from exc
            if conflict:
                raise ConflictError(
                    "version clash", public_message="Another upload of this document is in progress."
                ) from exc
            raise InvalidRequestError(
                "document rejected",
                public_message="The document could not be accepted. Check its type, size and text content.",
            ) from exc
        except HRAssistantError:
            raise
        except Exception as exc:
            raise DependencyUnavailableError(f"ingestion failed: {type(exc).__name__}") from exc
    meta = result.metadata
    review_id = None
    if meta.status == "pending":
        review = await approvals.submit(
            result, actor=user.user_id, request_id=request_id, note=_approval_note(meta, versions)
        )
        review_id = review.id
    await container.audit_safely(
        "ingest",
        actor=user.user_id,
        subject=f"doc:{meta.doc_id}:v{meta.version}",
        request_id=request_id,
        outcome=meta.status,
        detail=f"held={result.held_reason or ''} chunks={result.chunk_count}",
    )
    logger.info(
        "document uploaded doc_id=%s version=%s status=%s held=%s request_id=%s",
        meta.doc_id,
        meta.version,
        meta.status,
        bool(result.held_reason),
        request_id,
    )
    return DocumentUploadResponse(
        doc_id=meta.doc_id,
        version=meta.version,
        status=meta.status,
        held_reason=result.held_reason,
        chunks=result.chunk_count,
        review_id=review_id,
        request_id=request_id,
    )


@router.post(
    UPLOAD_PATH.removeprefix("/api/admin") + "/{doc_id}/versions/{version}/withdraw",
    response_model=WithdrawResponse,
    responses=ERRORS,
    dependencies=ADMIN,
)
async def withdraw_document(
    doc_id: str = PathParam(pattern=r"^[A-Za-z0-9_-]{1,64}$"),
    version: int = PathParam(ge=1),
    container: AppContainer = Depends(get_container),
    request_id: str = Depends(get_request_id),
    user: UserProfile = Depends(acting_user),
) -> WithdrawResponse:
    """Take a published or pending version out of use: it is archived and no longer searched."""
    rows = [
        row
        for row in await _catalogue(container)
        if str(row.get("doc_id")) == doc_id and int(row.get("version") or 0) == version
    ]
    if not rows:
        raise NotFoundError("document version not found")
    # An already archived version is withdrawn again on purpose: if an earlier attempt failed
    # after archiving (for example while invalidating cached answers), this finishes it.
    reviews = await _reviews(container)
    try:
        # The approval first, so it cannot publish the version again afterwards.
        await reviews.cancel_open(document_subject(doc_id, version), detail="document withdrawn")
        await container.ingestion.archive(doc_id, version)
    except HRAssistantError:
        raise
    except Exception as exc:
        raise DependencyUnavailableError(f"withdraw failed: {type(exc).__name__}") from exc
    await container.audit_safely(
        "publish",
        actor=user.user_id,
        subject=document_subject(doc_id, version),
        request_id=request_id,
        outcome="withdrawn",
    )
    return WithdrawResponse(doc_id=doc_id, version=version, request_id=request_id)
