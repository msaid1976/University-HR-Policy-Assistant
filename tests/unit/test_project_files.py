"""``create_project.py`` and ``steps.md`` describe exactly the files in the repository."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hr_assistant.scripts import generate_project_files as generator

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (generator.ROOT / ".git").exists(), reason="needs the git checkout"
)
REGENERATE = "run: python -m hr_assistant.scripts.generate_project_files"


def _tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


def test_create_project_rebuilds_the_exact_tree(tmp_path):
    script = generator.ROOT / "create_project.py"
    subprocess.run([sys.executable, str(script), str(tmp_path / "copy")], check=True, capture_output=True)
    assert _tree(tmp_path / "copy") == set(generator.tracked_files()), REGENERATE


def test_create_project_keeps_existing_files(tmp_path):
    (tmp_path / "README.md").write_text("mine", encoding="utf-8")
    script = generator.ROOT / "create_project.py"
    subprocess.run([sys.executable, str(script), str(tmp_path)], check=True, capture_output=True)
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "mine"


def test_steps_name_every_file_outside_reference():
    steps = (generator.ROOT / "steps.md").read_text(encoding="utf-8")
    missing = [
        f for f in generator.tracked_files() if not f.startswith("reference/") and f"**`{f}`**" not in steps
    ]
    assert missing == [], REGENERATE


def test_secrets_and_local_files_are_never_listed():
    listed = generator.tracked_files()
    assert ".env" not in listed
    assert not [f for f in listed if f.startswith(("logs/", ".venv/")) or f.endswith((".secrets", ".pem"))]


def test_a_file_without_a_description_is_reported(tmp_path):
    (tmp_path / "new.cfg").write_text("x", encoding="utf-8")
    assert generator.describe("new.cfg", tmp_path) == ""
    with pytest.raises(SystemExit, match="No description"):
        generator.render_steps(["brand/new.cfg"], {})


# High-confidence shapes of real credentials, in any file whatever it is called (a key file once
# hid as a .png). Made-up values used by tests are allowed one by one, by their hash.
_KEY = re.compile(
    rb"(?:AKIA|ASIA)[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|gsk_[A-Za-z0-9]{30,}"
    rb"|rsk_[A-Za-z0-9]{20,}|cfut_[A-Za-z0-9]{20,}|pylf_v\d_[a-z]+_[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{30,}"
    rb"|jina_[A-Za-z0-9]{32,}|lsv2_(?:pt|sk)_[A-Za-z0-9_]{24,}"
    rb"|eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{20,}"
)
_MADE_UP: set[str] = {
    "457643f44d19aed85fd756aa50cc0cd6b57376d4e8f5a72f9f85972a522002a3",
    "8bcac7908eb950419537b91e19adc83ce2c9cbfdacf4f81157fdadfec11f7017",
}


def test_no_tracked_file_holds_a_credential():
    leaked = sorted(
        {
            name
            for name in generator.tracked_files()
            if (generator.ROOT / name).is_file()
            for value in _KEY.findall((generator.ROOT / name).read_bytes())
            if hashlib.sha256(value).hexdigest() not in _MADE_UP
        }
    )
    assert leaked == []


def test_steps_list_only_files_that_exist():
    steps = (generator.ROOT / "steps.md").read_text(encoding="utf-8")
    listed = re.findall(r"^\d+\. \*\*`([^`]+)`\*\*", steps, re.MULTILINE)
    assert [f for f in listed if not (generator.ROOT / f).exists()] == [], REGENERATE


def test_the_generator_refuses_the_wrong_history(monkeypatch):
    answers = {"--show-toplevel": str(generator.ROOT), "--is-shallow-repository": "true"}
    monkeypatch.setattr(generator, "_git", lambda *args: answers.get(args[-1], "stages 0-1: x"))
    with pytest.raises(SystemExit, match="shallow"):
        generator.generate()


def test_internal_files_are_not_published():
    ignored = ["reference/", "Plan.md"]
    assert not generator.is_published("reference/code_a/app.py", ignored)
    assert not generator.is_published("Plan.md", ignored)
    assert generator.is_published("docs/Plan.md", ignored)
    assert generator.is_published("hr_assistant/core/settings/__init__.py", ignored)
