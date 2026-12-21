"""
The forge (GitLab or GitHub) this process acts on: client contracts, client
factory, display words, the failed-run marker and the acted-on project.

Forge-specific code lives only here and in ``*_client.py``; everything else
builds its clients through ``issue_client()`` / ``repo_client()`` and names the
forge through ``term()``. ``NESTI_FORGE`` selects the forge (default ``gitlab``).

The orchestrator acts on ``NESTI_GITLAB_REPOSITORY`` (GitHub: ``NESTI_GITHUB_REPOSITORY``) from ``.env``. An MCP server
process serves one client connection and acts on that client's project, read
from the client checkout's git remote (``bind_client``): the remote's host picks
the forge (``NESTI_GITHUB_URL``'s host, when ``NESTI_GITHUB_TOKEN`` is set, or
``NESTI_GITLAB_URL``'s), and a bound process's ``kind()`` is that forge, not
``NESTI_FORGE``. Without a resolvable remote it refuses project tools instead of
falling back to ``.env``.
"""

import hashlib
import json
import logging
import os
import re
from typing import Protocol
from urllib.parse import quote, urlsplit

import git
import requests

logger = logging.getLogger(__name__)

_TERMS = {
    "gitlab": {"forge": "GitLab", "mr": "MR", "merge_request": "Merge Request"},
    "github": {"forge": "GitHub", "mr": "PR", "merge_request": "Pull Request"},
}
FAILED_RUN_RE = re.compile(r"^<!-- NESTI_FAILED_RUN_V1 [0-9a-f]{64} -->$", re.M)

# None in the orchestrator; in an MCP process {"forge", "path", "default_branch"?} or {"error": ...}.
_bound: dict | None = None


class IssueClient(Protocol):
    """Issue intake and lifecycle surface the pipeline uses (``GitLabIssuesClient``, ``GitHubIssuesClient``)."""

    issue_label: str
    in_progress_label: str
    pause_label: str
    project_path: str

    def get_issue(self, iid: int) -> dict: ...
    def project_info(self) -> dict:
        """The forge's project record; carries at least ``path_with_namespace``, ``default_branch``, ``issues_enabled``."""
        ...
    def list_issues(self, *, state: str = "opened", labels: list[str] | None = None) -> list[dict]: ...
    def list_pending(self, limit: int = 25) -> list[dict]: ...
    def get_next_issue(self) -> dict | None: ...
    def lock_issue(self, iid: int) -> bool: ...
    def close_issue(self, iid: int, note: str = "", require_note: bool = False) -> bool: ...
    def reopen_issue(self, iid: int, note: str = "") -> bool: ...
    def pause_issue(self, iid: int, note: str = "") -> bool: ...
    def resume_issue(self, iid: int) -> bool: ...
    def handoff_issue(self, iid: int, appendix: str) -> bool: ...
    def list_notes(self, iid: int) -> list[dict]: ...
    def post_note(self, iid: int, body: str) -> int: ...
    def current_user_id(self) -> int: ...
    def personal_owner_login(self) -> str | None:
        """The token user's login when it owns the project's personal namespace, else ``None``; raises on a failed lookup."""
        ...
    def create_issue(self, title: str, description: str, labels: list[str] | None = None) -> dict: ...
    def swap_poll_heartbeat(self, value: str) -> str | None: ...


class RepoClient(Protocol):
    """Repository and merge-request surface the pipeline uses (``GitLabClient``, ``GitHubClient``)."""

    default_branch: str

    def clone(self, target_path: str) -> git.Repo: ...
    def create_branch(self, repo: git.Repo, issue_id: int, subject: str) -> str: ...
    def checkout_open_branch(self, repo: git.Repo, issue_id: int) -> tuple[str, str] | None: ...
    def commit_and_push(self, repo: git.Repo, branch_name: str, message: str) -> bool: ...
    def open_merge_request(
        self, branch_name: str, issue_id: int, subject: str, description: str = ""
    ) -> dict | None:
        """Open the MR/PR, or give the one already open for the branch *description* and return it."""
        ...


class OpenMergeRequestError(RuntimeError):
    """The issue branch is already under an open merge/pull request; nothing was pushed."""

    def __init__(self, message: str, url: str) -> None:
        super().__init__(message)
        self.url = url


def kind() -> str:
    """The bound client's forge, else ``NESTI_FORGE`` (default ``gitlab``); ``ValueError`` for an unsupported one."""
    if _bound and "forge" in _bound:
        return _bound["forge"]
    value = os.environ.get("NESTI_FORGE", "").strip().lower() or "gitlab"
    if value not in _TERMS:
        raise ValueError(f"NESTI_FORGE={value!r} is not supported; use one of: {', '.join(_TERMS)}")
    return value


def term(key: str) -> str:
    """The forge's display word: ``forge`` → "GitLab", ``mr`` → "MR", ``merge_request`` → "Merge Request"."""
    return _TERMS[kind()][key]


def failed_run_marker(subject: str, description: str, head_sha: str) -> str:
    """The hidden note line fingerprinting a failed run's title, description and target HEAD."""
    digest = hashlib.sha256(json.dumps([subject, description, head_sha]).encode()).hexdigest()
    return f"<!-- NESTI_FAILED_RUN_V1 {digest} -->"


def same_account(a_id: object, a_login: str | None, b_id: object, b_login: str | None) -> bool:
    """True when two account references name one user: by numeric ids when both carry one, else by login (any case)."""
    # Numeric ids win over logins: a renamed account keeps its id.
    if all(isinstance(x, int) and not isinstance(x, bool) for x in (a_id, b_id)):
        return a_id == b_id
    return bool(a_login) and (a_login or "").lower() == (b_login or "").lower()


def pr_ready_event() -> str:
    """The plugin event a ready PR emits on this forge (``github.pull_request.ready``); ``""`` on GitLab (none)."""
    return "github.pull_request.ready" if kind() == "github" else ""


def issue_client() -> IssueClient:
    """A fresh issue client for the configured forge."""
    if kind() == "github":
        from github_issues_client import GitHubIssuesClient  # clients import this module

        return GitHubIssuesClient()
    from gitlab_issues_client import GitLabIssuesClient  # clients import this module

    return GitLabIssuesClient()


def repo_client() -> RepoClient:
    """A fresh repository client for the configured forge."""
    if kind() == "github":
        from github_client import GitHubClient  # clients import this module

        return GitHubClient()
    from gitlab_client import GitLabClient  # clients import this module

    return GitLabClient()


def _github_url() -> str:
    return os.environ.get("NESTI_GITHUB_URL") or "https://github.com"


def _split_remote(remote: str) -> tuple[str, str]:
    """``(host, path)`` of a URL or scp-style git remote; ``ValueError`` when it is neither."""
    remote = remote.strip()
    if not remote:
        raise ValueError("no git remote was passed")
    if "://" in remote:
        parts = urlsplit(remote)
        return parts.hostname or "", parts.path
    match = re.fullmatch(r"(?:[^@/]+@)?([^:/]+):(.+)", remote)
    if not match:
        raise ValueError("the git remote is neither a URL nor host:path")
    host, path = match.groups()
    return host, path


def project_from_remote(remote: str, gitlab_url: str) -> str:
    """Return ``namespace/…/project`` for a git remote on ``gitlab_url``'s host; ``ValueError`` otherwise."""
    host, path = _split_remote(remote)
    gitlab = urlsplit(gitlab_url)
    if host.lower() != (gitlab.hostname or "").lower():
        raise ValueError(
            f"the git remote is on {host or 'an unknown host'}, not on NESTI_GITLAB_URL's {gitlab.hostname}"
        )
    path = path.strip("/")
    if (prefix := gitlab.path.strip("/")) and path.startswith(prefix + "/"):
        path = path[len(prefix) + 1:]
    path = path.removesuffix(".git").strip("/")
    # Forge paths are [A-Za-z0-9_.-] segments; anything else (e.g. `*`, `[ab]`) would glob Redis keys.
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", path):
        raise ValueError(f"the git remote path {path!r} is not a namespace/project path")
    return path


def bind_client(remote: str) -> None:
    """Bind this (MCP) process to the forge and project of the client's git remote, or to an error."""
    global _bound
    forges = {}
    if os.environ.get("NESTI_GITHUB_TOKEN"):
        forges["github"] = ("NESTI_GITHUB_URL", _github_url())
    gitlab_token = os.environ.get("NESTI_GITLAB_TOKEN", "").strip()
    # .env.example's GitLab placeholders must not claim gitlab.com on a GitHub-only install.
    if os.environ.get("NESTI_GITLAB_URL") and gitlab_token and not gitlab_token.startswith("your_"):
        forges["gitlab"] = ("NESTI_GITLAB_URL", os.environ["NESTI_GITLAB_URL"])
    try:
        host = _split_remote(remote)[0].lower()
        name = next(
            (name for name, (_, url) in forges.items() if host == (urlsplit(url).hostname or "").lower()),
            None,
        )
        if name is None:
            known = " or ".join(f"{var}'s {urlsplit(url).hostname}" for var, url in forges.values())
            raise ValueError(
                f"the git remote is on {host or 'an unknown host'}, not on {known or 'a configured forge'}"
            )
        _bound = {"forge": name, "path": project_from_remote(remote, forges[name][1])}
        logger.info("Nesti MCP acts on the client's project %s.", identity())
    except ValueError as exc:
        _bound = {
            "error": f"Nesti MCP does not know this client's project: {exc}. "
            "Start it with `nesti mcp` inside the project's git checkout."
        }
        logger.warning(_bound["error"])


def client_bound() -> bool:
    """True in an MCP process bound to a client (successfully or not)."""
    return _bound is not None


def path() -> str:
    """The acted-on project's ``namespace/project`` path; raises ``ValueError`` for an unresolved client."""
    if _bound is None:
        return os.environ["NESTI_GITHUB_REPOSITORY" if kind() == "github" else "NESTI_GITLAB_REPOSITORY"]
    if "error" in _bound:
        raise ValueError(_bound["error"])
    return _bound["path"]


def default_branch() -> str:
    """The acted-on project's target branch: ``.env`` for the orchestrator, the forge's default for a client."""
    if _bound is None:
        if kind() == "github":
            return os.environ.get("NESTI_GITHUB_DEFAULT_BRANCH", "main")
        return os.environ.get("NESTI_GITLAB_DEFAULT_BRANCH", "main")
    project = path()
    if "default_branch" not in _bound:
        if kind() == "github":
            from github_issues_client import api_session, api_url, raise_for_status  # it imports this module

            with api_session() as session:
                response = session.get(f"{api_url()}/repos/{project}", timeout=15)
            raise_for_status(response)
        else:
            response = requests.get(
                f"{os.environ['NESTI_GITLAB_URL'].rstrip('/')}/api/v4/projects/{quote(project, safe='')}",
                headers={"PRIVATE-TOKEN": os.environ["NESTI_GITLAB_TOKEN"]},
                verify=os.environ.get("NESTI_GITLAB_SSL_VERIFY", "true").lower() != "false",
                timeout=15,
            )
            response.raise_for_status()
        _bound["default_branch"] = response.json()["default_branch"] or "main"
    return _bound["default_branch"]


def identity() -> str:
    """``host/namespace/project`` in lower case, e.g. ``gitlab.com/acme/shop``; scopes Redis records."""
    project = path()  # first: an unresolved client raises its own error
    url = _github_url() if kind() == "github" else os.environ["NESTI_GITLAB_URL"]
    return f"{urlsplit(url).hostname}/{project}".lower()
