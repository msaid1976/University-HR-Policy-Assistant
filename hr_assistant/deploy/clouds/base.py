"""The steps every cloud shares: settings, release history, smoke checks and rollback."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from hr_assistant.deploy.runner import DeployError, Runner

Smoke = Callable[..., None]


HISTORY = "RELEASE_HISTORY"


HISTORY_LENGTH = 10


STATE_NAME = "hr-assistant-tfstate"


RESTORE_SUFFIX = "restore-test"


POLL_SECONDS = 20.0


DEPLOYMENT_TIMEOUT_SECONDS = 45 * 60  # production bakes 10 minutes, after the new tasks start


JOB_TIMEOUT_SECONDS = 15 * 60


CLOCK_SKEW_SECONDS = 300  # between this machine and the cloud


class Cloud:
    key = ""
    tools: tuple[str, ...] = ()
    no_history_marks: tuple[str, ...] = ()  # how this CLI says there is no release history yet
    no_image_marks: tuple[str, ...] = ()  # ... and that a tag is not in the registry

    def __init__(self, runner: Runner, environment: str, settings: dict[str, str], smoke: Smoke) -> None:
        self.runner = runner
        self.environment = environment
        self.settings = settings  # from envs/<environment>.tfvars
        self.smoke = smoke
        self.clock: Callable[[], float] = time.time
        self.sleep: Callable[[float], None] = time.sleep

    def setting(self, name: str, default: str = "") -> str:
        value = self.settings.get(name, default)
        if not value and self.runner.dry_run:
            return f"<{name}>"
        if not value:
            raise DeployError(f"'{name}' is missing in envs/{self.environment}.tfvars")
        return value

    def json(self, args: list[str]) -> Any:
        return json.loads(self.runner.run(args, capture=True) or "null")

    # ---- releases that passed every check ----------------------------------------------
    # Kept in the secret store (RELEASE_HISTORY), so every operator and the pipeline see it.
    # "Rollback" only ever goes to one of these: a revision that merely exists may be a failed
    # candidate, or one Terraform registered and nobody ran.
    def read_history(self, outputs: dict[str, Any]) -> str:
        raise NotImplementedError

    def history(self, outputs: dict[str, Any]) -> list[dict[str, str]]:
        try:
            return list(json.loads(self.read_history(outputs) or "[]"))
        except DeployError as exc:
            if any(mark in str(exc) for mark in self.no_history_marks):
                return []
            raise
        except ValueError as exc:
            raise DeployError("the release history is unreadable; fix or empty it") from exc

    def save_history(self, outputs: dict[str, Any], entries: list[dict[str, str]]) -> None:
        self.put_secret(outputs, HISTORY, json.dumps(entries[-HISTORY_LENGTH:]))

    def record(self, outputs, previous: tuple[str, str], new: tuple[str, str]) -> None:
        """Add a release that passed. The one serving before it is kept as a fallback too."""
        entries = self.history(outputs)
        if previous[0] and all(item["release"] != previous[0] for item in entries):
            entries.append({"release": previous[0], "image": previous[1]})
        entries = [item for item in entries if item["release"] != new[0]]
        self.save_history(outputs, [*entries, {"release": new[0], "image": new[1]}])

    def rollback_target(self, outputs, current: str) -> tuple[dict[str, str], list[dict[str, str]]]:
        """The last good release before the current one, and the history that then remains."""
        entries = self.history(outputs)
        names = [item["release"] for item in entries]
        end = names.index(current) if current in names else len(entries)
        if end == 0 or not entries:
            if self.runner.dry_run:
                return {"release": "<previous>", "image": "<previous-image>"}, []
            raise DeployError("there is no earlier release that passed its checks to go back to")
        return entries[end - 1], entries[:end]

    def image_exists(self, image: str) -> bool:
        """Whether the registry already holds this tag (registries here refuse to overwrite one)."""
        if self.runner.dry_run:
            return False
        try:
            return bool(self.runner.run(self.image_query(image), capture=True).strip())
        except DeployError as exc:
            if any(mark in str(exc) for mark in self.no_image_marks):
                return False
            raise

    def image_query(self, image: str) -> list[str]:
        raise NotImplementedError

    def current_image(self, outputs: dict[str, Any]) -> str:
        raise NotImplementedError

    def deployed_image(self, outputs: dict[str, Any]) -> str:
        """The image of the last good release, else what the service runs."""
        entries = self.history(outputs)
        return entries[-1]["image"] if entries else self.current_image(outputs)

    # The operations every cloud provides.
    def check_login(self) -> None:
        raise NotImplementedError

    def bootstrap_state(self) -> str:
        """Create the encrypted, versioned, private state storage; returns backend.hcl."""
        raise NotImplementedError

    def put_secret(self, outputs: dict[str, Any], name: str, value: str) -> None:
        raise NotImplementedError

    def registry_login(self, outputs: dict[str, Any]) -> None:
        raise NotImplementedError

    def release(self, outputs: dict[str, Any], image: str) -> None:
        raise NotImplementedError

    def rollback(self, outputs: dict[str, Any]) -> None:
        raise NotImplementedError

    def create_admin(self, outputs: dict[str, Any]) -> None:
        raise NotImplementedError

    def status(self, outputs: dict[str, Any]) -> None:
        raise NotImplementedError

    def restore_test(self, outputs: dict[str, Any]) -> None:
        """Restore the database into a temporary server, then delete it."""
        raise NotImplementedError

    def cleanup(self, target: str, delete: list[str]) -> None:
        try:
            self.runner.run(delete)
        except DeployError:
            self.runner.echo(f"WARNING: the temporary server '{target}' may still exist (billed): delete it.")

    def _verify_public(self, outputs: dict[str, Any], undo: Callable[[], None]) -> None:
        try:
            self.smoke(outputs["app_url"])
        except DeployError:
            self.runner.echo("The public checks failed: rolling back.")
            undo()
            raise
