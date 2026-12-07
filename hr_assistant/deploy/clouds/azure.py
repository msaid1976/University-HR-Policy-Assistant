"""Azure: Container Apps revisions, ACR, Key Vault and PostgreSQL."""

from __future__ import annotations

import hashlib
from typing import Any

from hr_assistant.deploy.clouds.base import (
    HISTORY,
    JOB_TIMEOUT_SECONDS,
    POLL_SECONDS,
    RESTORE_SUFFIX,
    STATE_NAME,
    Cloud,
)
from hr_assistant.deploy.runner import DeployError, secret_file


class Azure(Cloud):
    no_history_marks = ("SecretNotFound",)
    no_image_marks = ("is not found", "NAME_UNKNOWN", "MANIFEST_UNKNOWN")
    key = "azure"
    tools = ("terraform", "az", "docker")

    def check_login(self) -> None:
        self.runner.run(["az", "account", "show", "--output", "table"])

    def _subscription(self) -> list[str]:
        return ["--subscription", self.setting("subscription_id")]

    def bootstrap_state(self) -> str:
        location = self.setting("location", "southeastasia")
        digest = hashlib.sha256(self.setting("subscription_id").encode()).hexdigest()[:14]
        account, group = f"hrtfstate{digest}", f"rg-{STATE_NAME}"
        self.runner.run(
            [
                "az",
                "group",
                "create",
                "--name",
                group,
                "--location",
                location,
                "--output",
                "none",
                *self._subscription(),
            ]
        )
        self.runner.run(
            [
                "az",
                "storage",
                "account",
                "create",
                "--name",
                account,
                "--resource-group",
                group,
                "--location",
                location,
                "--sku",
                "Standard_ZRS",
                "--min-tls-version",
                "TLS1_2",
                "--allow-blob-public-access",
                "false",
                "--output",
                "none",
                *self._subscription(),
            ]
        )
        me = self.runner.run(
            ["az", "ad", "signed-in-user", "show", "--query", "id", "--output", "tsv"], capture=True
        ).strip()
        scope = (
            f"/subscriptions/{self.setting('subscription_id')}/resourceGroups/{group}"
            f"/providers/Microsoft.Storage/storageAccounts/{account}"
        )
        self.runner.run(
            [
                "az",
                "role",
                "assignment",
                "create",
                "--assignee",
                me or "OBJECT-ID",
                "--role",
                "Storage Blob Data Contributor",
                "--scope",
                scope,
                "--output",
                "none",
            ]
        )
        self.runner.run(
            [
                "az",
                "storage",
                "container",
                "create",
                "--name",
                "tfstate",
                "--account-name",
                account,
                "--auth-mode",
                "login",
                "--output",
                "none",
                *self._subscription(),
            ]
        )
        self.runner.run(
            [
                "az",
                "storage",
                "account",
                "blob-service-properties",
                "update",
                "--account-name",
                account,
                "--resource-group",
                group,
                "--enable-versioning",
                "true",
                "--output",
                "none",
                *self._subscription(),
            ]
        )
        return (
            f'resource_group_name  = "{group}"\nstorage_account_name = "{account}"\n'
            'container_name       = "tfstate"\nkey                  = "hr-assistant.tfstate"\n'
            "use_azuread_auth     = true\n"
        )

    def put_secret(self, outputs, name, value):
        with secret_file(value) as path:
            self.runner.run(
                [
                    "az",
                    "keyvault",
                    "secret",
                    "set",
                    "--vault-name",
                    outputs["key_vault"],
                    "--name",
                    name.lower().replace("_", "-"),
                    "--file",
                    path,
                    "--encoding",
                    "utf-8",
                    "--output",
                    "none",
                    *self._subscription(),
                ]
            )

    def registry_login(self, outputs):
        self.runner.run(["az", "acr", "login", "--name", outputs["registry_name"], *self._subscription()])

    def _app(self, outputs) -> list[str]:
        return [
            "--name",
            outputs["service"],
            "--resource-group",
            outputs["resource_group"],
            *self._subscription(),
        ]

    def _revisions(self, outputs) -> list[dict[str, Any]]:
        rows = (
            self.json(
                ["az", "containerapp", "revision", "list", "--all", "--output", "json", *self._app(outputs)]
            )
            or []
        )
        return sorted(rows, key=lambda row: row["properties"]["createdTime"], reverse=True)

    @staticmethod
    def _serving(revisions: list[dict[str, Any]]) -> str:
        live = [r for r in revisions if r["properties"].get("trafficWeight", 0) > 0]
        if live:
            return max(live, key=lambda r: r["properties"]["trafficWeight"])["name"]
        return revisions[0]["name"] if revisions else ""

    def _route(self, outputs, revision: str) -> None:
        self.runner.run(
            [
                "az",
                "containerapp",
                "ingress",
                "traffic",
                "set",
                "--revision-weight",
                f"{revision}=100",
                "--output",
                "none",
                *self._app(outputs),
            ]
        )

    def read_history(self, outputs):
        return self.runner.run(
            [
                "az",
                "keyvault",
                "secret",
                "show",
                "--vault-name",
                outputs["key_vault"],
                "--name",
                HISTORY.lower().replace("_", "-"),
                "--query",
                "value",
                "--output",
                "tsv",
                *self._subscription(),
            ],
            capture=True,
        ).strip()

    def image_query(self, image):
        repository, _, tag = image.rpartition(":")
        registry, _, name = repository.partition("/")
        return [
            "az",
            "acr",
            "repository",
            "show-tags",
            "--name",
            registry.split(".")[0],
            "--repository",
            name,
            "--query",
            f"[?@=='{tag}']",
            "--output",
            "tsv",
            *self._subscription(),
        ]

    def current_image(self, outputs):
        return self.runner.run(
            [
                "az",
                "containerapp",
                "show",
                "--query",
                "properties.template.containers[0].image",
                "--output",
                "tsv",
                *self._app(outputs),
            ],
            capture=True,
        ).strip()

    @staticmethod
    def _revision_image(revisions: list[dict[str, Any]], name: str) -> str:
        for row in revisions:
            if row["name"] == name:
                containers = row["properties"].get("template", {}).get("containers") or [{}]
                return containers[0].get("image", "")
        return ""

    def _revision(self, outputs, action: str, revision: str) -> None:
        self.runner.run(
            [
                "az",
                "containerapp",
                "revision",
                action,
                "--revision",
                revision,
                "--output",
                "none",
                *self._app(outputs),
            ]
        )

    def _update_jobs(self, outputs, image: str) -> None:
        for job in ("admin", "retention"):
            self.runner.run(
                [
                    "az",
                    "containerapp",
                    "job",
                    "update",
                    "--name",
                    f"{job}-{outputs['service']}"[:32],
                    "--resource-group",
                    outputs["resource_group"],
                    "--image",
                    image,
                    "--output",
                    "none",
                    *self._subscription(),
                ]
            )

    def release(self, outputs, image):
        revisions = self._revisions(outputs)
        previous = self._serving(revisions)
        previous_image = self._revision_image(revisions, previous)
        if previous:  # pin it: a new revision must not take traffic by itself
            self._route(outputs, previous)
        # Unique every time: Container Apps never reuses a revision name.
        suffix = "r" + hashlib.sha256(f"{image}-{self.clock()}".encode()).hexdigest()[:8]
        self.runner.run(
            [
                "az",
                "containerapp",
                "update",
                "--image",
                image,
                "--revision-suffix",
                suffix,
                "--output",
                "none",
                *self._app(outputs),
            ]
        )
        revision = f"{outputs['service']}--{suffix}"
        try:
            host = self.runner.run(
                [
                    "az",
                    "containerapp",
                    "revision",
                    "show",
                    "--revision",
                    revision,
                    "--query",
                    "properties.fqdn",
                    "--output",
                    "tsv",
                    *self._app(outputs),
                ],
                capture=True,
            ).strip()
            self.smoke(f"https://{host or 'candidate.invalid'}", candidate=True)  # a failure leaves traffic
            self._route(outputs, revision)
            if previous:
                self._verify_public(outputs, lambda: self._route(outputs, previous))
            else:
                self.smoke(outputs["app_url"])
        except DeployError:
            self._revision(outputs, "deactivate", revision)  # active revisions run, and cost
            raise
        self._update_jobs(outputs, image)
        self.record(outputs, (previous, previous_image), (revision, image))
        for row in revisions:  # everything older stops; rollback reactivates what it needs
            if row["properties"].get("active", True) and row["name"] != revision:
                self._revision(outputs, "deactivate", row["name"])

    def rollback(self, outputs):
        current = self._serving(self._revisions(outputs))
        target, remaining = self.rollback_target(outputs, current)
        self._revision(outputs, "activate", target["release"])
        self._route(outputs, target["release"])
        self._verify_public(outputs, lambda: self._route(outputs, current))
        self._update_jobs(outputs, target["image"])
        self.save_history(outputs, remaining)
        if current:
            self._revision(outputs, "deactivate", current)

    def create_admin(self, outputs):
        job = [
            "--name",
            outputs["admin_job"],
            "--resource-group",
            outputs["resource_group"],
            *self._subscription(),
        ]
        execution = self.runner.run(
            ["az", "containerapp", "job", "start", "--query", "name", "--output", "tsv", *job], capture=True
        ).strip()
        if self.runner.dry_run:
            return
        deadline = self.clock() + JOB_TIMEOUT_SECONDS
        while True:
            state = self.runner.run(
                [
                    "az",
                    "containerapp",
                    "job",
                    "execution",
                    "show",
                    "--job-execution-name",
                    execution,
                    "--query",
                    "properties.status",
                    "--output",
                    "tsv",
                    *job,
                ],
                capture=True,
            ).strip()
            if state == "Succeeded":
                return
            if state in ("Failed", "Stopped", "Degraded") or self.clock() > deadline:
                raise DeployError(
                    f"the administrator job did not succeed ({state or 'unknown'}); see its log"
                )
            self.sleep(POLL_SECONDS)

    def status(self, outputs):
        self.runner.run(["az", "containerapp", "revision", "list", "--output", "table", *self._app(outputs)])

    def restore_test(self, outputs):
        source = outputs["database_server"]
        target = f"{source[:50]}-{RESTORE_SUFFIX}"
        group = ["--resource-group", outputs["resource_group"], *self._subscription()]
        try:
            self.runner.run(
                [
                    "az",
                    "postgres",
                    "flexible-server",
                    "restore",
                    "--name",
                    target,
                    "--source-server",
                    source,
                    "--output",
                    "table",
                    *group,
                ]
            )
            self.runner.echo(f"Restore succeeded: {target} was created.")
        finally:
            delete = ["az", "postgres", "flexible-server", "delete", "--name", target, "--yes", *group]
            self.cleanup(target, delete)
