"""AWS: ECS Fargate blue/green, ECR, Secrets Manager and RDS."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from hr_assistant.deploy.clouds.base import (
    CLOCK_SKEW_SECONDS,
    DEPLOYMENT_TIMEOUT_SECONDS,
    HISTORY,
    POLL_SECONDS,
    RESTORE_SUFFIX,
    STATE_NAME,
    Cloud,
)
from hr_assistant.deploy.runner import DeployError, secret_file


class Aws(Cloud):
    no_history_marks = ("ResourceNotFoundException",)  # the secret has no value yet
    no_image_marks = ("ImageNotFoundException",)
    key = "aws"
    tools = ("terraform", "aws", "docker")

    def _region(self) -> list[str]:
        return ["--region", self.setting("region", "ap-southeast-1")]

    def check_login(self) -> None:
        self.runner.run(["aws", "sts", "get-caller-identity", "--output", "table"])

    def bootstrap_state(self) -> str:
        region = self.setting("region", "ap-southeast-1")
        account = self.runner.run(
            ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"], capture=True
        ).strip()
        bucket = f"{STATE_NAME}-{account or 'ACCOUNT'}-{region}"
        create = ["aws", "s3api", "create-bucket", "--bucket", bucket, "--region", region]
        if region != "us-east-1":
            create += ["--create-bucket-configuration", f"LocationConstraint={region}"]
        try:
            self.runner.run(create, capture=True)
        except DeployError as exc:
            if "BucketAlreadyOwnedByYou" not in str(exc):
                raise
        self.runner.run(
            [
                "aws",
                "s3api",
                "put-bucket-versioning",
                "--bucket",
                bucket,
                "--versioning-configuration",
                "Status=Enabled",
                "--region",
                region,
            ]
        )
        self.runner.run(
            [
                "aws",
                "s3api",
                "put-public-access-block",
                "--bucket",
                bucket,
                "--region",
                region,
                "--public-access-block-configuration",
                "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true",
            ]
        )
        return (
            f'bucket       = "{bucket}"\nkey          = "hr-assistant/aws.tfstate"\n'
            f'region       = "{region}"\nencrypt      = true\nuse_lockfile = true\n'
        )

    def put_secret(self, outputs, name, value):
        with secret_file(value) as path:
            self.runner.run(
                [
                    "aws",
                    "secretsmanager",
                    "put-secret-value",
                    "--secret-id",
                    f"{outputs['secret_prefix']}/{name}",
                    "--secret-string",
                    f"file://{path}",
                    "--output",
                    "text",
                    "--query",
                    "Name",
                    *self._region(),
                ]
            )

    def registry_login(self, outputs):
        host = outputs["image_repository"].split("/")[0]
        password = self.runner.run(["aws", "ecr", "get-login-password", *self._region()], capture=True)
        self.runner.run(["docker", "login", "--username", "AWS", "--password-stdin", host], stdin=password)

    def _service(self, outputs) -> dict[str, Any]:
        data = self.json(
            [
                "aws",
                "ecs",
                "describe-services",
                "--cluster",
                outputs["cluster"],
                "--services",
                outputs["service"],
                "--output",
                "json",
                *self._region(),
            ]
        )
        return (data or {}).get("services", [{}])[0]

    def _register(self, family: str, image: str) -> str:
        """A new revision of ``family`` (as Terraform last defined it) with ``image``."""
        data = self.json(
            [
                "aws",
                "ecs",
                "describe-task-definition",
                "--task-definition",
                family,
                "--output",
                "json",
                *self._region(),
            ]
        )
        definition = (data or {}).get("taskDefinition", {"containerDefinitions": [{}]})
        for container in definition["containerDefinitions"]:
            container["image"] = image
        keep = (
            "family",
            "taskRoleArn",
            "executionRoleArn",
            "networkMode",
            "containerDefinitions",
            "volumes",
            "requiresCompatibilities",
            "cpu",
            "memory",
            "runtimePlatform",
        )
        body = {name: definition[name] for name in keep if definition.get(name)}
        with secret_file(json.dumps(body)) as path:
            return self.runner.run(
                [
                    "aws",
                    "ecs",
                    "register-task-definition",
                    "--cli-input-json",
                    f"file://{path}",
                    "--query",
                    "taskDefinition.taskDefinitionArn",
                    "--output",
                    "text",
                    *self._region(),
                ],
                capture=True,
            ).strip()

    def read_history(self, outputs):
        return self.runner.run(
            [
                "aws",
                "secretsmanager",
                "get-secret-value",
                "--secret-id",
                f"{outputs['secret_prefix']}/{HISTORY}",
                "--query",
                "SecretString",
                "--output",
                "text",
                *self._region(),
            ],
            capture=True,
        ).strip()

    def image_query(self, image):
        repository, _, tag = image.rpartition(":")
        return [
            "aws",
            "ecr",
            "describe-images",
            "--repository-name",
            repository.split("/", 1)[1],
            "--image-ids",
            f"imageTag={tag}",
            "--query",
            "imageDetails[0].imageDigest",
            "--output",
            "text",
            *self._region(),
        ]

    def _image_of(self, task_definition: str) -> str:
        data = self.json(
            [
                "aws",
                "ecs",
                "describe-task-definition",
                "--task-definition",
                task_definition or "none",
                "--output",
                "json",
                *self._region(),
            ]
        )
        containers = (data or {}).get("taskDefinition", {}).get("containerDefinitions") or [{}]
        return containers[0].get("image", "")

    def current_image(self, outputs):
        return self._image_of(self._service(outputs).get("taskDefinition", ""))

    def _usable(self, task_definition: str) -> bool:
        data = self.json(
            [
                "aws",
                "ecs",
                "describe-task-definition",
                "--task-definition",
                task_definition,
                "--output",
                "json",
                *self._region(),
            ]
        )
        return (data or {}).get("taskDefinition", {}).get("status", "ACTIVE") == "ACTIVE"

    def _deployments(self, outputs, since: float) -> list[dict[str, Any]]:
        """Deployments created after ``since``: the listing is short and not paged by the CLI."""
        after = datetime.fromtimestamp(since, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = self.json(
            [
                "aws",
                "ecs",
                "list-service-deployments",
                "--cluster",
                outputs["cluster"],
                "--service",
                outputs["service"],
                "--created-at",
                f"after={after}",
                "--output",
                "json",
                *self._region(),
            ]
        )
        return sorted((data or {}).get("serviceDeployments", []), key=lambda d: str(d.get("createdAt", "")))

    def _switch(self, outputs, task_definition: str) -> None:
        """Deploy a task definition and follow that deployment to its end. A blue/green release
        bakes for several minutes, longer than "aws ecs wait services-stable" allows."""
        since = self.clock() - CLOCK_SKEW_SECONDS
        before = {item["serviceDeploymentArn"] for item in self._deployments(outputs, since)}
        self.runner.run(
            [
                "aws",
                "ecs",
                "update-service",
                "--cluster",
                outputs["cluster"],
                "--service",
                outputs["service"],
                "--task-definition",
                task_definition,
                "--query",
                "service.serviceName",
                "--output",
                "text",
                *self._region(),
            ]
        )
        if self.runner.dry_run:
            return
        deadline = self.clock() + DEPLOYMENT_TIMEOUT_SECONDS
        while True:
            new = [d for d in self._deployments(outputs, since) if d["serviceDeploymentArn"] not in before]
            status = new[-1].get("status", "") if new else ""
            if status == "SUCCESSFUL":
                return
            if status in ("STOPPED", "ROLLBACK_SUCCESSFUL", "ROLLBACK_FAILED"):
                raise DeployError(f"ECS did not complete the release (deployment {status})")
            if self.clock() > deadline:
                raise DeployError(
                    f"the deployment is still {status or 'not visible'}: check it in the ECS console"
                )
            self.sleep(POLL_SECONDS)

    def release(self, outputs, image):
        # The last release that passed, if one is recorded: after ECS rolls a failure back, the
        # service entry is not a reliable "previous".
        good = self.history(outputs)
        previous = good[-1]["release"] if good else self._service(outputs).get("taskDefinition", "")
        previous_image = good[-1]["image"] if good else (self._image_of(previous) if previous else "")
        family = outputs["service"]
        new = self._register(family, image)
        self._switch(outputs, new)
        self._verify_public(outputs, lambda: self._switch(outputs, previous))
        # Only now: the daily retention job runs the newest revision of its family.
        self._register_jobs(family, image)
        self.record(outputs, (previous, previous_image), (new, image))

    def _register_jobs(self, family: str, image: str) -> None:
        for job in (f"{family}-admin", f"{family}-retention"):
            self._register(job, image)

    def rollback(self, outputs):
        current = self._service(outputs).get("taskDefinition", "")
        target, remaining = self.rollback_target(outputs, current)
        if not self._usable(target["release"]):  # Terraform has deregistered it since
            target = {**target, "release": self._register(outputs["service"], target["image"])}
            remaining = [*remaining[:-1], target]
        self._switch(outputs, target["release"])
        self._verify_public(outputs, lambda: self._switch(outputs, current))
        self._register_jobs(outputs["service"], target["image"])
        self.save_history(outputs, remaining)

    def create_admin(self, outputs):
        network = (
            f"awsvpcConfiguration={{subnets=[{','.join(outputs['task_subnets'])}],"
            f"securityGroups=[{outputs['task_security_group']}],assignPublicIp=DISABLED}}"
        )
        task = self.runner.run(
            [
                "aws",
                "ecs",
                "run-task",
                "--cluster",
                outputs["cluster"],
                "--task-definition",
                outputs["admin_task"],
                "--launch-type",
                "FARGATE",
                "--network-configuration",
                network,
                "--query",
                "tasks[0].taskArn",
                "--output",
                "text",
                *self._region(),
            ],
            capture=True,
        ).strip()
        wait = ["aws", "ecs", "wait", "tasks-stopped", "--cluster", outputs["cluster"], "--tasks", task]
        self.runner.run([*wait, *self._region()])
        code = self.runner.run(
            [
                "aws",
                "ecs",
                "describe-tasks",
                "--cluster",
                outputs["cluster"],
                "--tasks",
                task,
                "--query",
                "tasks[0].containers[0].exitCode",
                "--output",
                "text",
                *self._region(),
            ],
            capture=True,
        ).strip()
        if not self.runner.dry_run and code != "0":
            raise DeployError(f"the administrator job failed (exit {code}); see its CloudWatch log")

    def status(self, outputs):
        self.runner.run(
            [
                "aws",
                "ecs",
                "describe-services",
                "--cluster",
                outputs["cluster"],
                "--services",
                outputs["service"],
                "--query",
                "services[0].{running:runningCount,desired:desiredCount,release:taskDefinition}",
                "--output",
                "table",
                *self._region(),
            ]
        )

    def restore_test(self, outputs):
        source = outputs["database_identifier"]
        target = f"{source}-{RESTORE_SUFFIX}"
        self.runner.run(
            [
                "aws",
                "rds",
                "restore-db-instance-to-point-in-time",
                "--source-db-instance-identifier",
                source,
                "--target-db-instance-identifier",
                target,
                "--use-latest-restorable-time",
                "--db-subnet-group-name",
                outputs["database_subnet_group"],
                "--vpc-security-group-ids",
                outputs["database_security_group"],
                "--no-publicly-accessible",
                "--query",
                "DBInstance.DBInstanceStatus",
                "--output",
                "text",
                *self._region(),
            ]
        )
        try:
            self.runner.run(
                [
                    "aws",
                    "rds",
                    "wait",
                    "db-instance-available",
                    "--db-instance-identifier",
                    target,
                    *self._region(),
                ]
            )
            self.runner.echo(f"Restore succeeded: {target} is available.")
        finally:
            delete = [
                "aws",
                "rds",
                "delete-db-instance",
                "--db-instance-identifier",
                target,
                "--skip-final-snapshot",
                "--delete-automated-backups",
                "--query",
                "DBInstance.DBInstanceStatus",
                "--output",
                "text",
                *self._region(),
            ]
            self.cleanup(target, delete)
