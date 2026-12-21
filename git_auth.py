"""
Forge-neutral git: authentication, credential redaction and the shared
clone → branch → push flow of the forge repository clients.

Credentials never go into a remote URL (git writes it to ``.git/config``):
each git call gets the forge's ``Authorization`` header through its own
process environment as ``http.<forge url>.extraHeader``, so git sends it to no
other host. The header value is built by the forge client (``*_client.py``)
and passed in.
"""

import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager

import git

import forge

logger = logging.getLogger(__name__)

_BRANCH_SLUG_MAX_LEN = 50

_USERINFO_RE = re.compile(r"(?<=://)[^/@\s]+@")


def env(url: str, header: str) -> dict[str, str]:
    """Environment for one git call that sends *header* as ``http.<url>.extraHeader``, only to *url*."""
    # Overrides any inherited GIT_CONFIG_COUNT/KEY_0/VALUE_0 for this one call.
    return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader", "GIT_CONFIG_VALUE_0": header}


def redact(text: str, *secrets: str) -> str:
    """Mask ``scheme://user:pass@`` userinfo and every non-empty secret in *text*, longest first."""
    text = _USERINFO_RE.sub("***@", text)
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "***")
    return text


@contextmanager
def redacted(*secrets: str) -> Iterator[None]:
    """Re-raise a git command error as ``RuntimeError`` with credentials masked."""
    try:
        yield
    except git.GitCommandError as exc:
        # from None: the original exception's text is the unmasked one.
        raise RuntimeError(redact(str(exc), *secrets)) from None


class GitRepoClient:
    """
    The git half of ``forge.RepoClient``, shared by the forge clients.

    A subclass sets ``project_path``, ``default_branch``, ``repo_url``,
    ``_git_env`` (``env()`` or ``{}``) and ``_git_secrets`` (for ``redact``),
    and implements ``_open_merge_request_url`` and ``open_merge_request``.
    """

    project_path: str
    default_branch: str
    repo_url: str
    _git_env: dict[str, str]
    _git_secrets: tuple[str, ...]

    def clone(self, target_path: str) -> git.Repo:
        """
        Clone the configured repository into *target_path* and return the Repo.

        The configured target branch (``default_branch``) is checked out
        explicitly rather than the server's default HEAD: a merge request
        targets that branch, and a parent resumed after its fixture dependency
        merged must start from the branch that carries the merge.

        An empty project (no branches) gets one empty commit pushed to the
        default branch, so issue branches have a base to branch from and merge into.
        """
        url = self.repo_url
        logger.info("Cloning %s (%s) into %s …", self.project_path, self.default_branch, target_path)
        with redacted(*self._git_secrets):
            empty = not git.cmd.Git().ls_remote("--heads", url, env=self._git_env).strip()
            if empty:
                repo = git.Repo.clone_from(url, target_path, env=self._git_env)
            else:
                repo = git.Repo.clone_from(url, target_path, branch=self.default_branch, env=self._git_env)
            name = os.environ.get("NESTI_GIT_AUTHOR_NAME") or "Nesti developer"
            email = os.environ.get("NESTI_GIT_AUTHOR_EMAIL") or "nesti@yourdomain.com"
            repo.config_writer().set_value("user", "name", name).release()
            repo.config_writer().set_value("user", "email", email).release()
            if empty:
                repo.git.symbolic_ref("HEAD", f"refs/heads/{self.default_branch}")
                repo.git.commit("--allow-empty", "-m", "Initial commit")
                # raise_if_error: a refused push (protected branch) must stop the run, not branch off nothing.
                repo.remote("origin").push(
                    refspec=f"{self.default_branch}:{self.default_branch}", env=self._git_env
                ).raise_if_error()
                logger.info("Empty repository: pushed an empty initial commit to %s", self.default_branch)
        return repo

    def create_branch(self, repo: git.Repo, issue_id: int, subject: str) -> str:
        """Create and check out a feature branch. Returns the branch name."""
        slug = re.sub(r"[^a-z0-9]+", "-", subject.lower()).strip("-")[:_BRANCH_SLUG_MAX_LEN]
        branch_name = f"feature/issue-{issue_id}-{slug}"
        repo.git.checkout("-b", branch_name)
        logger.info("Created branch: %s", branch_name)
        return branch_name

    def checkout_open_branch(self, repo: git.Repo, issue_id: int) -> tuple[str, str] | None:
        """
        Check out the issue's remote ``feature/issue-<id>-*`` branch that is under an open merge
        request and return ``(branch, url)``; None when no such branch has one.  Matching the issue
        prefix, not the slug, finds the branch after a title change.  Raises when a lookup fails.
        """
        branches = repo.git.for_each_ref(
            "--format=%(refname:lstrip=3)", f"refs/remotes/origin/feature/issue-{issue_id}-*"
        ).split()
        for branch in branches:
            url = self._open_merge_request_url(branch)
            if url:
                repo.git.checkout("-b", branch, f"origin/{branch}")
                logger.info("Checked out %s under the open %s %s.", branch, forge.term("mr"), url)
                return branch, url
        return None

    def commit_and_push(
        self, repo: git.Repo, branch_name: str, message: str
    ) -> bool:
        """
        Stage all changes, commit and push to origin; False when nothing changed.

        A branch already on the remote is either under an open merge request
        (fast-forwarded when the local commit descends from the remote head, as
        after ``checkout_open_branch``; otherwise ``forge.OpenMergeRequestError``
        is raised and nothing is pushed) or left over from an earlier run
        (overwritten).  Either push is leased to the observed remote SHA.
        The push is verified by reading the remote branch back.
        """
        repo.git.add(A=True)
        if not repo.index.diff("HEAD"):
            # Nothing staged
            logger.warning("No changes to commit.")
            return False
        repo.index.commit(message)
        ref = f"refs/heads/{branch_name}"
        with redacted(*self._git_secrets):
            observed = self._remote_sha(repo, ref)
            lease = {}
            if observed:
                mr_url = self._open_merge_request_url(branch_name)
                if mr_url and not self._descends(repo, observed):
                    raise forge.OpenMergeRequestError(
                        f"Branch {branch_name} already has an open {forge.term('mr')}: {mr_url}; not pushing.",
                        mr_url,
                    )
                lease = {"force_with_lease": f"{branch_name}:{observed}"}
                if not mr_url:
                    logger.info("Overwriting leftover remote branch %s (%s).", branch_name, observed)
            repo.remote("origin").push(
                refspec=f"{branch_name}:{branch_name}", env=self._git_env, **lease
            ).raise_if_error()
            pushed = self._remote_sha(repo, ref)
        if pushed != repo.head.commit.hexsha:
            raise RuntimeError(
                f"Push of {branch_name} not applied: remote is at {pushed or 'nothing'}, "
                f"local HEAD is {repo.head.commit.hexsha}."
            )
        logger.info("Pushed branch %s to origin.", branch_name)
        return True

    @staticmethod
    def _descends(repo: git.Repo, sha: str) -> bool:
        """True when HEAD descends from *sha*; False for a commit the clone does not have."""
        try:
            return repo.is_ancestor(sha, "HEAD")
        except git.GitCommandError:
            return False

    def _remote_sha(self, repo: git.Repo, ref: str) -> str:
        """The SHA of *ref* on origin, or "" when origin has no such ref."""
        line = repo.git.ls_remote("origin", ref, env=self._git_env)
        return line.split()[0] if line else ""

    def _open_merge_request_url(self, branch_name: str) -> str | None:
        """Link of an open merge/pull request from *branch_name*, or None; raises when the lookup fails."""
        raise NotImplementedError
