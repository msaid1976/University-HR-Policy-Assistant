"""Generate ``create_project.py`` and ``steps.md`` from the repository (Stage 13).

    python -m hr_assistant.scripts.generate_project_files          # rewrite both files
    python -m hr_assistant.scripts.generate_project_files --check  # fail if they are out of date

Both follow Code B's style (``reference/code_b/``): a script that creates the folders and
empty files, and a numbered list of the build steps.

* The files are the ones git tracks and ``.publishignore`` does not exclude, so ``.env``, logs and
  virtual environments never appear, and the result describes the published project.
  A new file must be added to git (``git add -N <file>``) before it is listed.
* The order is the order the stages created them, taken from the git history.
* A description is the module docstring (Python) or the first heading (Markdown). Everything
  else is described in ``DESCRIPTIONS`` below; a file without one fails the run.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
CREATE = "create_project.py"
STEPS = "steps.md"

# Why each part of the build exists (the order of Plan.md; identity was moved to Stage 11).
STAGES: list[tuple[str, str, str]] = [
    (
        "0-1",
        "Stages 0–1: workspace and async foundation",
        "Start from Code A, keep Code B and the originals as references, and build the async FastAPI "
        "skeleton, validated settings, logging and tracing everything else plugs into.",
    ),
    (
        "2",
        "Stage 2: LLM gateway and cost control",
        "One place for every model call, with budgets, a daily user quota and a circuit breaker.",
    ),
    (
        "3",
        "Stage 3: retrieval and ingestion",
        "Hybrid search with reranking over versioned policy documents, so answers cite current policy.",
    ),
    ("4", "Stage 4: guardrails and security", "Block misuse before and after the model, failing closed."),
    (
        "5",
        "Stage 5: agent graph and memory",
        "The LangGraph workflow that routes, retrieves, grades, answers and remembers.",
    ),
    (
        "6",
        "Stage 6: human review and feedback",
        "Sensitive or uncertain answers go to HR before the employee sees them.",
    ),
    (
        "7",
        "Stage 7: caching and cost tracking",
        "Repeated questions are cheaper and faster, and cost is visible per day and user.",
    ),
    (
        "8",
        "Stage 8: evaluation, prompts and monitoring",
        "Prove answer quality with numbers, version the prompts and raise alerts.",
    ),
    (
        "9",
        "Stage 9: privacy and compliance",
        "Mask identifiers, keep an audit trail, and let people export or delete their data.",
    ),
    (
        "10",
        "Stage 10: user interface and accessibility",
        "A usable, accessible chat and admin console with clear AI disclosures.",
    ),
    (
        "11",
        "Stage 11: identity and access control",
        "Real sign-in, roles, and policies filtered by who is asking.",
    ),
    (
        "12",
        "Stage 12: infrastructure, CI/CD and load testing",
        "Deploy the same way to AWS, Azure or Google Cloud, with gates and rollback.",
    ),
    (
        "pre-13",
        "Additions before Stage 13",
        "Review of blocked questions, gateway profiles and log destination switches.",
    ),
    (
        "gateway",
        "Gateway change: direct model providers",
        "Portkey was replaced: the app calls Groq, Mesh or Cloudflare itself and falls back between them.",
    ),
    (
        "13",
        "Stage 13: final cleanup and project generators",
        "Let someone else rebuild and understand the project.",
    ),
]

_TF = {
    "main.tf": "The {cloud} resources: network, app, database, cache, secrets and jobs.",
    "variables.tf": "The {cloud} settings an environment can change, with their checks.",
    "outputs.tf": "The {cloud} addresses and names the deployment tool reads.",
    ".terraform.lock.hcl": "Pins the {cloud} Terraform provider versions.",
    "plan.tftest.hcl": "Offline tests of the {cloud} configuration with mocked providers.",
    "backend.hcl.example": "Where {cloud} Terraform state is kept (written by `bootstrap`).",
    "staging.tfvars.example": "Example {cloud} settings for staging.",
    "prod.tfvars.example": "Example {cloud} settings for production.",
}
_CLOUDS = {"aws": "AWS", "azure": "Azure", "gcp": "Google Cloud"}
_TEMPLATE = "Page template: {}."
_SCRIPT = "Browser code for {}; server text is only ever set as text, never as HTML."

DESCRIPTIONS: dict[str, str] = {
    ".dockerignore": "Keeps secrets, environments and runtime output out of the image.",
    ".env.example": "Every setting, with placeholders for keys; copy it to `.env` and fill them in.",
    ".gitattributes": "Line-ending rules, so `reference/` stays byte-identical.",
    ".gitignore": "Keeps secrets and generated files out of git.",
    ".github/actions/cloud-login/action.yml": "Signs a workflow in to the chosen cloud without stored keys.",
    ".github/workflows/ci.yml": "Checks every change: lint, tests, security scans, Terraform and image.",
    ".github/workflows/deploy.yml": "Manual release: evaluation gate, staging, approval, production.",
    "Dockerfile": "The multi-stage, non-root application image.",
    "docker-compose.yml": "The local stack: app, Postgres, Redis, Mailpit and optional Qdrant.",
    "pyproject.toml": "Pytest and ruff configuration.",
    "requirements.txt": "Pinned runtime libraries.",
    "requirements-dev.txt": "Pinned test and lint tools.",
    "requirements-load.txt": "Pinned load-test tool.",
    "data/eval/cases.yaml": "The evaluation questions and what a good answer must do.",
    "data/eval/prompts-degraded.yaml": "A deliberately bad prompt set that the evaluation must fail.",
    "data/eval/retrieval.jsonl": "English and Malay questions for the search evaluation.",
    "data/hr_policy.txt": "The sample HR policy from Code A.",
    "docs/merge/source_snapshot.json": "Hashes of the original files, to prove `reference/` is unchanged.",
    "docs/AWS-Steps.md": "Code A's manual AWS notes, kept for reference.",
    "hr_assistant/api/__init__.py": "The web API package.",
    "hr_assistant/api/routes/__init__.py": "The API routers.",
    "hr_assistant/core/__init__.py": "Settings, container, errors and runtime helpers.",
    "hr_assistant/observability/__init__.py": "Logging, tracing, metrics and the audit log.",
    "hr_assistant/scripts/__init__.py": "Maintenance scripts, run with `python -m`.",
    "hr_assistant/api/static/css/style.css": "The accessible styles of every page.",
    "hr_assistant/api/static/js/account.js": _SCRIPT.format("the account page"),
    "hr_assistant/api/static/js/admin.js": _SCRIPT.format("the HR review queue"),
    "hr_assistant/api/static/js/app.js": _SCRIPT.format("the chat page"),
    "hr_assistant/api/static/js/common.js": "Helpers shared by every page.",
    "hr_assistant/api/static/js/costs.js": _SCRIPT.format("the cost dashboard"),
    "hr_assistant/api/static/js/documents.js": _SCRIPT.format("policy documents"),
    "hr_assistant/api/static/js/login.js": _SCRIPT.format("sign-in"),
    "hr_assistant/api/static/js/security.js": _SCRIPT.format("blocked questions"),
    "hr_assistant/api/static/js/users.js": _SCRIPT.format("user administration"),
    "hr_assistant/api/templates/account.html": _TEMPLATE.format("password and your data"),
    "hr_assistant/api/templates/admin.html": _TEMPLATE.format("HR review queue"),
    "hr_assistant/api/templates/base.html": _TEMPLATE.format("layout of the employee app"),
    "hr_assistant/api/templates/base_admin.html": _TEMPLATE.format("layout of the admin console"),
    "hr_assistant/api/templates/costs.html": _TEMPLATE.format("cost dashboard"),
    "hr_assistant/api/templates/documents.html": _TEMPLATE.format("policy documents"),
    "hr_assistant/api/templates/forbidden.html": _TEMPLATE.format("access refused"),
    "hr_assistant/api/templates/index.html": _TEMPLATE.format("the chat page"),
    "hr_assistant/api/templates/login.html": _TEMPLATE.format("sign-in"),
    "hr_assistant/api/templates/privacy.html": _TEMPLATE.format("privacy notice (draft)"),
    "hr_assistant/api/templates/security.html": _TEMPLATE.format("blocked questions"),
    "hr_assistant/api/templates/users.html": _TEMPLATE.format("user administration"),
    "hr_assistant/gateway/profiles.json": "The named routing profiles (`GATEWAY_PROFILE`).",
    "hr_assistant/guardrails/base.py": "The guard interface and its verdict type.",
    "hr_assistant/guardrails/content_filter.py": "Self-harm and harmful-content checks.",
    "hr_assistant/guardrails/jailbreak.py": "A focused jailbreak guard; not used live.",
    "hr_assistant/guardrails/output_policy.py": "Checks an answer before it is shown.",
    "hr_assistant/guardrails/pii.py": "Requests for other people's data, and identifier masking.",
    "hr_assistant/guardrails/pipeline.py": "Runs guards together, failing closed.",
    "hr_assistant/guardrails/prompt_injection.py": "A focused injection guard; used in tests only, not live.",
    "hr_assistant/prompts/templates/v1.yaml": "The earlier prompt set, kept for rollback.",
    "hr_assistant/prompts/templates/v2.yaml": "The prompt set in use.",
    "tests/api/test_content_filter_middleware.py": "Tests of the rate limit and pre-screen.",
    "tests/unit/test_guardrails.py": "Tests of the guards.",
    "tests/guardrails/redteam/attacks.jsonl": "Known attacks that must all be blocked.",
    "tests/guardrails/redteam/benign.jsonl": "Ordinary HR questions that must not be blocked.",
}


def describe(path: str, root: Path = ROOT) -> str:
    """One line saying what the file is for, or "" if nothing says so."""
    if path in DESCRIPTIONS:
        return DESCRIPTIONS[path]
    pure = PurePosixPath(path)
    if path.startswith("infra/terraform/") and pure.name in _TF:
        return _TF[pure.name].format(cloud=_CLOUDS[pure.parts[2]])
    if pure.suffix == ".png":
        return "Screenshot from Code A's AWS notes."
    file = root / path
    if not file.is_file():
        return ""
    text = file.read_text(encoding="utf-8-sig", errors="replace")
    if pure.suffix == ".py":
        doc = ast.get_docstring(ast.parse(text))
        if doc:
            first = " ".join(doc.strip().split("\n\n")[0].split())
            return first.replace("``", "`")
        if pure.name == "__init__.py":
            return f"Marks `{pure.parent}` as a package."
        return ""
    if pure.suffix == ".md":
        heading = re.search(r"^#+\s+(.+)$", text, re.MULTILINE)
        return heading.group(1).strip() if heading else ""
    return ""


def _git(*args: str) -> str:
    result = subprocess.run(  # noqa: S603  # nosec B603 B607 - fixed git commands
        ["git", "-c", "core.quotepath=off", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout


def publish_ignore(root: Path = ROOT) -> list[str]:
    """The paths in ``.publishignore`` (absent in the published repository)."""
    path = root / ".publishignore"
    if not path.is_file():
        return []
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def is_published(path: str, ignored: list[str]) -> bool:
    return not any(path == item or (item.endswith("/") and path.startswith(item)) for item in ignored)


def tracked_files() -> list[str]:
    files = set(_git("ls-files").splitlines()) | {CREATE, STEPS}
    ignored = publish_ignore()
    return sorted(path for path in files if path and is_published(path, ignored))


def _stage_of(subject: str, current: str) -> str:
    """The build part a commit belongs to; other commits stay with the part before them."""
    if subject.startswith("stages 0-1"):
        return "0-1"
    if subject.startswith("pre-stage-13"):
        return "pre-13"
    if subject.startswith("gateway:"):
        return "gateway"
    match = re.match(r"stage (\d+):", subject)
    if not match or match.group(1) == "0" or match.group(1) == "13":
        return "13" if match and match.group(1) == "13" else current
    order = [key for key, _, _ in STAGES]
    # A late follow-up of an earlier stage does not move the build backwards.
    return match.group(1) if order.index(match.group(1)) >= order.index(current) else current


def first_added() -> dict[str, str]:
    """File -> the build part that created it."""
    added: dict[str, str] = {}
    stage = "0-1"
    log = _git("log", "--reverse", "--no-renames", "--diff-filter=A", "--name-only", "--format=@@%s")
    for line in log.splitlines():
        if line.startswith("@@"):
            stage = _stage_of(line[2:], stage)
        elif line:
            added.setdefault(line, stage)
    return added


def render_create(files: list[str]) -> str:
    folders = sorted({str(PurePosixPath(f).parent) for f in files} - {"."})
    listed = "".join(f"    {folder!r},\n" for folder in folders)
    names = "".join(f"    {name!r},\n" for name in files)
    return f'''"""Create the HR Policy Assistant folder and file skeleton (empty files).

    python create_project.py            # in the current folder
    python create_project.py my-folder  # in another folder

Existing files are left as they are. The files under reference/ are copies of the original
Code A and Code B: this creates their names only. See steps.md for what each file does.

Generated by hr_assistant/scripts/generate_project_files.py. Do not edit by hand.
"""

import argparse
from pathlib import Path

parser = argparse.ArgumentParser(description="Create the empty project skeleton")
parser.add_argument("folder", nargs="?", default=".")
root = Path(parser.parse_args().folder)

# All folders list
folders = [
{listed}]

# Files to create
files = [
{names}]


# Create folders
for folder in folders:
    (root / folder).mkdir(parents=True, exist_ok=True)


# Create files
for file in files:
    (root / file).parent.mkdir(parents=True, exist_ok=True)
    (root / file).touch(exist_ok=True)


print(f"Project structure created successfully: {{len(files)}} files.")
'''


def render_steps(files: list[str], stages: dict[str, str]) -> str:
    out = [
        "# Build steps",
        "",
        "How the project was built, in order: what each file does, grouped under the reason for it.",
        "For how the parts work together, see [docs/architecture.md](docs/architecture.md).",
        "Run `python create_project.py` to create the empty skeleton.",
        "A file is listed under the stage that first created it; the description is what it does today.",
        "",
        "Generated by `python -m hr_assistant.scripts.generate_project_files`. Do not edit by hand.",
        "",
    ]
    references = [f for f in files if f.startswith("reference/")]
    own = [f for f in files if not f.startswith("reference/")]
    undescribed = [f for f in own if f not in (CREATE, STEPS) and not describe(f)]
    if undescribed:
        raise SystemExit("No description for: " + ", ".join(undescribed))
    number = 0
    for key, title, why in STAGES:
        group = [f for f in own if stages.get(f, "13") == key]
        extra = references if key == "0-1" else []
        if not group and not extra:
            continue
        out += [f"## {title}", "", why, ""]
        if extra:
            number += 1
            out += [
                f"{number}. **`reference/`** — Read-only copies of the original Code A and Code B, with a "
                f"README ({len(extra)} files); code is ported from here, never run or edited.",
                "",
            ]
        # Build order inside a stage: settings and package code, then web pages, tests and documents.
        rank = {"hr_assistant": 1, "data": 2, "infra": 3, ".github": 4, "tests": 5, "docs": 6}
        for path in sorted(group, key=lambda f: (rank.get(f.split("/")[0], 0), f)):
            number += 1
            text = {
                CREATE: "Creates the folder and file skeleton of this project.",
                STEPS: "This document.",
            }.get(path) or describe(path)
            out += [f"{number}. **`{path}`** — {text}", ""]
    return "\n".join(out)


def check_checkout() -> None:
    """Refuse to rewrite the files from the wrong or an incomplete history."""
    try:
        top = Path(_git("rev-parse", "--show-toplevel").strip()).resolve()
        shallow = _git("rev-parse", "--is-shallow-repository").strip() == "true"
        subjects = _git("log", "--format=%s").splitlines()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Needs the project's git checkout ({type(exc).__name__}).") from exc
    if top != ROOT:
        raise SystemExit(f"{ROOT} is inside another git repository: nothing was written.")
    if shallow:
        raise SystemExit("This clone is shallow: fetch the full history first. Nothing was written.")
    if not any(subject.startswith("stages 0-1") for subject in subjects):
        raise SystemExit("The history lacks the build commits (squashed?): nothing was written.")


def generate() -> dict[str, str]:
    check_checkout()
    files = tracked_files()
    return {CREATE: render_create(files), STEPS: render_steps(files, first_added())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate create_project.py and steps.md")
    parser.add_argument("--check", action="store_true", help="only report whether they are up to date")
    args = parser.parse_args(argv)
    stale = []
    for name, text in generate().items():
        path = ROOT / name
        current = path.read_text(encoding="utf-8") if path.is_file() else ""
        if current == text:
            continue
        stale.append(name)
        if not args.check:
            path.write_text(text, encoding="utf-8", newline="\n")
    if args.check and stale:
        print(f"Out of date: {', '.join(stale)}. Run this script without --check.")
        return 1
    print("Up to date." if not stale else f"Written: {', '.join(stale)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
