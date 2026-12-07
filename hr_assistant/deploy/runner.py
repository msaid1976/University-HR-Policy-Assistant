"""Runs external tools (terraform, docker and the cloud CLIs).

Secret values are never put in a command line (other users of the machine could read it, and
it is printed): they go through standard input or a private temporary file.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path


class DeployError(RuntimeError):
    """A deployment step failed or was refused. The message is safe to show."""


class Runner:
    def __init__(self, *, dry_run: bool = False, echo=print) -> None:
        self.dry_run = dry_run
        self.echo = echo

    def run(
        self,
        args: Sequence[str],
        *,
        capture: bool = False,
        stdin: str | None = None,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> str:
        """Run one command; returns its output when ``capture``. Raises on a non-zero exit."""
        self.echo("  $ " + " ".join(args))
        if self.dry_run:
            return ""
        program = shutil.which(args[0])  # resolves az.cmd and gcloud.cmd on Windows
        if program is None:
            raise DeployError(f"'{args[0]}' is not installed or not on PATH")
        done = subprocess.run(  # noqa: S603 - fixed tools, no shell
            [program, *args[1:]],
            input=stdin,
            capture_output=capture,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            # The AWS CLI otherwise reads secret files in the Windows code page.
            env={**os.environ, "AWS_CLI_FILE_ENCODING": "UTF-8", **(env or {})},
            check=False,
        )
        if done.returncode:
            detail = (done.stderr or "").strip().splitlines()[-15:] if capture else []
            raise DeployError(f"'{args[0]}' failed (exit {done.returncode}). " + " ".join(detail))
        return (done.stdout or "") if capture else ""


@contextlib.contextmanager
def secret_file(value: str) -> Iterator[str]:
    """The value in a file only this user can read, removed afterwards."""
    handle, path = tempfile.mkstemp(prefix="hr-deploy-")
    try:
        os.write(handle, value.encode())
        os.close(handle)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)
