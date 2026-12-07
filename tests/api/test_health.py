"""Liveness / readiness endpoints."""

from tests.conftest import failing_check, ok_check


async def test_health_is_ok_without_dependencies(api, make_settings):
    client, _, _ = await api(make_settings())
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "development"
    assert body["version"]


async def test_ready_200_when_required_checks_pass(api, runtime_settings):
    client, _, _ = await api(
        runtime_settings, checks={"qdrant": (ok_check, True), "gateway": (ok_check, True)}
    )
    response = await client.get("/api/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


async def test_ready_503_when_a_required_check_fails(api, runtime_settings):
    client, _, _ = await api(
        runtime_settings, checks={"qdrant": (failing_check, True), "gateway": (ok_check, True)}
    )
    response = await client.get("/api/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["dependencies"]["qdrant"]["ok"] is False
    assert "secret-internal-detail" not in response.text  # exception text never leaks


async def test_ready_stays_200_when_only_optional_check_fails(api, runtime_settings):
    client, _, _ = await api(
        runtime_settings, checks={"qdrant": (ok_check, True), "redis": (failing_check, False)}
    )
    response = await client.get("/api/ready")
    assert response.status_code == 200
    assert response.json()["dependencies"]["redis"]["ok"] is False


async def test_lifespan_shutdown_closes_container(make_settings):
    from hr_assistant.api.main import create_app
    from tests.conftest import FakeContainer

    container = FakeContainer(make_settings())
    app = create_app(container.settings, container, configure_observability=False)
    async with app.router.lifespan_context(app):
        assert container.started
    assert container.shutdown_called and not container.started
