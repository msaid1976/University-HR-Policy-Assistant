"""``python -m hr_assistant.deploy <cloud> <environment> <command>``

First deployment, in order (``up`` runs them all and asks before each change):

    check      tools installed, signed in to the cloud, settings file present
    bootstrap  create the private Terraform state storage (once per account)
    init       initialise Terraform and select the workspace
    infra      foundation: network, database, cache, registry, secret store
    secrets    push provider keys and the first administrator from a local file
    build      build the image and push it to the registry
    app        create the service and jobs with that image
    admin      create the first administrator (a one-off cloud job)
    smoke      check the public address

Later: ``release`` (new version, rolled back automatically if it fails), ``rollback``,
``promote`` (push an image tested elsewhere),
``status``, ``plan``, ``restore-test``, ``destroy``.

Anything that changes cloud resources shows what it will do and asks first. In production the
environment name must be typed (or ``DEPLOY_CONFIRM=prod`` set by an approved pipeline).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from hr_assistant.auth.passwords import password_problem
from hr_assistant.core.settings import BASE_DIR
from hr_assistant.deploy.clouds import CLOUDS, Cloud
from hr_assistant.deploy.runner import DeployError, Runner
from hr_assistant.deploy.smoke import smoke as smoke_check

ENVIRONMENTS = ("staging", "prod")
FIRST_DEPLOY = ("check", "bootstrap", "init", "infra", "secrets", "build", "app", "admin", "smoke")
COMMANDS = (
    *FIRST_DEPLOY,
    "plan",
    "promote",
    "release",
    "rollback",
    "status",
    "image",
    "outputs",
    "restore-test",
    "destroy",
    "up",
)
BOOTSTRAP_SECRETS = ("BOOTSTRAP_ADMIN_EMAIL", "BOOTSTRAP_ADMIN_PASSWORD")
_SETTING = re.compile(r'^\s*([a-z_]+)\s*=\s*"([^"]*)"')


def read_tfvars(path: Path) -> dict[str, str]:
    """The simple ``name = "value"`` lines (what the tool itself needs from the file)."""
    found = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if match := _SETTING.match(line):
            found[match[1]] = match[2]
    return found


# Values the example files ship with: they must be replaced before anything is created.
PLACEHOLDERS = ("REPLACE", "00000000-0000-0000-0000-000000000000", "my-gcp-project-id", "example.com")


def read_secrets(path: Path, wanted: list[str]) -> dict[str, str]:
    """``NAME=value`` lines. Every wanted name must have a real value; values are never shown."""
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():  # Notepad adds a BOM
        name, separator, value = line.partition("=")
        if separator and not name.lstrip().startswith("#"):
            values[name.strip()] = value.strip().strip('"')
    bad = [n for n in wanted if not values.get(n) or values[n].lower().startswith(("replace", "change-me"))]
    if bad:
        raise DeployError(f"{path.name}: no real value for {', '.join(bad)}")
    if "BOOTSTRAP_ADMIN_PASSWORD" in wanted:
        # The same rules the app applies, so the first-administrator job cannot fail later.
        problem = password_problem(
            values["BOOTSTRAP_ADMIN_PASSWORD"], values.get("BOOTSTRAP_ADMIN_EMAIL", "")
        )
        if problem:
            raise DeployError(f"BOOTSTRAP_ADMIN_PASSWORD: {problem}")
    return {name: values[name] for name in wanted}


class Deployment:
    def __init__(
        self,
        cloud: str,
        environment: str,
        *,
        runner: Runner,
        root: Path = BASE_DIR,
        image: str = "",
        tag: str = "",
        secrets_file: Path | None = None,
        source: str = "",
        assume_yes: bool = False,
        allow_destroy_prod: bool = False,
        ask: Callable[[str], str] = input,
        environ: Mapping[str, str] | None = None,
        smoke: Callable[..., None] = smoke_check,
    ) -> None:
        if environment not in ENVIRONMENTS:
            raise DeployError(f"environment must be one of {', '.join(ENVIRONMENTS)}")
        self.runner, self.environment, self.root = runner, environment, root
        self.directory = root / "infra" / "terraform" / cloud
        self.image, self.tag, self.secrets_file, self.source = image, tag, secrets_file, source
        self.assume_yes, self.allow_destroy_prod = assume_yes, allow_destroy_prod
        if runner.dry_run:  # a dry run reaches nothing, the public address included
            smoke = _skipped_check(runner)
        self.ask, self.smoke = ask, smoke
        self.environ = environ or {}
        self.var_file = self.directory / "envs" / f"{environment}.tfvars"
        settings = read_tfvars(self.var_file) if self.var_file.exists() else {}
        self.cloud: Cloud = CLOUDS[cloud](runner, environment, settings, smoke)

    # ---- helpers ------------------------------------------------------------------------
    def confirm(self, action: str) -> None:
        if self.runner.dry_run:
            return
        if self.environment == "prod":
            if self.environ.get("DEPLOY_CONFIRM") == "prod":
                return
            if self.ask(f"PRODUCTION: {action}. Type 'prod' to continue: ").strip() != "prod":
                raise DeployError("not confirmed; nothing was changed")
            return
        if self.assume_yes:
            return
        if self.ask(f"{self.environment}: {action}. Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            raise DeployError("not confirmed; nothing was changed")

    def terraform(self, *args: str, capture: bool = False, pinned: bool = True) -> str:
        """Terraform with this environment's own working directory and workspace, so a command
        for one environment can never act on whatever was selected last."""
        env = {"TF_DATA_DIR": str(self.directory / f".terraform-{self.environment}")}
        if pinned:
            env["TF_WORKSPACE"] = self.environment
        return self.runner.run(["terraform", f"-chdir={self.directory}", *args], capture=capture, env=env)

    def raw_outputs(self) -> dict[str, Any]:
        raw = json.loads(self.terraform("output", "-json", capture=True) or "{}")
        found = {name: item["value"] for name, item in raw.items()}
        # Belt and braces: whatever the settings say, never act on the other environment.
        if found and found.get("environment") != self.environment:
            raise DeployError(
                f"the Terraform state belongs to '{found.get('environment')}', not '{self.environment}': "
                "run 'init' for this environment and check its backend file"
            )
        return found

    def outputs(self) -> dict[str, Any]:
        if self.runner.dry_run:
            return _Placeholders()
        found = self.raw_outputs()
        if not found:
            raise DeployError("no Terraform outputs: run 'init' and 'infra' first")
        return found

    def image_ref(self, outputs: Mapping[str, Any]) -> str:
        if self.image:
            return self.image
        tag = (
            self.tag
            or self.runner.run(
                ["git", "rev-parse", "--short=12", "HEAD"], capture=True, cwd=self.root
            ).strip()
        )
        return f"{outputs['image_repository']}:{tag or 'dry-run'}"

    def infrastructure_image(self, outputs: Mapping[str, Any]) -> str:
        """For plans of a running service: the image it runs, not whatever is checked out here."""
        if self.image or self.tag:
            image = self.image_ref(outputs)
            if not self.runner.dry_run and not self.cloud.image_exists(image):
                raise DeployError(f"{image} is not in the registry: build or promote it first")
            return image
        image = "<deployed-image>" if self.runner.dry_run else self.cloud.deployed_image(dict(outputs))
        if not image:
            raise DeployError("cannot tell which image is deployed: give --tag")
        return image

    # ---- commands -----------------------------------------------------------------------
    def check(self) -> None:
        for tool in self.cloud.tools:
            self.runner.run([tool, "version" if tool == "terraform" else "--version"], capture=True)
        if not self.var_file.exists() and not self.runner.dry_run:
            raise DeployError(f"copy {self.var_file.name}.example to {self.var_file.name} and fill it in")
        if self.var_file.exists():
            lines = self.var_file.read_text(encoding="utf-8").splitlines()
            text = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
            left = [mark for mark in PLACEHOLDERS if mark in text]
            if left:
                raise DeployError(f"{self.var_file.name} still has example values: {', '.join(left)}")
        self.cloud.check_login()
        self.runner.run(["docker", "info", "--format", "{{.ServerVersion}}"], capture=True)

    def bootstrap(self) -> None:
        self.confirm("create the Terraform state storage")
        text = self.cloud.bootstrap_state()
        target = self.directory / "envs" / f"{self.environment}.backend.hcl"
        if not self.runner.dry_run:
            target.write_text(text, encoding="utf-8")
        self.runner.echo(f"Wrote {target.relative_to(self.root)}")

    def init(self) -> None:
        backend = self.directory / "envs" / f"{self.environment}.backend.hcl"
        if not backend.exists() and not self.runner.dry_run:
            raise DeployError(f"{backend.name} is missing: run 'bootstrap' first")
        self.terraform(
            "init", "-input=false", "-reconfigure", f"-backend-config=envs/{backend.name}", pinned=False
        )
        self.terraform("workspace", "select", "-or-create", self.environment, pinned=False)

    def _plan(self, deploy_app: bool, image: str) -> str:
        plan = f"{self.environment}.tfplan"
        self.terraform(
            "plan",
            "-input=false",
            f"-var-file=envs/{self.var_file.name}",
            f"-var=deploy_app={'true' if deploy_app else 'false'}",
            f"-var=image={image}",
            f"-out={plan}",
        )
        return plan

    def plan(self) -> None:
        outputs = self.outputs()
        if outputs.get("service"):
            self._plan(True, self.infrastructure_image(outputs))
        elif self.image or self.tag:
            self._plan(True, self.image_ref(outputs))
        else:
            self._plan(False, "")

    def _apply(self, deploy_app: bool, image: str, action: str) -> None:
        plan = self._plan(deploy_app, image)
        self.confirm(f"{action} (the plan above)")
        self.terraform("apply", "-input=false", plan)  # exactly what was shown

    def infra(self) -> None:
        # Once the service exists, "infra" keeps it: planning it away would delete it.
        found = {} if self.runner.dry_run else self.raw_outputs()
        image = self.infrastructure_image(found) if found.get("service") else ""
        self._apply(bool(image), image, "create or change cloud resources, which cost money")

    def app(self) -> None:
        outputs = self.outputs()
        if outputs.get("service") and not (self.image or self.tag):
            image = self.infrastructure_image(outputs)
        else:
            image = self.image_ref(outputs)
            if not self.runner.dry_run and not self.cloud.image_exists(image):
                raise DeployError(f"{image} is not in the registry: run 'build' first")
        self._apply(True, image, "create or change the service")

    def secrets(self) -> None:
        if self.secrets_file is None:
            raise DeployError("give --secrets-file (see docs/deployment/README.md)")
        outputs = self.outputs()
        wanted = [*list(outputs["external_secrets"]), *BOOTSTRAP_SECRETS]
        if self.runner.dry_run:
            values = {name: "dry-run-value" for name in wanted}
        else:
            values = read_secrets(self.secrets_file, wanted)
        self.confirm(f"write {len(values)} secret values to the cloud secret store")
        for name, value in values.items():
            self.cloud.put_secret(outputs, name, value)
        self.runner.echo(f"Pushed: {', '.join(values)}. Now delete {self.secrets_file.name} or lock it away.")

    def build(self) -> None:
        outputs = self.outputs()
        if not (self.tag or self.image) and not self.runner.dry_run:
            if self.runner.run(["git", "status", "--porcelain"], capture=True, cwd=self.root).strip():
                raise DeployError("there are uncommitted changes: commit them, or name the image with --tag")
        image = self.image_ref(outputs)
        self._push(image, ["docker", "build", "--platform", "linux/amd64", "-t", image, "."])

    def promote(self) -> None:
        """Push an image already built and tested (``--source``) to this environment's registry."""
        if not self.source:
            raise DeployError("give --source with the tested image")
        image = self.image_ref(self.outputs())
        self._push(image, ["docker", "tag", self.source, image])

    def _push(self, image: str, prepare: list[str]) -> None:
        outputs = self.outputs()
        self.cloud.registry_login(outputs)
        if self.cloud.image_exists(image):  # a retry: registries here do not overwrite tags
            self.runner.echo(f"Already in the registry, kept: {image}")
            return
        self.confirm(f"push {image}")
        self.runner.run(prepare, cwd=self.root)
        self.runner.run(["docker", "push", image])
        self.runner.echo(f"Image: {image}")

    def image_name(self) -> None:
        """Print this environment's image reference for ``--tag`` (used by the pipeline)."""
        outputs = self.outputs()
        self.cloud.registry_login(outputs)
        print(self.image_ref(outputs))

    def show_outputs(self) -> None:
        """This environment's Terraform outputs (addresses and names; no secret values)."""
        for name, value in sorted(self.outputs().items()):
            self.runner.echo(f"{name} = {value}")

    def release(self) -> None:
        outputs = self.outputs()
        if not outputs["service"]:
            raise DeployError("the service does not exist yet: run 'app' first")
        image = self.image_ref(outputs)
        self.confirm(f"release {image}")
        self.cloud.release(outputs, image)
        self.runner.echo("Release complete.")

    def rollback(self) -> None:
        outputs = self.outputs()  # checked to be this environment's before anything is asked
        self.confirm("send traffic back to the previous release")
        self.cloud.rollback(outputs)

    def admin(self) -> None:
        outputs = self.outputs()
        self.confirm("run the job that creates the first administrator")
        self.cloud.create_admin(outputs)

    def smoke_test(self) -> None:
        self.smoke(self.outputs()["app_url"])

    def status(self) -> None:
        self.cloud.status(self.outputs())

    def restore_test(self) -> None:
        outputs = self.outputs()
        self.confirm("restore the database into a temporary server (billed while it exists)")
        self.cloud.restore_test(outputs)

    def destroy(self) -> None:
        if self.environment == "prod" and not self.allow_destroy_prod:
            raise DeployError("destroying production needs --allow-destroy-prod")
        if not self.runner.dry_run:
            self.raw_outputs()  # refuses if the state belongs to another environment
        plan = f"{self.environment}-destroy.tfplan"
        self.terraform(
            "plan", "-destroy", "-input=false", f"-var-file=envs/{self.var_file.name}", f"-out={plan}"
        )
        if not self.runner.dry_run:
            answer = self.ask(
                f"DESTROY every {self.environment} resource shown above. Type 'destroy {self.environment}': "
            )
            if answer.strip() != f"destroy {self.environment}":
                raise DeployError("not confirmed; nothing was changed")
        self.terraform("apply", "-input=false", plan)

    def up(self) -> None:
        for step in FIRST_DEPLOY:
            self.runner.echo(f"\n== {step} ==")
            self.execute(step)

    def execute(self, command: str) -> None:
        names = {
            "smoke": "smoke_test",
            "restore-test": "restore_test",
            "image": "image_name",
            "outputs": "show_outputs",
        }
        getattr(self, names.get(command, command))()


def _skipped_check(runner: Runner) -> Callable[..., None]:
    def check(url: str, **_: Any) -> None:
        runner.echo(f"  (dry run: {url} would be smoke tested)")

    return check


class _Placeholders(dict):
    """Stand-ins for Terraform outputs in a dry run."""

    def __missing__(self, key: str) -> Any:
        if key in ("external_secrets", "task_subnets"):
            return ["EXAMPLE"]
        if key == "app_url":
            return "https://example.invalid"
        return f"<{key}>"

    def get(self, key: str, default: Any = None) -> Any:
        return self[key]


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m hr_assistant.deploy",
        description="Deploy the HR Policy Assistant to AWS, Azure or Google Cloud",
        epilog="Guides: docs/deployment/",
    )
    p.add_argument("cloud", choices=sorted(CLOUDS))
    p.add_argument("environment", choices=ENVIRONMENTS)
    p.add_argument("command", choices=COMMANDS)
    p.add_argument("--tag", default="", help="image tag (default: the current git commit)")
    p.add_argument("--image", default="", help="a full image reference instead of registry:tag")
    p.add_argument(
        "--secrets-file", type=Path, help="NAME=value lines for 'secrets' (git-ignored: *.secrets)"
    )
    p.add_argument("--source", default="", help="the tested local image for 'promote'")
    p.add_argument("--dry-run", action="store_true", help="print the commands without running anything")
    p.add_argument("--yes", action="store_true", help="do not ask (staging only; production always asks)")
    p.add_argument("--allow-destroy-prod", action="store_true")
    return p


def main(argv: list[str] | None = None, *, environ: Mapping[str, str] | None = None) -> int:
    args = parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a Windows code page cannot print every character
    if environ is None:
        import os

        environ = os.environ  # only DEPLOY_CONFIRM, set by an approved pipeline
    try:
        deployment = Deployment(
            args.cloud,
            args.environment,
            runner=Runner(dry_run=args.dry_run),
            image=args.image,
            tag=args.tag,
            secrets_file=args.secrets_file,
            source=args.source,
            assume_yes=args.yes,
            allow_destroy_prod=args.allow_destroy_prod,
            environ=environ,
        )
        deployment.execute(args.command)
    except DeployError as exc:
        print(f"ERROR: {exc}")
        return 1
    except KeyboardInterrupt:
        print("Interrupted.")
        return 130
    return 0
