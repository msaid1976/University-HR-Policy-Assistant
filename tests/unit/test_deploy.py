"""Stage 12: the deployment tool, with a recording runner. No cloud, no network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hr_assistant.deploy.cli import Deployment, main, read_secrets
from hr_assistant.deploy.runner import DeployError, Runner
from hr_assistant.deploy.smoke import smoke

SECRET = "s3cret-value-never-in-argv"


class Recorder(Runner):
    """Records commands; answers from ``replies`` by a fragment of the command line."""

    def __init__(self, replies=None):
        super().__init__(echo=lambda _: None)
        self.commands: list[str] = []
        self.stdin: list[str] = []
        self.files: list[str] = []
        self.environments: list[dict[str, str]] = []
        self.replies = replies or {}

    def run(self, args, *, capture=False, stdin=None, cwd=None, env=None):
        line = " ".join(args)
        self.commands.append(line)
        self.environments.append(dict(env or {}))
        if stdin:
            self.stdin.append(stdin)
        for argument in args:
            path = argument.removeprefix("file://")
            if "hr-deploy-" in path:
                self.files.append(Path(path).read_text(encoding="utf-8"))
        for fragment, reply in self.replies.items():
            if fragment in line:
                value = reply.pop(0) if isinstance(reply, list) else reply
                return value if isinstance(value, str) else json.dumps(value)
        return ""


OUTPUTS = {
    "image_repository": "registry.example/hr",
    "app_url": "https://hr.example",
    "external_secrets": ["JINA_API_KEY"],
    "secret_prefix": "hr-staging",
    "key_vault": "kv",
    "resource_group": "rg",
    "service": "hr-staging",
    "cluster": "hr-staging",
    "region": "r",
    "database_instance": "db",
}


def terraform_outputs(**changes):
    return {name: {"value": value} for name, value in (OUTPUTS | changes).items()}


def deployment(tmp_path, cloud, runner, environment="staging", **options):
    envs = tmp_path / "infra" / "terraform" / cloud / "envs"
    envs.mkdir(parents=True, exist_ok=True)
    (envs / f"{environment}.tfvars").write_text(
        'environment = "staging"\nsubscription_id = "sub"\nproject_id = "proj"\nregion = "r"\n',
        encoding="utf-8",
    )
    runner.replies.setdefault("output -json", terraform_outputs(environment=environment))
    options.setdefault("ask", lambda _: "y")
    options.setdefault("smoke", lambda *a, **k: None)
    options.setdefault("tag", "abc123")
    return Deployment(cloud, environment, runner=runner, root=tmp_path, **options)


def secrets_file(tmp_path, **values):
    values = {
        "JINA_API_KEY": SECRET,
        "BOOTSTRAP_ADMIN_EMAIL": "admin@acme.example",
        "BOOTSTRAP_ADMIN_PASSWORD": "a long first password",
    } | values
    path = tmp_path / "staging.secrets"
    path.write_text("\n".join(f"{k}={v}" for k, v in values.items()), encoding="utf-8")
    return path


@pytest.mark.parametrize("cloud", ["aws", "azure", "gcp"])
def test_secret_values_never_appear_in_a_command_line(tmp_path, cloud):
    runner = Recorder()
    deployment(tmp_path, cloud, runner, secrets_file=secrets_file(tmp_path)).secrets()
    assert not any(SECRET in line or "long first password" in line for line in runner.commands)
    assert SECRET in "".join(runner.files + runner.stdin)  # it was still delivered


@pytest.mark.parametrize(
    "values", [{"JINA_API_KEY": ""}, {"JINA_API_KEY": "replace-me"}, {"BOOTSTRAP_ADMIN_PASSWORD": "short"}]
)
def test_missing_or_placeholder_secrets_are_refused_without_showing_values(tmp_path, values):
    with pytest.raises(DeployError) as caught:
        read_secrets(secrets_file(tmp_path, **values), ["JINA_API_KEY", "BOOTSTRAP_ADMIN_PASSWORD"])
    assert SECRET not in str(caught.value) and "short" not in str(caught.value).replace("shorter", "")


@pytest.mark.parametrize(("answer", "environ"), [("y", {}), ("", {}), ("yes", {"DEPLOY_CONFIRM": "staging"})])
def test_production_changes_need_the_environment_typed(tmp_path, answer, environ):
    runner = Recorder()
    target = deployment(
        tmp_path, "aws", runner, "prod", ask=lambda _: answer, environ=environ, assume_yes=True
    )
    with pytest.raises(DeployError, match="not confirmed"):
        target.release()
    assert not any("update-service" in line for line in runner.commands)


def test_infrastructure_is_applied_exactly_as_planned(tmp_path):
    runner = Recorder()
    runner.replies["output -json"] = {}
    deployment(tmp_path, "gcp", runner).infra()
    plan, apply = [line for line in runner.commands if " plan " in line or " apply " in line]
    assert "-var=deploy_app=false" in plan and "-var-file=envs/staging.tfvars" in plan
    assert apply.endswith("apply -input=false staging.tfplan")


def test_infra_never_plans_away_a_running_service(tmp_path):
    runner = Recorder({})
    runner.replies["versions access"] = '[{"release": "r", "image": "registry.example/hr:live"}]'
    deployment(tmp_path, "gcp", runner, tag="").infra()
    assert any("-var=deploy_app=true" in line for line in runner.commands)


def test_destroying_production_needs_an_explicit_flag(tmp_path):
    runner = Recorder()
    with pytest.raises(DeployError, match="--allow-destroy-prod"):
        deployment(tmp_path, "aws", runner, "prod", ask=lambda _: "destroy prod").destroy()
    assert not any("destroy" in line for line in runner.commands)


def failing_public_check(url, *, candidate=False, **_):
    if not candidate:
        raise DeployError("smoke test failed")


def history(*releases):
    return json.dumps([{"release": name, "image": image} for name, image in releases])


def saved_histories(runner):
    """Every release history the tool wrote, oldest write first."""
    found = [body for body in runner.files + runner.stdin if body.startswith("[")]
    return [[item["release"] for item in json.loads(body)] for body in found]


def aws_replies(statuses=("SUCCESSFUL",), before="arn:task/hr-staging:1", recorded="[]"):
    """ECS: no deployment yet, then one new deployment per switch ending in ``statuses``."""
    listings, done = [], []
    for number, status in enumerate(statuses, start=1):
        listings.append({"serviceDeployments": list(done)})
        done.append({"serviceDeploymentArn": f"d{number}", "createdAt": str(number), "status": status})
        listings.append({"serviceDeployments": list(done)})
    return {
        "list-service-deployments": listings,
        "describe-services": {"services": [{"taskDefinition": before}]},
        "describe-task-definition": {
            "taskDefinition": {"family": "hr-staging", "containerDefinitions": [{"image": "old-image"}]}
        },
        "register-task-definition": "arn:task/hr-staging:2",
        "get-secret-value": recorded,
        "describe-images": "",
    }


def switches(runner):
    return [
        line.split("--task-definition ")[1].split()[0] for line in runner.commands if "update-service" in line
    ]


def registered(runner):
    return [json.loads(body)["family"] for body in runner.files if body.startswith("{")]


def test_an_aws_release_that_passes_is_recorded_and_the_jobs_follow(tmp_path):
    runner = Recorder(aws_replies())
    deployment(tmp_path, "aws", runner).release()
    assert switches(runner) == ["arn:task/hr-staging:2"]
    assert saved_histories(runner)[-1] == ["arn:task/hr-staging:1", "arn:task/hr-staging:2"]
    updates = next(i for i, line in enumerate(runner.commands) if "update-service" in line)
    jobs = [
        i
        for i, line in enumerate(runner.commands)
        if "describe-task-definition --task-definition hr-staging-" in line
    ]
    assert jobs and min(jobs) > updates  # job definitions change only after the release passed


def test_aws_restores_the_previous_release_when_the_public_checks_fail(tmp_path):
    runner = Recorder(aws_replies(("SUCCESSFUL", "SUCCESSFUL")))
    with pytest.raises(DeployError):
        deployment(tmp_path, "aws", runner, smoke=failing_public_check).release()
    assert switches(runner) == ["arn:task/hr-staging:2", "arn:task/hr-staging:1"]
    assert saved_histories(runner) == []
    assert not any("hr-staging-retention" in line for line in runner.commands)


@pytest.mark.parametrize("status", ["ROLLBACK_SUCCESSFUL", "STOPPED", "ROLLBACK_FAILED"])
def test_aws_notices_that_ecs_did_not_complete_the_release(tmp_path, status):
    runner = Recorder(aws_replies((status,)))
    with pytest.raises(DeployError, match="did not complete"):
        deployment(tmp_path, "aws", runner).release()
    assert saved_histories(runner) == []


def test_aws_waits_through_a_long_bake_and_gives_up_only_after_the_limit(tmp_path):
    replies = aws_replies(("IN_PROGRESS",))
    runner = Recorder(replies)
    target = deployment(tmp_path, "aws", runner)
    now = [0.0]
    target.cloud.clock = lambda: now[0]
    target.cloud.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    running = replies["list-service-deployments"][-1]
    replies["list-service-deployments"] = [replies["list-service-deployments"][0], *([running] * 200)]
    with pytest.raises(DeployError, match="still IN_PROGRESS"):
        target.release()
    assert now[0] > 40 * 60  # far beyond the ten minutes "aws ecs wait" would allow


def test_rollback_goes_to_the_last_good_release_not_the_newest_revision(tmp_path):
    good = history(("arn:task/hr-staging:3", "image-3"), ("arn:task/hr-staging:7", "image-7"))
    runner = Recorder(aws_replies(before="arn:task/hr-staging:7", recorded=good))
    deployment(tmp_path, "aws", runner).rollback()
    assert switches(runner) == ["arn:task/hr-staging:3"]  # 4-6 failed: never recorded
    assert saved_histories(runner)[-1] == ["arn:task/hr-staging:3"]
    assert any('"image": "image-3"' in body for body in runner.files)


@pytest.mark.parametrize("cloud", ["aws", "azure", "gcp"])
def test_rollback_without_an_earlier_good_release_is_refused(tmp_path, cloud):
    runner = Recorder(
        {
            "get-secret-value": "[]",
            "secret show": "[]",
            "versions access": "[]",
            "describe-services": {"services": [{}]},
            "revision list": "[]",
            "services describe": {},
        }
    )
    with pytest.raises(DeployError, match="no earlier release"):
        deployment(tmp_path, cloud, runner).rollback()


def azure_replies():
    return {
        "revision list": [
            [{"name": "hr--old", "properties": {"createdTime": "1", "trafficWeight": 100, "active": True}}]
        ],
        "revision show": "candidate.example",
        "secret show": "[]",
    }


def azure_routes(runner):
    return [
        line.split("--revision-weight ")[1].split()[0] for line in runner.commands if "traffic set" in line
    ]


def test_azure_gives_a_new_revision_no_traffic_until_it_passes(tmp_path):
    runner = Recorder(azure_replies())

    def failing_candidate(url, *, candidate=False, **_):
        assert url == "https://candidate.example" and candidate
        raise DeployError("not ready")

    with pytest.raises(DeployError):
        deployment(tmp_path, "azure", runner, smoke=failing_candidate).release()
    assert azure_routes(runner) == ["hr--old=100"]  # pinned, never moved to the candidate
    assert any("revision deactivate --revision hr-staging--r" in line for line in runner.commands)
    assert saved_histories(runner) == []


def test_azure_sends_traffic_back_when_the_public_checks_fail(tmp_path):
    runner = Recorder(azure_replies())
    with pytest.raises(DeployError):
        deployment(tmp_path, "azure", runner, smoke=failing_public_check).release()
    routes = azure_routes(runner)
    assert routes[1].startswith("hr-staging--r") and routes[2] == "hr--old=100"


def test_azure_never_reuses_a_revision_name_and_stops_old_revisions(tmp_path):
    names = []
    for moment in (1000.0, 2000.0):
        runner = Recorder(azure_replies())
        target = deployment(tmp_path, "azure", runner)
        target.cloud.clock = lambda moment=moment: moment
        target.release()
        names.append(azure_routes(runner)[-1])
        assert any("revision deactivate --revision hr--old" in line for line in runner.commands)
    assert names[0] != names[1]  # the same image, released twice


def test_gcp_releases_without_traffic_then_moves_it_and_removes_the_tag(tmp_path):
    before = {"status": {"traffic": [{"percent": 100, "revisionName": "hr-old"}]}}
    after = {
        "status": {"traffic": [{"tag": "candidate", "url": "https://c.example", "revisionName": "hr-new"}]}
    }
    runner = Recorder(
        {"services describe": [before, after], "versions access": "[]", "revisions describe": {}}
    )
    seen = []
    deployment(tmp_path, "gcp", runner, smoke=lambda url, **k: seen.append(url)).release()
    deploy = next(line for line in runner.commands if " run deploy " in line)
    assert "--no-traffic" in deploy and seen == ["https://c.example", "https://hr.example"]
    assert any("--to-revisions=hr-new=100" in line for line in runner.commands)
    assert any("--remove-tags=candidate" in line for line in runner.commands)
    assert saved_histories(runner)[-1] == ["hr-old", "hr-new"]


def test_a_failed_gcp_candidate_does_not_stay_warm(tmp_path):
    runner = Recorder({"services describe": {"status": {}}, "versions access": "[]"})

    def failing(url, **_):
        raise DeployError("not ready")

    with pytest.raises(DeployError):
        deployment(tmp_path, "gcp", runner, smoke=failing).release()
    assert any("--remove-tags=candidate" in line for line in runner.commands)


# ---- one environment can never act on the other ---------------------------------------------------
@pytest.mark.parametrize("command", ["secrets", "release", "rollback", "admin", "status", "build", "destroy"])
def test_state_of_another_environment_is_refused(tmp_path, command):
    runner = Recorder()
    runner.replies["output -json"] = terraform_outputs(environment="prod")
    target = deployment(
        tmp_path, "aws", runner, secrets_file=secrets_file(tmp_path), ask=lambda _: "destroy staging"
    )
    with pytest.raises(DeployError, match="belongs to 'prod'"):
        target.execute(command)
    changing = ("put-secret-value", "update-service", "run-task", " apply ", "docker push")
    assert not any(word in line for line in runner.commands for word in changing)


def test_every_terraform_command_is_pinned_to_its_environment(tmp_path):
    pins = []
    for environment in ("staging", "prod"):
        runner = Recorder()
        deployment(tmp_path, "aws", runner, environment).status()
        pairs = zip(runner.commands, runner.environments, strict=True)
        pins += [env for line, env in pairs if line.startswith("terraform")]
    assert [env["TF_WORKSPACE"] for env in pins] == ["staging", "prod"]
    assert pins[0]["TF_DATA_DIR"] != pins[1]["TF_DATA_DIR"]


def test_destroy_shows_the_plan_before_asking(tmp_path):
    runner = Recorder()
    asked = []

    def ask(question):
        asked.append(len(runner.commands))
        return "no"

    with pytest.raises(DeployError, match="not confirmed"):
        deployment(tmp_path, "gcp", runner, ask=ask).destroy()
    planned = next(i for i, line in enumerate(runner.commands) if " plan -destroy" in line)
    assert planned < asked[0] and not any(" apply " in line for line in runner.commands)


# ---- retries and images --------------------------------------------------------------------------
def test_a_rerun_keeps_an_image_already_in_the_registry(tmp_path):
    runner = Recorder({"images describe": "sha256:abc"})
    deployment(tmp_path, "gcp", runner).build()
    assert not any(line.startswith(("docker build", "docker push")) for line in runner.commands)


def test_uncommitted_changes_are_not_published_under_the_commit(tmp_path):
    runner = Recorder({"status --porcelain": " M app.py"})
    with pytest.raises(DeployError, match="uncommitted"):
        deployment(tmp_path, "aws", runner, tag="").build()


def test_infra_keeps_the_deployed_image_not_the_local_checkout(tmp_path):
    runner = Recorder({"versions access": history(("hr-3", "registry.example/hr:deployed"))})
    deployment(tmp_path, "gcp", runner, tag="").infra()
    plan = next(line for line in runner.commands if " plan " in line)
    assert "-var=image=registry.example/hr:deployed" in plan and "rev-parse" not in " ".join(runner.commands)


def test_an_image_that_was_never_pushed_cannot_be_planned(tmp_path):
    with pytest.raises(DeployError, match="not in the registry"):
        deployment(tmp_path, "gcp", Recorder()).app()


def test_the_first_administrator_password_is_checked_before_it_is_pushed(tmp_path):
    path = secrets_file(tmp_path, BOOTSTRAP_ADMIN_PASSWORD="the admin password 1")
    with pytest.raises(DeployError, match="email name"):
        read_secrets(path, ["BOOTSTRAP_ADMIN_EMAIL", "BOOTSTRAP_ADMIN_PASSWORD"])


def test_a_secrets_file_saved_by_notepad_is_read(tmp_path):
    path = tmp_path / "x.secrets"
    path.write_text("JINA_API_KEY=kunci-\u00e9\n", encoding="utf-8-sig")
    assert read_secrets(path, ["JINA_API_KEY"]) == {"JINA_API_KEY": "kunci-\u00e9"}


def test_example_settings_do_not_pass_the_check(tmp_path):
    target = deployment(tmp_path, "azure", Recorder())
    target.var_file.write_text('subscription_id = "00000000-0000-0000-0000-000000000000"\n', encoding="utf-8")
    with pytest.raises(DeployError, match="example values"):
        target.check()


def test_a_failed_restore_still_names_the_server_left_behind(tmp_path):
    shown = []

    class Failing(Recorder):
        def run(self, args, **options):
            if "delete" in args or "clone" in args:
                super().run(args, **options)
                raise DeployError("boom " + args[3])
            return super().run(args, **options)

    runner = Failing()
    runner.echo = shown.append
    with pytest.raises(DeployError, match="boom clone"):
        deployment(tmp_path, "gcp", runner).restore_test()
    assert any("may still exist" in line for line in shown)


@pytest.mark.parametrize("cloud", ["aws", "azure", "gcp"])
def test_a_dry_run_walks_the_whole_first_deployment(cloud, capsys):
    assert main([cloud, "staging", "up", "--dry-run", "--secrets-file", "x.secrets"], environ={}) == 0
    shown = capsys.readouterr().out
    assert "terraform" in shown and "docker push" in shown and "would be smoke tested" in shown


def test_promotion_pushes_the_tested_image_without_rebuilding(tmp_path):
    # (registry empty: nothing to keep)
    runner = Recorder()
    deployment(tmp_path, "gcp", runner, source="hr-assistant:abc123").promote()
    assert "docker tag hr-assistant:abc123 registry.example/hr:abc123" in runner.commands
    assert not any(line.startswith("docker build") for line in runner.commands)
    with pytest.raises(DeployError, match="--source"):
        deployment(tmp_path, "gcp", Recorder()).promote()


# ---- the smoke test itself --------------------------------------------------------------------
def answering(**changes):
    statuses = {
        "/api/ready": 200,
        "/api/health": 200,
        "/login": 200,
        "/api/chat": 401,
        "/api/auth/login": 401,
        "/docs": 404,
    } | changes

    def get(method, url, body=None):
        path = url.removeprefix("https://hr.example")
        return statuses[path], '{"status": "ready"}'

    return get


def test_a_healthy_closed_deployment_passes():
    smoke("https://hr.example", get=answering(), echo=lambda _: None)


@pytest.mark.parametrize("changes", [{"/api/chat": 200}, {"/api/auth/login": 200}, {"/docs": 200}])
def test_an_open_or_default_account_deployment_fails(changes):
    with pytest.raises(DeployError, match="smoke test failed"):
        smoke("https://hr.example", get=answering(**changes), echo=lambda _: None)


def test_a_deployment_that_never_becomes_ready_fails():
    with pytest.raises(DeployError, match="not ready"):
        smoke("https://hr.example", get=answering(**{"/api/ready": 503}), attempts=2, pause=0, echo=print)


def test_gcp_behind_a_load_balancer_releases_without_testing_the_private_address(tmp_path):
    before = {"status": {"traffic": [{"percent": 100, "revisionName": "hr-old"}]}}
    after = {
        "status": {"traffic": [{"tag": "candidate", "url": "https://c.example", "revisionName": "hr-new"}]}
    }
    runner = Recorder(
        {"services describe": [before, after], "versions access": "[]", "revisions describe": {}}
    )
    runner.replies["output -json"] = terraform_outputs(
        environment="staging", ingress="INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
    )
    seen = []
    deployment(tmp_path, "gcp", runner, smoke=lambda url, **k: seen.append(url)).release()
    assert seen == ["https://hr.example"]


def test_a_tag_that_cannot_be_removed_does_not_hide_why_the_release_failed(tmp_path):
    class Untaggable(Recorder):
        def run(self, args, **options):
            if "--remove-tags=candidate" in args:
                raise DeployError("untag refused")
            return super().run(args, **options)

    runner = Untaggable({"services describe": {"status": {}}, "versions access": "[]"})

    def failing(url, **_):
        raise DeployError("not ready")

    with pytest.raises(DeployError, match="not ready"):
        deployment(tmp_path, "gcp", runner, smoke=failing).release()


def test_aws_rolls_back_to_a_task_definition_terraform_has_deregistered(tmp_path):
    good = history(("arn:task/hr-staging:1", "image-1"), ("arn:task/hr-staging:7", "image-7"))
    replies = aws_replies(before="arn:task/hr-staging:7", recorded=good)
    replies["describe-task-definition"] = {
        "taskDefinition": {"family": "hr-staging", "status": "INACTIVE", "containerDefinitions": [{}]}
    }
    replies["register-task-definition"] = "arn:task/hr-staging:9"
    runner = Recorder(replies)
    deployment(tmp_path, "aws", runner).rollback()
    assert switches(runner) == ["arn:task/hr-staging:9"]
    assert saved_histories(runner)[-1] == ["arn:task/hr-staging:9"]


@pytest.mark.parametrize("cloud", ["aws", "azure", "gcp"])
def test_an_unrelated_not_found_error_never_empties_the_history(tmp_path, cloud):
    class Broken(Recorder):
        def run(self, args, **options):
            if "RELEASE" in " ".join(args).upper().replace("-", "_"):
                raise DeployError("The subscription or project was not found")
            return super().run(args, **options)

    target = deployment(tmp_path, cloud, Broken())
    with pytest.raises(DeployError, match="was not found"):
        target.cloud.history(dict(OUTPUTS))


def test_outputs_are_shown_for_the_chosen_environment(tmp_path):
    shown = []
    runner = Recorder()
    runner.echo = shown.append
    deployment(tmp_path, "aws", runner).execute("outputs")
    assert "app_url = https://hr.example" in shown
