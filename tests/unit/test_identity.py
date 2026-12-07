"""Stage 11: passwords, session tokens, accounts, company tokens and the audience filter."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError
from starlette.requests import Request

from hr_assistant.auth import admin_keys
from hr_assistant.auth.dependencies import authenticate
from hr_assistant.auth.identity import LoginLimiter
from hr_assistant.auth.jwt import TokenService
from hr_assistant.auth.oidc import OidcVerifier, throttled_lookup
from hr_assistant.auth.passwords import hash_password, password_problem, verify_password
from hr_assistant.auth.rbac import Role, UserProfile
from hr_assistant.auth.users import LOCK_AFTER_FAILURES, LOCK_MINUTES, UserService
from hr_assistant.core.container import AppContainer
from hr_assistant.core.exceptions import AuthenticationError, ConflictError, InvalidRequestError
from hr_assistant.ingestion.duplicates import base_version, widened
from hr_assistant.ingestion.metadata import Audience
from hr_assistant.ingestion.service import IngestionService, MetadataConflictError, WithdrawnVersionError
from hr_assistant.memory.sql import SqliteDatabase
from hr_assistant.retrieval.access_filter import access_filter, normalise_values
from hr_assistant.retrieval.service import HybridRetriever, RetrievalMode
from hr_assistant.retrieval.vector_store import utc_today
from tests.unit.retrieval_fakes import DIM, FakeDense, FakeSparse, memory_repository

SECRET = "unit-test-signing-secret-0123456789abcdef"
PASSWORD = "correct horse battery"


def tokens(**overrides):
    values = {"algorithm": "HS256", "issuer": "app", "audience": "app", "minutes": 5} | overrides
    return TokenService(overrides.pop("secret", SECRET), **{k: v for k, v in values.items() if k != "secret"})


# ---- passwords and tokens ---------------------------------------------------------------
def test_password_hashes_are_salted_and_verify_only_the_password():
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second and PASSWORD not in first
    assert verify_password(PASSWORD, first) and not verify_password(PASSWORD + "x", first)
    assert not verify_password(PASSWORD, "not-a-hash")


@pytest.mark.parametrize("password", ["short", "aaaaaaaaaaaaaaaa", "jane.doe-has-a-pass", "x" * 129])
def test_weak_passwords_are_refused(password):
    assert password_problem(password, "jane.doe@acme.example")


def test_a_token_round_trips():
    service = tokens()
    claims = service.verify(service.issue("user1", 3))
    assert (claims.user_id, claims.version) == ("user1", 3)


def _claims(**overrides):
    now = datetime.now(UTC)
    values = {"sub": "u", "ver": 1, "iat": now, "exp": now + timedelta(minutes=5), "iss": "app", "aud": "app"}
    return values | overrides


def _signed_with_empty_key():
    """What a forger sends if the server's secret were empty. (PyJWT itself now refuses to
    sign with an empty key, so the token is built by hand.)"""

    def part(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    claims = {k: int(v.timestamp()) if isinstance(v, datetime) else v for k, v in _claims().items()}
    body = part(b'{"alg":"HS256","typ":"JWT"}') + b"." + part(json.dumps(claims).encode())
    return (body + b"." + part(hmac.new(b"", body, "sha256").digest())).decode()


@pytest.mark.parametrize(
    "token",
    [
        _signed_with_empty_key(),
        jwt.encode(_claims(), "another-secret-0123456789abcdefghij", algorithm="HS256"),
        jwt.encode(_claims(), None, algorithm="none"),
        jwt.encode(_claims(exp=datetime.now(UTC) - timedelta(seconds=1)), SECRET, algorithm="HS256"),
        jwt.encode(_claims(aud="other"), SECRET, algorithm="HS256"),
        jwt.encode(_claims(iss="other"), SECRET, algorithm="HS256"),
        jwt.encode({"sub": "u"}, SECRET, algorithm="HS256"),
        "garbage",
    ],
)
def test_forged_expired_and_foreign_tokens_are_refused(token):
    with pytest.raises(AuthenticationError):
        tokens().verify(token)


def test_a_short_signing_secret_is_refused(make_settings):
    with pytest.raises(ValueError):
        TokenService("short", algorithm="HS256", issuer="a", audience="a", minutes=1)
    for value in ("too-short", "generate-with-python-secrets-token_urlsafe-48"):
        with pytest.raises(ValidationError):
            make_settings(jwt_secret=value)
    with pytest.raises(ValidationError):
        make_settings(jwt_algorithm="none")
    assert "JWT_SECRET" in make_settings(app_env="production").missing_runtime_settings()


def test_oidc_settings_come_together(make_settings):
    with pytest.raises(ValidationError):
        make_settings(oidc_issuer="https://login.example/tenant")


# ---- accounts ----------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, tzinfo=UTC)

    def __call__(self):
        return self.now


@pytest.fixture
async def accounts():
    db = await SqliteDatabase.open(":memory:")
    clock = Clock()
    service = UserService(db, clock=clock)
    await service.setup()
    yield service, clock
    await db.aclose()


async def _create(users, email="emp@acme.example", **extra):
    user, _ = await users.create(email=email, display_name="E", password=PASSWORD, **extra)
    return user


async def test_accounts_get_dotless_ids_and_normalised_attributes(accounts):
    users, _ = accounts
    user = await _create(users, " Emp@ACME.example ", country="my", department=" Human  Resources ")
    assert "." not in user.user_id and user.email == "emp@acme.example"
    assert (user.country, user.department, user.grade) == ("MY", "human resources", "*")
    assert "password_hash" not in user.public()
    with pytest.raises(ConflictError):
        await _create(users, "emp@acme.example")


async def test_repeated_wrong_passwords_lock_the_account_for_a_while(accounts):
    users, clock = accounts
    await _create(users)
    for _ in range(LOCK_AFTER_FAILURES):
        with pytest.raises(AuthenticationError):
            await users.authenticate("emp@acme.example", "wrong password here")
    with pytest.raises(AuthenticationError):
        await users.authenticate("emp@acme.example", PASSWORD)
    clock.now += timedelta(minutes=LOCK_MINUTES, seconds=1)
    assert (await users.authenticate("emp@acme.example", PASSWORD)).email == "emp@acme.example"


async def test_unknown_and_wrong_sign_ins_look_the_same(accounts):
    users, _ = accounts
    await _create(users)
    messages = set()
    for email in ("emp@acme.example", "nobody@acme.example"):
        with pytest.raises(AuthenticationError) as caught:
            await users.authenticate(email, "wrong password here")
        messages.add(caught.value.public_message)
    assert len(messages) == 1


@pytest.mark.parametrize("change", [{"role": "hr_reviewer"}, {"active": False}, {"country": "SG"}])
async def test_changing_an_account_ends_its_sessions(accounts, change):
    users, _ = accounts
    user = await _create(users)
    await users.update(user.user_id, actor_id="admin", **change)
    with pytest.raises(AuthenticationError):
        await users.session_user(user.user_id, user.token_version)


async def test_the_last_administrator_and_your_own_access_are_protected(accounts):
    users, _ = accounts
    admin = await _create(users, "admin@acme.example", role=Role.HR_ADMIN)
    with pytest.raises(ConflictError):
        await users.update(admin.user_id, actor_id=admin.user_id, role="employee")
    with pytest.raises(ConflictError):
        await users.update(admin.user_id, actor_id="someone", active=False)
    second = await _create(users, "second@acme.example", role=Role.HR_ADMIN)
    assert (await users.update(admin.user_id, actor_id=second.user_id, role="employee")).role == "employee"


async def test_invalid_account_values_are_refused(accounts):
    users, _ = accounts
    for bad in ({"email": "nope"}, {"role": "root"}, {"country": "<script>"}):
        with pytest.raises(InvalidRequestError):
            await users.create(**({"email": "a@acme.example", "display_name": "A"} | bad))


async def test_api_keys_belong_to_active_administrators_and_can_be_revoked(accounts):
    users, _ = accounts
    employee = await _create(users)
    with pytest.raises(ConflictError):
        await users.create_api_key(employee.user_id)
    admin = await _create(users, "admin@acme.example", role=Role.HR_ADMIN)
    key_id, key = await users.create_api_key(admin.user_id, "ci")
    assert (await users.api_key_user(key)).user_id == admin.user_id
    for wrong in (key + "x", f"{admin_keys.PREFIX}.{key_id}.guess", "", "hrk.unknown.x"):
        with pytest.raises(AuthenticationError):
            await users.api_key_user(wrong)
    await users.revoke_api_key(key_id)
    with pytest.raises(AuthenticationError):
        await users.api_key_user(key)


async def test_the_default_admin_is_refused_when_deployed():
    db = await SqliteDatabase.open(":memory:")
    development, deployed = UserService(db, dev_logins=True), UserService(db)
    await development.setup()
    admin = await development.ensure_dev_admin()
    key_id, key = await development.create_api_key(admin.user_id)
    assert (await development.authenticate("admin", "admin")).role == "hr_admin"
    # The same database moved to staging or production: the account is dead there.
    with pytest.raises(AuthenticationError):
        await deployed.authenticate("admin", "admin")
    with pytest.raises(AuthenticationError):
        await deployed.session_user(admin.user_id, admin.token_version)
    with pytest.raises(AuthenticationError):
        await deployed.api_key_user(key)
    with pytest.raises(ConflictError):
        await deployed.ensure_dev_admin()
    await db.aclose()


# ---- company (OIDC) tokens ----------------------------------------------------------------
@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _verifier(key):
    return OidcVerifier(
        issuer="https://login.example", audience="client-1", jwks_url="", key_for=lambda _: key.public_key()
    )


def _company_token(key, **overrides):
    claims = _claims(
        iss="https://login.example", aud="client-1", email="Emp@acme.example", email_verified=True
    )
    return jwt.encode(claims | overrides, key, algorithm="RS256")


async def test_a_company_token_yields_its_verified_email(rsa_key):
    verifier = _verifier(rsa_key)
    token = _company_token(rsa_key)
    assert verifier.claims_issuer(token)
    assert await verifier.email(token) == "emp@acme.example"


@pytest.mark.parametrize(
    "overrides", [{"aud": "other"}, {"email": ""}, {"email_verified": False}, {"exp": 1}]
)
async def test_unusable_company_tokens_are_refused(rsa_key, overrides):
    with pytest.raises(AuthenticationError):
        await _verifier(rsa_key).email(_company_token(rsa_key, **overrides))


async def test_a_company_token_signed_by_someone_else_is_refused(rsa_key):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(AuthenticationError):
        await _verifier(rsa_key).email(_company_token(other))
    with pytest.raises(AuthenticationError):
        await _verifier(rsa_key).email(jwt.encode(_claims(iss="https://login.example"), SECRET))


# ---- who sees which documents (Checkpoint 11) -----------------------------------------------
POLICIES = {
    "everyone.txt": None,
    "malaysia.txt": Audience(country=["MY"]),
    "my-engineering.txt": Audience(country=["MY"], department=["engineering"]),
}


@pytest.fixture
async def library(tmp_path, make_settings):
    settings = make_settings(jina_embedding_dimensions=DIM, jina_api_key="test-jina-key")
    client, repository = await memory_repository(settings)
    ingestion = IngestionService(
        repository, settings, dense_embedder=FakeDense(), sparse_encoder=FakeSparse()
    )
    for name, audience in POLICIES.items():
        path = tmp_path / name
        path.write_text(f"Leave policy text of {name}.", encoding="utf-8")
        await ingestion.ingest(path, status="published", audience=audience)
    yield repository, ingestion, tmp_path
    await client.close()


async def _visible(repository, **attributes):
    retriever = HybridRetriever(repository, FakeDense(), FakeSparse())
    user = UserProfile(user_id="u", role="employee", **attributes)
    hits = await retriever.retrieve(
        "leave policy", extra_filter=access_filter(user), mode=RetrievalMode.HYBRID
    )
    return sorted(hit.payload["title"] for hit in hits)


@pytest.mark.parametrize(
    ("attributes", "titles"),
    [
        ({}, ["everyone"]),
        ({"country": "SG", "department": "engineering"}, ["everyone"]),
        ({"country": "my"}, ["everyone", "malaysia"]),
        ({"country": "MY", "department": "Engineering"}, ["everyone", "malaysia", "my-engineering"]),
    ],
)
async def test_a_user_sees_only_documents_for_their_attributes(library, attributes, titles):
    assert await _visible(library[0], **attributes) == titles


def test_audience_values_are_normalised():
    assert normalise_values("country", [" my", "MY", ""]) == ["MY"]
    assert normalise_values("department", ["Sales", "*"]) == ["*"]
    assert normalise_values("grade", []) == ["*"]


async def test_identical_content_cannot_silently_get_another_audience_or_date(library):
    _, ingestion, tmp_path = library
    path = tmp_path / "malaysia.txt"
    with pytest.raises(MetadataConflictError):
        await ingestion.ingest(path, audience=Audience(country=["SG"]))
    with pytest.raises(MetadataConflictError):
        await ingestion.ingest(path, effective_from=datetime(2030, 1, 1).date())
    assert (await ingestion.ingest(path, audience=Audience(country=["MY"]))).idempotent


async def test_a_file_with_another_name_can_replace_a_document(library):
    repository, ingestion, tmp_path = library
    first = await ingestion.ingest(tmp_path / "everyone.txt")
    newer = tmp_path / "everyone-2027.txt"
    newer.write_text("Leave policy text, revised.", encoding="utf-8")
    second = await ingestion.ingest(newer, doc_id=first.metadata.doc_id, status="published")
    assert (second.metadata.doc_id, second.metadata.version) == (first.metadata.doc_id, 2)
    versions = await repository.document_versions(first.metadata.doc_id)
    assert [row["version"] for row in versions] == [2]


# ---- review findings: lockout, concurrent changes, keys, company identities, documents -------------
async def test_parallel_guesses_cannot_get_past_the_lock(accounts):
    users, _ = accounts
    await _create(users)
    attempts = ["wrong password here"] * 20 + [PASSWORD]
    results = await asyncio.gather(
        *(users.authenticate("emp@acme.example", p) for p in attempts), return_exceptions=True
    )
    assert all(isinstance(result, AuthenticationError) for result in results)


async def test_guessing_the_current_password_locks_and_ends_the_session(accounts):
    users, _ = accounts
    user = await _create(users)
    for _ in range(LOCK_AFTER_FAILURES):
        with pytest.raises(InvalidRequestError):
            await users.change_password(user.user_id, "wrong password here", "another good secret")
    with pytest.raises(InvalidRequestError):
        await users.change_password(user.user_id, PASSWORD, "another good secret")
    with pytest.raises(AuthenticationError):
        await users.session_user(user.user_id, user.token_version)


async def test_an_administrators_reset_wins_over_a_password_change_in_flight(accounts, monkeypatch):
    users, _ = accounts
    user = await _create(users)
    original = users._hash
    reset = []

    async def reset_meanwhile(password):
        if password == "another good secret":
            monkeypatch.setattr(users, "_hash", original)
            reset.append((await users.reset_password(user.user_id))[1])
        return await original(password)

    monkeypatch.setattr(users, "_hash", reset_meanwhile)
    with pytest.raises(ConflictError):
        await users.change_password(user.user_id, PASSWORD, "another good secret")
    assert (await users.authenticate("emp@acme.example", reset[0])).must_change_password == 1


async def test_a_password_reset_revokes_api_keys(accounts):
    users, _ = accounts
    admin = await _create(users, "admin@acme.example", role=Role.HR_ADMIN)
    _, key = await users.create_api_key(admin.user_id)
    await users.reset_password(admin.user_id)
    with pytest.raises(AuthenticationError):
        await users.api_key_user(key)


async def test_an_unusable_default_admin_does_not_count_as_the_last_administrator():
    db = await SqliteDatabase.open(":memory:")
    development, deployed = UserService(db, dev_logins=True), UserService(db)
    await development.setup()
    await development.ensure_dev_admin()
    real = await _create(deployed, "admin@acme.example", role=Role.HR_ADMIN)
    with pytest.raises(ConflictError):
        await deployed.update(real.user_id, actor_id="someone", active=False)
    await db.aclose()


async def test_a_company_token_without_a_verified_address_is_refused(rsa_key):
    verifier = _verifier(rsa_key)
    for claims in ({"email_verified": None}, {"email_verified": "false"}, {"email": "admin"}):
        with pytest.raises(AuthenticationError):
            await verifier.email(_company_token(rsa_key, **claims))


async def test_a_company_identity_cannot_reach_the_default_admin_when_deployed(rsa_key, make_settings):
    container = AppContainer(make_settings(app_env="test"))
    identity = await container.identity()
    developer = UserService((await container.memory()).database, dev_logins=True)
    await developer.ensure_dev_admin()
    identity.users = UserService((await container.memory()).database)
    identity.oidc = _verifier(rsa_key)
    identity.oidc.email = _always("admin")
    token = _company_token(rsa_key)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )
    with pytest.raises(AuthenticationError):
        await authenticate(request, container)
    await container.shutdown()


def _always(value):
    async def answer(_):
        return value

    return answer


def _key_id(kid):
    return jwt.encode({}, SECRET, headers={"kid": kid})


def test_unknown_key_ids_download_the_providers_keys_rarely_and_never_block_known_ones():
    published = [SimpleNamespace(key_id="real", key="KEY")]
    cache, downloads, now = [], [], [0.0]

    def refresh():
        downloads.append(now[0])
        cache[:] = published

    key_for = throttled_lookup(lambda: cache, refresh, clock=lambda: now[0])
    assert key_for(_key_id("real")) == "KEY"
    for second in range(0, 120, 10):  # junk keeps arriving
        now[0] = float(second)
        with pytest.raises(jwt.PyJWTError):
            key_for(_key_id("junk"))
        assert key_for(_key_id("real")) == "KEY"
    assert len(downloads) <= 5


def test_the_sign_in_limiter_is_bounded(monkeypatch):
    monkeypatch.setattr("hr_assistant.auth.identity.MAX_TRACKED_CLIENTS", 3)
    limiter = LoginLimiter(5)
    for number in range(20):
        limiter.check(f"client-{number}")
    assert len(limiter._seen) <= 3


async def test_withdrawing_a_scheduled_version_keeps_the_current_policy(library):
    repository, ingestion, tmp_path = library
    first = await ingestion.ingest(tmp_path / "everyone.txt")
    doc_id = first.metadata.doc_id
    later = tmp_path / "later.txt"
    later.write_text("Leave policy text from next month.", encoding="utf-8")
    start = utc_today() + timedelta(days=30)
    await ingestion.ingest(later, doc_id=doc_id, status="published", effective_from=start)

    await ingestion.archive(doc_id, 2)

    rows = {row["version"]: row for row in await repository.document_versions(doc_id)}
    assert rows[1]["status"] == "published" and not rows[1]["effective_to"]


async def test_a_version_withdrawn_during_its_approval_is_not_published(library):
    repository, ingestion, tmp_path = library
    draft = tmp_path / "draft.txt"
    draft.write_text("A draft policy.", encoding="utf-8")
    result = await ingestion.ingest(draft)
    await ingestion.archive(result.metadata.doc_id, 1)
    with pytest.raises(WithdrawnVersionError):
        await ingestion.publish_approved(result.metadata.doc_id, 1)
    [row] = await repository.document_versions(result.metadata.doc_id)
    assert row["status"] == "archived"


def test_a_rejected_version_is_not_the_base_and_widening_is_seen():
    rows = [
        {"version": 1, "status": "published", "audience": {"country": ["MY"]}},
        {"version": 2, "status": "archived", "audience": {"country": ["*"]}},
    ]
    assert base_version(rows, "")["version"] == 1
    assert widened({"country": ["*"]}, {"country": ["MY"]}) == ["country"]
    assert widened({"country": ["MY"]}, {"country": ["MY", "SG"]}) == []


async def test_simultaneous_correct_sign_ins_do_not_lock_the_account(accounts):
    users, _ = accounts
    await _create(users)
    results = await asyncio.gather(*(users.authenticate("emp@acme.example", PASSWORD) for _ in range(12)))
    assert len(results) == 12


async def test_someone_elses_lock_does_not_end_the_owners_session(accounts):
    users, _ = accounts
    user = await _create(users)
    for _ in range(LOCK_AFTER_FAILURES):
        with pytest.raises(AuthenticationError):
            await users.authenticate("emp@acme.example", "wrong password here")
    with pytest.raises(InvalidRequestError) as caught:
        await users.change_password(user.user_id, PASSWORD, "another good secret")
    assert "Try again" in caught.value.public_message
    assert (await users.session_user(user.user_id, user.token_version)).user_id == user.user_id


# ---- scheduled policy versions: a policy is searchable on every day ---------------------------------
async def _scheduled(library, offsets):
    """Version 1 current; versions 2.. published to start ``offsets`` days from now, in that order."""
    repository, ingestion, tmp_path = library
    doc_id = (await ingestion.ingest(tmp_path / "everyone.txt")).metadata.doc_id
    for offset in offsets:
        path = tmp_path / f"later-{offset}.txt"
        path.write_text(f"Leave policy text from day {offset}.", encoding="utf-8")
        await ingestion.ingest(
            path, doc_id=doc_id, status="published", effective_from=utc_today() + timedelta(days=offset)
        )
    return repository, ingestion, doc_id, tmp_path


async def _in_force(repository, doc_id, day):
    when = utc_today() + timedelta(days=day)
    return [
        row["version"]
        for row in await repository.schedule(doc_id)
        if row["status"] == "published"
        and date.fromisoformat(row["effective_from"][:10]) <= when
        and (not row["effective_to"] or date.fromisoformat(row["effective_to"][:10]) >= when)
    ]


@pytest.mark.parametrize(
    ("offsets", "withdrawn", "timeline"),
    [
        ([30, 60, 90], [4], {0: [1], 29: [1], 30: [2], 60: [3], 200: [3]}),
        ([30, 60, 90], [2], {0: [1], 59: [1], 60: [3], 90: [4]}),
        ([30, 60, 90], [3], {29: [1], 30: [2], 89: [2], 90: [4]}),
        ([60, 30], [], {29: [1], 30: [3], 59: [3], 60: [2], 200: [2]}),  # published out of order
        ([60, 30], [2, 3], {0: [1], 30: [1], 60: [1], 200: [1]}),
    ],
)
async def test_exactly_one_version_is_in_force_on_every_day(library, offsets, withdrawn, timeline):
    repository, ingestion, doc_id, _ = await _scheduled(library, offsets)
    for version in withdrawn:
        await ingestion.archive(doc_id, version)
    for day, versions in timeline.items():
        assert await _in_force(repository, doc_id, day) == versions, day


async def test_rejecting_a_future_draft_leaves_the_schedule_alone(library):
    repository, ingestion, doc_id, tmp_path = await _scheduled(library, [30, 60])
    draft = tmp_path / "draft.txt"
    draft.write_text("A draft for later.", encoding="utf-8")
    await ingestion.ingest(draft, doc_id=doc_id, effective_from=utc_today() + timedelta(days=45))
    await ingestion.archive(doc_id, 4)
    for day, versions in {29: [1], 45: [2], 60: [3], 200: [3]}.items():
        assert await _in_force(repository, doc_id, day) == versions, day


async def test_a_versions_own_end_date_survives_rescheduling(library):
    repository, ingestion, tmp_path = library
    path = tmp_path / "temporary.txt"
    path.write_text("A temporary policy.", encoding="utf-8")
    end = utc_today() + timedelta(days=100)
    doc_id = (await ingestion.ingest(path, status="published", effective_to=end)).metadata.doc_id
    later = tmp_path / "next.txt"
    later.write_text("The next policy.", encoding="utf-8")
    await ingestion.ingest(
        later, doc_id=doc_id, status="published", effective_from=utc_today() + timedelta(days=10)
    )
    await ingestion.archive(doc_id, 2)
    assert await _in_force(repository, doc_id, 100) == [1]
    assert await _in_force(repository, doc_id, 101) == []


@pytest.mark.parametrize(
    ("offsets", "file", "version", "timeline"),
    [
        ([30], "everyone.txt", 1, {0: [1], 29: [1], 30: [2], 200: [2]}),
        ([30, 60], "everyone.txt", 1, {29: [1], 30: [2], 60: [3], 200: [3]}),
    ],
)
async def test_publishing_the_current_file_again_keeps_the_schedule(
    library, offsets, file, version, timeline
):
    repository, ingestion, doc_id, tmp_path = await _scheduled(library, offsets)
    again = await ingestion.ingest(tmp_path / file, doc_id=doc_id, status="published")
    assert again.metadata.version == version
    for day, versions in timeline.items():
        assert await _in_force(repository, doc_id, day) == versions, day


async def test_approving_a_withdrawn_version_again_gives_it_its_own_end(library):
    repository, ingestion, doc_id, _ = await _scheduled(library, [30, 60])
    await ingestion.archive(doc_id, 2)  # it had been given an end before version 3
    await ingestion.archive(doc_id, 3)
    [row] = [r for r in await repository.schedule(doc_id) if r["version"] == 2]
    assert not row["effective_to"]
    await ingestion.publish(doc_id, 2)
    for day, versions in {0: [1], 29: [1], 30: [2], 200: [2]}.items():
        assert await _in_force(repository, doc_id, day) == versions, day


async def test_a_half_finished_withdrawal_is_completed_by_retrying(library, monkeypatch):
    repository, ingestion, doc_id, _ = await _scheduled(library, [30])
    original = repository.schedule

    async def broken(_):
        monkeypatch.setattr(repository, "schedule", original)
        raise ConnectionError("down")

    monkeypatch.setattr(repository, "schedule", broken)
    with pytest.raises(ConnectionError):
        await ingestion.archive(doc_id, 2)
    await ingestion.archive(doc_id, 2)
    for day in (0, 30, 200):
        assert await _in_force(repository, doc_id, day) == [1], day


async def test_a_retried_approval_of_a_backdated_version_still_replaces_the_current_one(library, monkeypatch):
    repository, ingestion, tmp_path = library
    doc_id = (await ingestion.ingest(tmp_path / "everyone.txt")).metadata.doc_id
    older = tmp_path / "backdated.txt"
    older.write_text("A corrected policy, effective from last month.", encoding="utf-8")
    await ingestion.ingest(older, doc_id=doc_id, effective_from=utc_today() - timedelta(days=30))
    original = repository.remove_document_version

    async def broken(*args):
        monkeypatch.setattr(repository, "remove_document_version", original)
        raise ConnectionError("down")

    monkeypatch.setattr(repository, "remove_document_version", broken)
    with pytest.raises(ConnectionError):
        await ingestion.publish_approved(doc_id, 2)
    await ingestion.publish_approved(doc_id, 2)
    assert await _in_force(repository, doc_id, 0) == [2]
