"""Minimal Gitea/Git integration: clone, write files, commit, push.

The token is passed to git through environment variables (http.extraHeader),
so it never appears in the command line, the remote URL, or on disk.
"""

import os
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings

PUSH_ATTEMPTS = 3


class GitOperationError(Exception):
    pass


def _repo_url() -> str:
    if not (
        settings.GITEA_URL
        and settings.GITEA_TOKEN
        and settings.GITEA_OWNER
        and settings.GITEA_REPOSITORY
    ):
        raise GitOperationError("Gitea is not configured.")
    base = settings.GITEA_URL.rstrip("/")
    return f"{base}/{settings.GITEA_OWNER}/{settings.GITEA_REPOSITORY}.git"


def _git_env() -> dict:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: token {settings.GITEA_TOKEN}",
        }
    )
    return env


def _redact(text: str) -> str:
    token = settings.GITEA_TOKEN
    if token:
        text = text.replace(token, "***")
    return text.strip()[:500]


def _run(args: list, cwd: str | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_git_env(),
            check=False,
            capture_output=True,
            text=True,
            timeout=settings.GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise GitOperationError(f"git {args[0]} timed out.")
    except FileNotFoundError:
        raise GitOperationError("git executable not found.")

    if result.returncode != 0:
        raise GitOperationError(f"git {args[0]} failed: {_redact(result.stderr)}")
    return result.stdout


def _commit_once(directory: str, files: dict, message: str) -> bool:
    branch = settings.GITOPS_BRANCH

    with tempfile.TemporaryDirectory(prefix="gitops-") as tmp:
        repo = os.path.join(tmp, "repo")
        _run(["clone", "--depth", "1", "--branch", branch, "--", _repo_url(), repo])

        target = Path(repo) / directory
        target.mkdir(parents=True, exist_ok=True)
        for filename, content in files.items():
            (target / filename).write_text(content, encoding="utf-8")

        _run(["add", "--all", "--", directory], cwd=repo)

        if not _run(["status", "--porcelain"], cwd=repo).strip():
            return False  # manifests identical to what is already in Git

        _run(
            [
                "-c", f"user.name={settings.GIT_AUTHOR_NAME}",
                "-c", f"user.email={settings.GIT_AUTHOR_EMAIL}",
                "commit", "-m", message,
            ],
            cwd=repo,
        )
        _run(["push", "origin", f"HEAD:{branch}"], cwd=repo)
        return True


def commit_manifests(*, directory: str, files: dict, message: str) -> bool:
    """Write `files` into `directory` of the GitOps repo, commit and push.

    Returns True if a commit was pushed, False if nothing changed.
    Retries with a fresh clone if the push loses a race with another push.
    """
    last_error = None
    for _ in range(PUSH_ATTEMPTS):
        try:
            return _commit_once(directory, files, message)
        except GitOperationError as exc:
            last_error = exc
    raise last_error