"""Google Cloud: Cloud Run revisions, Artifact Registry and Cloud SQL."""

from __future__ import annotations

from typing import Any

from hr_assistant.deploy.clouds.base import HISTORY, RESTORE_SUFFIX, STATE_NAME, Cloud
from hr_assistant.deploy.runner import DeployError


class Gcp(Cloud):
    no_history_marks = ("has no versions", "Secret Version")
    no_image_marks = ("Image not found", "NOT_FOUND")
    key = "gcp"
    tools = ("terraform", "gcloud", "docker")

    def _where(self) -> list[str]:
        return [
            "--project",
            self.setting("project_id"),
            "--region",
            self.setting("region", "asia-southeast1"),
        ]

    def _project(self) -> list[str]:
        return ["--project", self.setting("project_id")]

    def check_login(self) -> None:
        # Fails when nobody is signed in (the token is captured, never shown).
        self.runner.run(["gcloud", "auth", "print-access-token"], capture=True)

    def bootstrap_state(self) -> str:
        project = self.setting("project_id")
        region = self.setting("region", "asia-southeast1")
        bucket = f"{project}-{STATE_NAME}"
        try:
            self.runner.run(
                [
                    "gcloud",
                    "storage",
                    "buckets",
                    "create",
                    f"gs://{bucket}",
                    "--location",
                    region,
                    "--uniform-bucket-level-access",
                    "--public-access-prevention",
                    *self._project(),
                ],
                capture=True,
            )
        except DeployError as exc:
            if "409" not in str(exc) and "already" not in str(exc).lower():
                raise
        self.runner.run(["gcloud", "storage", "buckets", "update", f"gs://{bucket}", "--versioning"])
        return f'bucket = "{bucket}"\nprefix = "hr-assistant"\n'

    def put_secret(self, outputs, name, value):
        self.runner.run(
            [
                "gcloud",
                "secrets",
                "versions",
                "add",
                f"{outputs['secret_prefix']}-{name}",
                "--data-file=-",
                *self._project(),
            ],
            stdin=value,
        )

    def registry_login(self, outputs):
        host = outputs["image_repository"].split("/")[0]
        self.runner.run(["gcloud", "auth", "configure-docker", host, "--quiet"])

    def _service(self, outputs) -> dict[str, Any]:
        return (
            self.json(
                ["gcloud", "run", "services", "describe", outputs["service"], "--format=json", *self._where()]
            )
            or {}
        )

    def _serving(self, outputs) -> str:
        traffic = self._service(outputs).get("status", {}).get("traffic", [])
        live = [item for item in traffic if item.get("percent")]
        return max(live, key=lambda item: item["percent"]).get("revisionName", "") if live else ""

    def _route(self, outputs, revision: str) -> None:
        self.runner.run(
            [
                "gcloud",
                "run",
                "services",
                "update-traffic",
                outputs["service"],
                f"--to-revisions={revision}=100",
                *self._where(),
            ]
        )

    def read_history(self, outputs):
        return self.runner.run(
            [
                "gcloud",
                "secrets",
                "versions",
                "access",
                "latest",
                f"--secret={outputs['secret_prefix']}-{HISTORY}",
                *self._project(),
            ],
            capture=True,
        ).strip()

    def image_query(self, image):
        return [
            "gcloud",
            "artifacts",
            "docker",
            "images",
            "describe",
            image,
            "--format=value(image_summary.digest)",
            *self._project(),
        ]

    def current_image(self, outputs):
        template = self._service(outputs).get("spec", {}).get("template", {}).get("spec", {})
        return (template.get("containers") or [{}])[0].get("image", "")

    def _revision_image(self, outputs, revision: str) -> str:
        if not revision:
            return ""
        data = (
            self.json(["gcloud", "run", "revisions", "describe", revision, "--format=json", *self._where()])
            or {}
        )
        return (data.get("spec", {}).get("containers") or [{}])[0].get("image", "")

    def _untag(self, outputs) -> None:
        """A tagged revision keeps its minimum instances running, even with no traffic. A
        failure here is reported, never allowed to hide the release's own result."""
        try:
            self.runner.run(
                [
                    "gcloud",
                    "run",
                    "services",
                    "update-traffic",
                    outputs["service"],
                    "--remove-tags=candidate",
                    *self._where(),
                ]
            )
        except DeployError as exc:
            self.runner.echo(f"WARNING: could not remove the 'candidate' tag; remove it by hand. {exc}")

    def _update_jobs(self, outputs, image: str) -> None:
        for job in ("admin", "retention"):
            self.runner.run(
                [
                    "gcloud",
                    "run",
                    "jobs",
                    "update",
                    f"{outputs['service']}-{job}",
                    "--image",
                    image,
                    *self._where(),
                ]
            )

    def release(self, outputs, image):
        previous = self._serving(outputs)
        previous_image = self._revision_image(outputs, previous)
        if previous:
            self._route(outputs, previous)
        # Behind your own load balancer the run.app address of a candidate is not reachable.
        private = outputs.get("ingress", "INGRESS_TRAFFIC_ALL") not in ("INGRESS_TRAFFIC_ALL", "<ingress>")
        try:
            self.runner.run(
                [
                    "gcloud",
                    "run",
                    "deploy",
                    outputs["service"],
                    "--image",
                    image,
                    "--no-traffic",
                    "--tag",
                    "candidate",
                    "--quiet",
                    *self._where(),
                ]
            )
            status = self._service(outputs).get("status", {})
            tagged = next((t for t in status.get("traffic", []) if t.get("tag") == "candidate"), {})
            if private:
                self.runner.echo("Private ingress: the candidate cannot be tested before it takes traffic.")
            else:
                self.smoke(tagged.get("url") or "https://candidate.invalid", candidate=True)
            revision = tagged.get("revisionName") or status.get("latestCreatedRevisionName", "")
            self._route(outputs, revision or "LATEST")
            if previous:
                self._verify_public(outputs, lambda: self._route(outputs, previous))
            else:
                self.smoke(outputs["app_url"])
        finally:
            self._untag(outputs)
        self._update_jobs(outputs, image)
        self.record(outputs, (previous, previous_image), (revision, image))

    def rollback(self, outputs):
        current = self._serving(outputs)
        target, remaining = self.rollback_target(outputs, current)
        self._route(outputs, target["release"])
        self._verify_public(outputs, lambda: self._route(outputs, current))
        self._update_jobs(outputs, target["image"])
        self.save_history(outputs, remaining)

    def create_admin(self, outputs):
        self.runner.run(["gcloud", "run", "jobs", "execute", outputs["admin_job"], "--wait", *self._where()])

    def status(self, outputs):
        self.runner.run(
            ["gcloud", "run", "revisions", "list", "--service", outputs["service"], *self._where()]
        )

    def restore_test(self, outputs):
        source = outputs["database_instance"]
        target = f"{source[:60]}-{RESTORE_SUFFIX}"
        try:
            self.runner.run(["gcloud", "sql", "instances", "clone", source, target, *self._project()])
            self.runner.echo(f"Restore succeeded: {target} was created.")
        finally:
            self.cleanup(
                target, ["gcloud", "sql", "instances", "delete", target, "--quiet", *self._project()]
            )
