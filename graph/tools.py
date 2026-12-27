"""
graph/tools.py – atomic tool functions.

Design rules (MCP compatibility):
  1. Each function takes simple typed arguments (str, int, dict, list).
  2. Each function returns a plain dict with a "success" bool and result fields.
  3. No LangGraph imports inside this file.
  4. No global state — all dependencies come from environment variables or
     arguments.  Clients are constructed per call (they are cheap: a
     requests.Session / docker handle), which keeps every tool stateless and
     directly exposable as an MCP tool.

Return shape convention (all tools follow this):

    # Success:
    {"success": True, "result": <value>}

    # Failure:
    {"success": False, "error": "<human readable message>"}

Notes
─────
• The repository client's create_branch / commit_and_push operate on a ``git.Repo``
  object.  Because MCP tools may only accept plain arguments, these wrappers
  re-open the repository from ``repo_path`` internally.

• tool_skill_fetch and tool_skill_catalog_select return ``skill_loader.Skill``
  dataclass instances in ``result`` because prompt_builder (unchanged per
  spec) consumes them by attribute.  When these tools are exposed over MCP,
  serialise with ``dataclasses.asdict`` at the transport boundary.

• tool_laravel_bootstrap and tool_starter_kit are the only tools that *write*
  into the repository besides DockerRunner.write_files.  They apply the
  templates shipped in ``templates/laravel/``, ``templates/starter/`` and
  ``templates/frontend/<preset>/``: a greenfield repository becomes a Laravel 13
  API in ``webservice/``, and a SPA-less Laravel API gains the preset's starter SPA, inside a single run.
  A Laravel for Rust backend (``NESTI_BACKEND=rust``) uses ``templates/laravel-rust/`` instead.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

import git

import auth_profile as auth_profiles
import backend_preset
from docker_runner import _PG_IDENTIFIER, APP_FACTS_MARK, DockerRunner, _pgsql_settings, remove_run_resources
from frontend_runner import FrontendRunner
import forge
from scripts import nesti_plugins, nesti_projects
from scripts.oauth import TokenStore, fetch_usage
from semantic_cache import get_semantic_memory
import issue_domain
from layer_output import condense
import project_layout
import frontend_preset
import run_claims
from rust_runner import MYSQL_UNSUPPORTED, RustRunner
from skill_catalog import catalog_status, select_skills
from skill_loader import load_skills
import stats
import starter_kit
from vector_store import get_document_memory

logger = logging.getLogger(__name__)

_ISSUE_LIST_LIMIT = 25
_REQUEST_TIMEOUT = 15  # seconds, matches the clients' own timeouts

# Directories never treated as project source during stack detection.
# ``node_modules`` is the load-bearing entry: MCP callers may pass host projects
# with installed dependencies — and Vue component libraries ship thousands of .vue/.tsx
# files.  Without pruning, every scan would report has_vue=True and the walk
# would crawl the whole dependency tree.
_STACK_SCAN_PRUNE = frozenset({
    ".git", "node_modules", "vendor", "dist", "build", ".next", "out",
    "coverage", "playwright-report", "test-results", ".nuxt", ".output",
})

# Markers that prove a layer is present even before any source file matches.
_PHP_PROJECT_FILES = ("composer.json", "composer.lock")
# Documentation gates no test layer: a change of only these files commits without a sandbox.
_DOC_SUFFIXES = (".md", ".markdown", ".rst", ".adoc")

# Laravel / OpenAPI layer markers.  Checked with direct is_file() calls rather
# than through _scan_workspace: both are fixed, known paths, and the walk must
# stay exactly as pruned as it is.
_LARAVEL_MARKER = "artisan"
_API_ROUTES_FILE = "routes/api.php"

# A written path matching this makes the OpenAPI layer applicable.  A pure
# .vue or migration change must not pay for a Scramble export.  A route file
# under routes/<dir>/ counts (api.php loads such files; a web subdir only
# costs one export), and so do the Http layers inside a domain.
_API_TOUCH_RE = re.compile(
    r"^(?:routes/api\.php$|routes/.+/[^/]+\.php$|app/(?:[^/]+/)*Http/(?:Controllers|Resources|Requests)/)"
)

# Written by the openapi recipe; storage/app is git-ignored by Laravel, so the
# route dump never lands in the MR/PR.
_ROUTE_DUMP_REL = "storage/app/nesti-routes.json"

# HTTP verbs Laravel registers implicitly; they never appear in OpenAPI.
_IMPLICIT_METHODS = frozenset({"HEAD", "OPTIONS"})

# Bootstrap templates shipped with Nesti, keyed by their repo-relative
# destination.  Scaffold mode writes all of them over the skeleton Nesti just
# created; top-up mode writes only the OpenAPI test, and only when absent.
_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates" / "laravel"

_SCAFFOLD_TEMPLATES = (
    "routes/api.php",
    # API-only GET /: JSON instead of the skeleton's welcome view, so its ExampleTest passes without views.
    "routes/web.php",
    "tests/Feature/OpenApiDocumentationTest.php",
    "database/seeders/DatabaseSeeder.php",
)
# The domain-focused scaffold (stemizer/laravel-domain-repositories): its config without the
# package's Foo/Bar examples, and the User domain's auto-bound repository pair with its test.
_DOMAIN_SCAFFOLD_TEMPLATES = (
    "config/domain_repositories.php",
    "app/Domains/User/RepositoryContract/UserRepository.php",
    "app/Domains/User/Repository/UserEloquent.php",
    "tests/Feature/UserRepositoryTest.php",
)
_MODEL_USER = "app/Models/User.php"
_DOMAIN_USER = "app/Domains/User/Models/User.php"
_DOMAIN_USER_CLASS = "App\\Domains\\User\\Models\\User"
_MODEL_USER_RE = re.compile(r"(?<![\w\\])(\\?)App\\Models\\User(?![\w\\])")
_USER_REFERENCE_DIRS = ("app", "config", "database", "routes", "tests")
# Frontend assets the skeleton ships under resources/; an API-only scaffold keeps none of them.
_FRONTEND_ASSET_SUFFIXES = (
    ".blade.php", ".css", ".scss", ".sass", ".less", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx",
    ".vue", ".svelte",
)

_PACKAGE_SCRIPTS = {"test": "vitest run"}

# The Laravel 13 skeleton does not ignore the sqlite file the sandbox creates,
# so without this the database would land in the MR/PR.  openapi.json
# is deliberately absent: it is a committed deliverable.
_GITIGNORE_LINES = ("/database/*.sqlite*", "/.phpunit.cache")

# Intake lifecycle vocabulary. Neither forge has an "in progress" or "paused"
# issue state, so the issue clients express these words as labels plus
# open/closed — the strings stay stable so every node and MCP client is
# unaffected.
_VALID_STATUSES = ("in_progress", "closed", "new", "paused")


# ─────────────────────────────────────────────────────────────────────────────
# Return-shape helpers
# ─────────────────────────────────────────────────────────────────────────────

def _ok(result) -> dict:
    return {"success": True, "result": result}


def _err(message) -> dict:
    return {"success": False, "error": str(message)}


# ─────────────────────────────────────────────────────────────────────────────
# Issue intake tools (the forge's issues)
# ─────────────────────────────────────────────────────────────────────────────

def tool_issue_get(issue_id: int) -> dict:
    """
    Fetch one issue by its project-scoped iid.
    result: {"id", "subject", "description", "iid", "state", "labels",
             "web_url", "author", "global_id"}.
    """
    try:
        return _ok(forge.issue_client().get_issue(issue_id))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_get(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_list_pending() -> dict:
    """
    List pending issues for the configured project, oldest first.
    result: list of issue dicts (possibly empty).

    Pending means: open, carrying the opt-in NESTI_ISSUE_LABEL and carrying
    neither the ``<label>::in-progress`` lock nor the ``<label>::pause`` hold.
    """
    try:
        return _ok(forge.issue_client().list_pending(limit=_ISSUE_LIST_LIMIT))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_list_pending() failed: %s", exc)
        return _err(exc)


def tool_issue_set_status(issue_id: int, status: str, note: str = "") -> dict:
    """
    Move an issue through the intake lifecycle.
    status: "in_progress" | "closed" | "new" | "paused"
    result: {"issue_id": int, "status": str}

    The vocabulary is deliberately the words the pipeline has always used;
    the forges express them as labels plus open/closed state:
      in_progress → add    <label>::in-progress (only while the issue is pending)
      closed      → remove <label>::in-progress, close, comment
      new         → remove <label>::in-progress, reopen, comment (back to the
                    pending pool, which is what makes a failed issue retryable);
                    refused for a paused issue, so a crash handler cannot undo the hold
      paused      → add    <label>::pause, remove <label>::in-progress (manual
                    hold; refused for a closed or opted-out issue)
    """
    if status not in _VALID_STATUSES:
        return _err(f"Invalid status {status!r} – expected one of {_VALID_STATUSES}.")
    try:
        client = forge.issue_client()
        if status == "in_progress":
            updated = client.lock_issue(issue_id)
        elif status == "closed":
            updated = client.close_issue(issue_id, note=note)
        elif status == "paused":
            updated = client.pause_issue(issue_id, note=note)
        else:  # "new"
            updated = client.reopen_issue(issue_id, note=note)
        if not updated:
            return _err(f"{forge.term('forge')} rejected the status update for issue #{issue_id}.")
        return _ok({"issue_id": issue_id, "status": status})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_set_status(%s, %s) failed: %s", issue_id, status, exc)
        return _err(exc)


def tool_project_layout() -> dict:
    """The orchestrator's resolved layout.json record (read-only)."""
    try:
        record = project_layout.load_layout()
        if record is None:
            return _err("layout.json not found: run nesti /arch on the orchestrator")
        identity = forge.identity()
        if record.get("gitlab_project") != identity:
            return _err(
                f"layout.json describes {record.get('gitlab_project') or 'an unrecorded project'}, "
                f"not {identity}: only the orchestrator configured for {identity} records its layout "
                "(nesti /arch)."
            )
        return _ok(record)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_project_layout() failed: %s", exc)
        return _err(exc)


def tool_project_record() -> dict:
    """
    Record the configured project as orchestrated now in state/projects.json, the host
    menu's Projects list (scripts/nesti_projects.py).  Graph-internal.

    result: the project's entry (forge, url, repository, branch, path, backend, app_mode, frontend,
    last_orchestrated); never a token.
    """
    try:
        path = str(project_layout.STATE_DIR / nesti_projects.REGISTRY_NAME)
        return _ok(nesti_projects.record(path, os.environ, orchestrated=True))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_project_record() failed: %s", exc)
        return _err(exc)


def tool_issue_create(title: str, description: str) -> dict:
    """
    Create one unlabelled issue (Nesti ignores it until handed off).
    result: {"id", "web_url", "labels"}.
    """
    if not title.strip() or not description.strip():
        return _err("title and description must be non-blank.")
    try:
        issue = forge.issue_client().create_issue(title, description)
        return _ok({"id": issue["id"], "web_url": issue["web_url"], "labels": issue["labels"]})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_create() failed: %s", exc)
        return _err(exc)


def tool_issue_resolve(issue_id: int, model: str) -> dict:
    """
    Close an open, not-opted-in issue with the note ``omp-developer / model: <model>``.
    The issue stays open when the note cannot be posted.
    result: {"issue_id", "status": "closed", "comment"}.
    """
    model = model.strip()
    if not model or "\n" in model or len(model) > 200:
        return _err("model must be one non-blank line of at most 200 characters.")
    try:
        client = forge.issue_client()
        issue = client.get_issue(issue_id)
        if issue["state"] != "opened":
            return _err(f"Issue #{issue_id} is not open.")
        if client.issue_label in issue["labels"]:
            return _err(f"Issue #{issue_id} was handed to Nesti.")
        comment = f"omp-developer / model: {model}"
        if not client.close_issue(issue_id, note=comment, require_note=True):
            return _err(f"{forge.term('forge')} rejected closing issue #{issue_id}.")
        return _ok({"issue_id": issue_id, "status": "closed", "comment": comment})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_resolve(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_handoff(issue_id: int, report: str) -> dict:
    """
    Append the rejection report to the issue and add the opt-in label.
    result: {"issue_id", "label"}.
    """
    if not report.strip():
        return _err("report must be non-blank.")
    try:
        client = forge.issue_client()
        if not client.handoff_issue(
                issue_id,
                "## Third attempt (OMP team, advised) — rejected\n\n" + report.strip()):
            return _err(f"{forge.term('forge')} rejected the hand-off of issue #{issue_id}.")
        return _ok({"issue_id": issue_id, "label": client.issue_label})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_handoff(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_notes(issue_id: int) -> dict:
    """Non-system notes of an issue, oldest first: [{"id","author","author_id","created_at","body","trusted"}]."""
    try:
        return _ok(forge.issue_client().list_notes(issue_id))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_notes(%s) failed: %s", issue_id, exc)
        return _err(exc)


_CHANGE_NOTE_RE = re.compile(r"^Nesti developer (?:opened|updated) (?:MR|PR): ")


def tool_issue_followups(issue_id: int) -> dict:
    """
    Trusted comments by anyone but Nesti posted after its latest "opened/updated MR|PR" note on
    *issue_id*, else after its first failed-run note; oldest first.  Graph-internal.
    result: list[str], [] without such a note.
    """
    try:
        client = forge.issue_client()
        user_id = client.current_user_id()
        notes = client.list_notes(issue_id)
        mine = [n for n in notes if n.get("author_id") == user_id]
        anchor = next((n["id"] for n in reversed(mine) if _CHANGE_NOTE_RE.match(n.get("body") or "")), None)
        if anchor is None:
            anchor = next((n["id"] for n in mine if forge.FAILED_RUN_RE.search(n.get("body") or "")), None)
        if anchor is None:
            return _ok([])
        return _ok([n["body"].strip() for n in notes
                    if n.get("trusted") is True and n.get("author_id") != user_id and n["id"] > anchor
                    and (n.get("body") or "").strip()])
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_followups(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_domain_answer(issue_id: int, options: list[str]) -> dict:
    """
    The domains a human named in reply to Nesti's latest domain question on
    *issue_id*.  Graph-internal.  result: list[str], [] = no answer.
    """
    try:
        client = forge.issue_client()
        return _ok(issue_domain.answer(client.list_notes(issue_id), client.current_user_id(), options))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_domain_answer(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_ask_domain(issue_id: int, options: list[str]) -> dict:
    """
    Post the domain question on *issue_id* and pause it, both verified.
    Graph-internal.  result: {"issue_id": int, "options": list[str]}.
    """
    try:
        issue_domain.ask(forge.issue_client(), issue_id, options)
        return _ok({"issue_id": issue_id, "options": options})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_ask_domain(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_scaffold_answer(issue_id: int) -> dict:
    """
    The API skeleton a human chose in reply to Nesti's latest scaffold question on
    *issue_id*.  Graph-internal.  result: "default" | "domain", "" = no answer.
    """
    try:
        client = forge.issue_client()
        chosen = issue_domain.answer(client.list_notes(issue_id), client.current_user_id(),
                                     list(issue_domain.SCAFFOLD_VARIANTS), issue_domain.SCAFFOLD_QUESTION)
        return _ok(issue_domain.SCAFFOLD_VARIANTS[chosen[0]] if chosen else "")
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_scaffold_answer(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_ask_scaffold(issue_id: int) -> dict:
    """
    Post the greenfield scaffold question on *issue_id* and pause it, both verified.
    Graph-internal.  result: {"issue_id": int, "options": list[str]}.
    """
    try:
        options = list(issue_domain.SCAFFOLD_VARIANTS)
        issue_domain.ask(forge.issue_client(), issue_id, options, issue_domain.SCAFFOLD_QUESTION)
        return _ok({"issue_id": issue_id, "options": options})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_ask_scaffold(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_pause_with_note(issue_id: int, note: str) -> dict:
    """
    Post *note* on *issue_id* (read back) and pause it (verified).  Graph-internal.

    For a refusal that is not a question: reconcile never lifts this pause.
    result: {"issue_id": int, "status": "paused"}.
    """
    try:
        client = forge.issue_client()
        client.post_note(issue_id, note)
        if not client.pause_issue(issue_id):
            return _err(f"issue #{issue_id} was not paused after the note")
        return _ok({"issue_id": issue_id, "status": "paused"})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_pause_with_note(%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_issue_reconcile_questions() -> dict:
    """
    Resume answered domain and scaffold questions and re-ask unmatched replies.  Graph-internal.

    result: {"resumed": [iid], "asked": [iid], "waiting": [iid], "errors": [{"issue_id", "error"}]}
    success=False only when the issues or the token user could not be read.
    """
    try:
        return _ok(issue_domain.reconcile(forge.issue_client()))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_reconcile_questions() failed: %s", exc)
        return _err(exc)


def tool_issue_swap_poll_heartbeat(value: str) -> dict:
    """
    Write this poller's heartbeat to the project and return the previous one.  Graph-internal.

    result: {"previous": str | None}
    """
    try:
        return _ok({"previous": forge.issue_client().swap_poll_heartbeat(value)})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_swap_poll_heartbeat() failed: %s", exc)
        return _err(exc)


RESTART_NOTE = "Nesti was restarted while working on this issue; it is back in the queue."


def tool_issue_record_claim(issue_id: int, instance: str, run_id: str, workspace: str = "") -> dict:
    """
    Record the orchestrator's own lock on *issue_id* with its *workspace* (run_claims).  Graph-internal.

    result: {"recorded": True}; success False without Redis.
    """
    if run_claims.record(issue_id, instance, run_id, workspace):
        return _ok({"recorded": True})
    return _err(f"run claim for issue #{issue_id} not recorded (Redis unavailable)")


def tool_issue_drop_claim(issue_id: int) -> dict:
    """
    Delete the run claim on *issue_id* unconditionally: the run keeps the lock on purpose
    (a hold for a human), so a restart must not recover it.  Graph-internal.

    result: {"dropped": True}; success False without Redis.
    """
    if run_claims.delete(issue_id):
        return _ok({"dropped": True})
    return _err(f"run claim for issue #{issue_id}: claim not deleted (Redis)")


def tool_issue_release_claim(issue_id: int) -> dict:
    """
    Delete the run claim on *issue_id* once the issue no longer carries the lock.  Graph-internal.

    result: {"released": bool, "reason": str}. No claim → no forge call. A still-locked
    issue keeps its claim, so a lock the run failed to drop is recovered at the next start.
    """
    try:
        if run_claims.get(issue_id) is None:
            return _ok({"released": False, "reason": "no claim"})
        client = forge.issue_client()
        if client.in_progress_label in (client.get_issue(issue_id).get("labels") or []):
            return _ok({"released": False, "reason": "the issue is still locked"})
        if not run_claims.delete(issue_id):
            return _err(f"run claim for issue #{issue_id} not deleted")
        return _ok({"released": True, "reason": "lock gone"})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_release_claim(%s) failed: %s", issue_id, exc)
        return _err(exc)


def _dead_workspace(issue_id: int, raw: object) -> Path | None:
    """The recorded workspace of a dead run when it is ``<tmp>/ai-dev-<issue_id>-*`` itself, else None."""
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    tmp = Path(tempfile.gettempdir()).resolve()
    if (not path.is_absolute() or path.is_symlink() or path.resolve().parent != tmp
            or not re.fullmatch(rf"ai-dev-{issue_id}-[A-Za-z0-9_]+", path.name) or not path.is_dir()):
        return None
    return path.resolve()


def _clean_dead_run(issue_id: int, claim: dict, errors: list[str]) -> dict:
    """Remove a dead run's labelled sandboxes and its validated workspace; failures go to *errors*."""
    cleaned = {"workspace": False, "sandboxes": 0}
    if claim.get("run_id"):
        try:
            cleaned["sandboxes"] = remove_run_resources(str(claim["run_id"]))
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(f"#{issue_id}: sandbox cleanup failed: {exc}")
    raw = claim.get("workspace")
    if not raw or not os.path.lexists(str(raw)):
        return cleaned  # none recorded, or already gone
    workspace = _dead_workspace(issue_id, raw)
    if workspace is None:
        errors.append(f"#{issue_id}: workspace {raw!r} refused (not {tempfile.gettempdir()}/ai-dev-{issue_id}-*)")
        return cleaned
    shutil.rmtree(workspace, ignore_errors=True)
    cleaned["workspace"] = not workspace.exists()
    return cleaned


def tool_issue_recover_claims(instance: str = "") -> dict:
    """
    Return every issue the orchestrator locked and never finished to the pending pool.  Graph-internal.

    A claim recorded by *instance* (the calling orchestrator itself) is never touched.

    For each recorded claim: a still-locked issue is unlocked with RESTART_NOTE (the
    verified reopen; no failed-run marker) and its claim deleted; an unlocked issue's
    claim is deleted without a forge write; a failed unlock keeps the claim.
    Locks without a claim (MCP clients) are never touched. Each deleted (dead) claim's
    leftovers go too: containers and networks labelled ``nesti.run=<its run_id>`` and
    its workspace when it is ``<tmp>/ai-dev-<issue_id>-*`` itself; cleanup failures are
    reported in errors and never block the release.
    result: {"released": [{issue_id, instance, t, cleaned}], "dropped": [{issue_id, cleaned}],
    "errors": [str]} with cleaned = {"workspace": bool, "sandboxes": int}.
    """
    try:
        recorded = run_claims.claims()
        if recorded is None:
            return _err("run claims unavailable (Redis unavailable)")
        released: list[dict] = []
        dropped: list[dict] = []
        errors: list[str] = []
        recorded = {iid: claim for iid, claim in recorded.items()
                    if not instance or claim.get("instance") != instance}
        client = forge.issue_client() if recorded else None
        for issue_id, claim in sorted(recorded.items()):
            try:
                locked = client.in_progress_label in (client.get_issue(issue_id).get("labels") or [])
                if locked and not client.reopen_issue(issue_id, note=RESTART_NOTE):
                    errors.append(f"#{issue_id}: the lock could not be released")
                    continue
            except Exception as exc:  # pylint: disable=broad-except
                errors.append(f"#{issue_id}: {exc}")
                continue
            run_claims.delete(issue_id)
            cleaned = _clean_dead_run(issue_id, claim, errors)
            if locked:
                released.append({"issue_id": issue_id, "instance": claim.get("instance", "unknown"),
                                 "t": claim.get("t"), "cleaned": cleaned})
            else:
                dropped.append({"issue_id": issue_id, "cleaned": cleaned})
        return _ok({"released": released, "dropped": dropped, "errors": errors})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_issue_recover_claims() failed: %s", exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# GitLab tools
# ─────────────────────────────────────────────────────────────────────────────

def tool_gitlab_clone(target_path: str) -> dict:
    """Clone the configured repository into target_path.  result: {"repo_path": str, "head_sha": str}."""
    try:
        repo = forge.repo_client().clone(target_path)
        return _ok({"repo_path": target_path, "head_sha": repo.head.commit.hexsha})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_gitlab_clone(%s) failed: %s", target_path, exc)
        return _err(exc)


def tool_gitlab_create_branch(repo_path: str, issue_id: int, subject: str) -> dict:
    """Create and checkout a feature branch.  result: {"branch_name": str}."""
    try:
        repo = git.Repo(repo_path)
        branch_name = forge.repo_client().create_branch(repo, issue_id, subject)
        return _ok({"branch_name": branch_name})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_gitlab_create_branch(%s) failed: %s", repo_path, exc)
        return _err(exc)


def tool_gitlab_open_branch(repo_path: str, issue_id: int) -> dict:
    """
    Check out the issue's branch under an open MR/PR (a revision run).  Graph-internal.
    result: {"branch_name": str, "mr_url": str}; both "" when no issue branch has one.
    """
    try:
        found = forge.repo_client().checkout_open_branch(git.Repo(repo_path), issue_id)
        branch_name, mr_url = found or ("", "")
        return _ok({"branch_name": branch_name, "mr_url": mr_url})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_gitlab_open_branch(%s) failed: %s", repo_path, exc)
        return _err(exc)


def tool_gitlab_commit_and_push(repo_path: str, branch_name: str, message: str) -> dict:
    """
    Stage all, commit, push.  result: {"pushed": bool}.

    ``pushed`` is False (with success=True) when there was nothing to commit –
    the tool executed correctly, the repository simply had no changes.
    """
    try:
        repo = git.Repo(repo_path)
        pushed = forge.repo_client().commit_and_push(repo, branch_name, message)
        return _ok({"pushed": pushed})
    except forge.OpenMergeRequestError as exc:
        logger.warning("tool_gitlab_commit_and_push(%s) stopped: %s", branch_name, exc)
        return {**_err(exc), "mr_url": exc.url}
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_gitlab_commit_and_push(%s) failed: %s", branch_name, exc)
        return _err(exc)


def tool_gitlab_open_mr(branch_name: str, issue_id: int, subject: str, description: str) -> dict:
    """
    Open a Merge Request (GitLab) or Pull Request (GitHub); one already open for the branch gets
    *description* instead.  result: {"mr_url": str, "mr": dict}.
    """
    try:
        mr = forge.repo_client().open_merge_request(
            branch_name=branch_name,
            issue_id=issue_id,
            subject=subject,
            description=description,
        )
        if mr is None:
            return _err(f"{forge.term('forge')} refused to open a {forge.term('merge_request')} "
                        f"for branch {branch_name!r}.")
        return _ok({"mr_url": mr.get("web_url", ""), "mr": mr})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_gitlab_open_mr(%s) failed: %s", branch_name, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Docker tool
# ─────────────────────────────────────────────────────────────────────────────

def tool_docker_run_tests(workspace_path: str) -> dict:
    """
    Run the backend tests in the Docker sandbox: PHPUnit, or cargo fmt + clippy + test for a
    Laravel for Rust app.  result: {"passed": bool, "output": str}.

    DockerRunner.run_tests never raises (it catches internally), so failures
    of the *test suite* surface as passed=False with success=True; only an
    unexpected error constructing/driving the Docker client yields success=False.
    """
    try:
        # A Cargo.toml the coder broke detects as nothing: the installed backend's runner then reports it.
        kind = backend_preset.detect(Path(workspace_path)) or backend_preset.current().key
        passed, output = (RustRunner() if kind == "rust" else DockerRunner()).run_tests(workspace_path)
        return _ok({"passed": passed, "output": output})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_docker_run_tests(%s) failed: %s", workspace_path, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Stack detection
# ─────────────────────────────────────────────────────────────────────────────

def _scan_workspace(workspace_path: str, suffixes: tuple[str, ...] = (".vue",)) -> tuple[list[str], bool]:
    """
    Walk *workspace_path* once, pruning generated and vendored trees.

    Returns ``(vue_files, has_php)`` where *vue_files* are the repo-relative paths
    ending in one of *suffixes* (the preset's component files)
    and *has_php* is True when the workspace contains PHP sources or a Composer
    project file.
    """
    root = Path(workspace_path)
    vue_files: list[str] = []
    has_php = False

    for dirpath, dirnames, filenames in os.walk(workspace_path):
        # In-place mutation is what makes os.walk skip these subtrees.
        dirnames[:] = [d for d in dirnames if d not in _STACK_SCAN_PRUNE]
        for filename in filenames:
            if filename.endswith(suffixes):
                vue_files.append(str(Path(dirpath, filename).relative_to(root)))
            elif not has_php and (
                filename.endswith(".php") or filename in _PHP_PROJECT_FILES
            ):
                has_php = True

    return sorted(vue_files), has_php


def _touches_api(written_files: "list[str] | None") -> bool:
    """
    True when the last code attempt changed the API surface.

    ``None`` means "caller does not know" — every MCP client and any unit test
    that omits the argument — and gets the conservative answer, True, so the
    document is verified rather than silently skipped.  An empty list means
    "nothing was written", which genuinely cannot touch the API.
    """
    if written_files is None:
        return True
    for raw in written_files:
        path = raw.replace("\\", "/").lstrip("./")
        if _API_TOUCH_RE.match(path):
            return True
    return False


def _under(files: "list[str] | None", folder: str) -> "list[str] | None":
    """*files* inside *folder*, relative to it; ``None`` stays ``None``."""
    if files is None or folder == ".":
        return files
    prefix = folder + "/"
    return [
        p[len(prefix):] for p in (f.replace("\\", "/").removeprefix("./") for f in files)
        if p.startswith(prefix)
    ]


def _is_documentation(path: str, backend_dir: str, frontend_dir: str) -> bool:
    """
    A documentation file: ``_DOC_SUFFIXES`` anywhere; a ``.txt`` only at the repository,
    backend or frontend root or under a ``docs`` folder, and never ``requirements*.txt``
    (``public/robots.txt`` is served content).
    """
    lowered = path.lower()
    if lowered.endswith(_DOC_SUFFIXES):
        return True
    if not lowered.endswith(".txt"):
        return False
    pure = PurePosixPath(path.replace("\\", "/").removeprefix("./"))
    if pure.name.lower().startswith("requirements"):
        return False
    parent = pure.parent.as_posix()
    roots = {".", (backend_dir or ".").strip("/") or ".", (frontend_dir or ".").strip("/") or "."}
    return parent in roots or "docs" in (part.lower() for part in pure.parent.parts)


def tool_detect_stack(
    workspace_path: str,
    written_files: "list[str] | None" = None,
    backend_dir: str = ".",
    frontend_dir: str = "",
) -> dict:
    """
    Determine which test layers apply to the code in workspace_path.

    result: {"stack": str, "has_vue": bool, "has_php": bool,
             "run_phpunit": bool, "run_frontend": bool, "vue_files": list[str],
             "source": str, "is_laravel": bool, "has_api_routes": bool,
             "run_openapi": bool}

    ``stack`` is one of:
      "php"       – PHP sources or a Composer project, no SPA component files
      "rust"      – a Laravel for Rust app (NESTI_BACKEND=rust), no SPA component files;
                    ``has_php`` is then False and ``run_phpunit`` gates cargo test
      the preset's stack ("vue" | "react") – the preset's component files
                    (.vue, or .tsx/.jsx) in the SPA and no PHP in the backend folder
      "fullstack" – both layers present
      "unknown"   – neither detected (empty or non-code change)

    ``stack`` describes the repository; the three ``run_*`` gates describe
    *this change* (*written_files*, the paths the last attempt wrote):

    ``run_frontend`` gates Vitest → Playwright: the SPA has the preset's
    component files and the change touched the SPA folder.  A backend change in
    a repository that merely contains such files never starts two Node containers.

    ``run_phpunit`` gates the PHP layer: the change touched the backend folder,
    or the frontend layers do not run — so no code change (a change in a
    repository without an SPA, a root config file) reaches commit untested.

    Documentation files (``_is_documentation``: README.md, docs/notes.txt, …) count
    for no side: a non-empty change of documentation only runs no layer at all; an
    empty change still runs PHPUnit.

    ``run_openapi`` is the same kind of gate for the Scramble layer and needs
    all three of: a Laravel app (``artisan``), a registered API surface
    (``routes/api.php``), and a change that actually touched that surface.
    Exporting the document for a change to SPA component files or migrations
    only would add a slow container to every attempt.  It never runs for Laravel
    for Rust, which has no exporter.

    Omitting *written_files* (MCP callers) yields the conservative answer for
    all three gates: every layer the repository supports runs.

    *backend_dir* is the Laravel folder ("." = root); *frontend_dir* the SPA
    folder ("" = no SPA). A frontend inside the Laravel app is refused.

    Detection is automatic; set NESTI_STACK to the backend's stack (php or rust) / the active preset's stack
    (vue or react) / fullstack to pin the *stack* when a repository's layout
    misleads the scan.  NESTI_STACK never
    pins the Laravel markers: those are two cheap is_file() checks that cannot
    be misled.
    """
    try:
        if frontend_dir in (".", "./"):
            return _err("frontend_dir '.' (a frontend inside the Laravel app) is not supported")
        root = Path(workspace_path)
        backend = root / backend_dir
        kind = backend_preset.current()
        is_laravel = kind.is_app(backend)
        has_api_routes = (backend / kind.api_routes).is_file()
        code_files = None if written_files is None else [
            f for f in written_files if not _is_documentation(f, backend_dir, frontend_dir)]
        backend_files = _under(code_files, backend_dir)
        if backend_dir == "." and frontend_dir and backend_files is not None:
            # A root backend's SPA (.frontend/) is the frontend side, never a backend change.
            backend_files = [f for f in backend_files
                             if not f.replace("\\", "/").removeprefix("./").startswith(frontend_dir + "/")]
        frontend_files = _under(code_files, frontend_dir) if frontend_dir else []
        run_openapi = kind.openapi and is_laravel and has_api_routes and _touches_api(backend_files)

        override = os.environ.get("NESTI_STACK", "auto").strip().lower()
        preset = frontend_preset.current()
        valid_stacks = (kind.stack, preset.stack, "fullstack")
        if override in valid_stacks:
            stack, source, vue_files = override, "override", []
            has_vue = stack in (preset.stack, "fullstack")
            has_backend = stack in (kind.stack, "fullstack")
        elif override not in ("", "auto"):
            return _err(
                f"Invalid NESTI_STACK={override!r} – expected 'auto' or one of {valid_stacks}."
            )
        else:
            has_backend = is_laravel if kind.key == "rust" else _scan_workspace(str(backend))[1]
            vue_files = [
                f"{frontend_dir}/{f}"
                for f in _scan_workspace(str(root / frontend_dir), preset.component_suffixes)[0]
            ] if frontend_dir else []
            has_vue = bool(vue_files)
            stack = (("fullstack" if has_backend else preset.stack) if has_vue
                     else (kind.stack if has_backend else "unknown"))
            source = "auto"

        touches_backend = code_files is None or bool(backend_files)
        touches_frontend = bool(frontend_dir) and (code_files is None or bool(frontend_files))
        run_frontend = has_vue and touches_frontend
        docs_only = bool(written_files) and code_files == []
        run_phpunit = touches_backend or not (run_frontend or docs_only)
        return _ok({
            "stack": stack,
            "has_vue": has_vue,
            "has_php": has_backend and kind.key == "php",
            "run_phpunit": run_phpunit,
            "run_frontend": run_frontend,
            "vue_files": vue_files,
            "source": source,
            "is_laravel": is_laravel,
            "has_api_routes": has_api_routes,
            "run_openapi": run_openapi,
        })
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_detect_stack(%s) failed: %s", workspace_path, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Laravel bootstrap
# ─────────────────────────────────────────────────────────────────────────────

def _has_scramble(root: Path) -> bool:
    """True when dedoc/scramble is already part of the repository."""
    if (root / "config" / "scramble.php").is_file():
        return True
    composer = root / "composer.json"
    if composer.is_file():
        try:
            return "dedoc/scramble" in composer.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            logger.warning("Could not read composer.json: %s", exc)
    return False


def _apply_templates(
    repo_path: str, names: tuple[str, ...], overwrite: bool, source_dir: Path = _TEMPLATES_DIR
) -> list[str]:
    """Copy bootstrap templates into the repository.  Returns the paths written."""
    applied: list[str] = []
    for rel in names:
        source = source_dir / rel
        if not source.is_file():
            raise FileNotFoundError(f"bootstrap template missing: {source}")
        dest = Path(repo_path, rel)
        if dest.exists() and not overwrite:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        applied.append(rel)
    return applied


def _merge_package_json(repo_path: str) -> list[str]:
    """
    Merge Nesti's frontend dependencies into the repository's package.json.

    Merging, never replacing: only absent keys are added, so the Laravel
    skeleton's own ``vite``/``laravel-vite-plugin``/``tailwindcss`` entries and
    a foreign repository's dependencies are never touched.
    """
    path = Path(repo_path, "package.json")
    data: dict = {}
    indent = 4
    if path.is_file():
        raw = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw) or {}
        except Exception as exc:  # pylint: disable=broad-except
            raise ValueError(f"package.json is not valid JSON: {exc}") from exc
        # Keep a foreign repository's indentation so the MR/PR diff stays minimal.
        if match := re.search(r"\n( +)\"", raw):
            indent = len(match.group(1))

    if data.get("type") != "module":
        # Adding "type": "module" to a foreign SPA would reinterpret every
        # existing .js file, so the SPA top-up only warns.
        logger.warning(
            'package.json has no "type": "module" – the ESM vitest/playwright '
            "configs added by the SPA top-up may fail to load."
        )

    changed: list[str] = []
    preset = frontend_preset.current()
    for section, wanted in (
        ("dependencies", preset.package_dependencies),
        ("devDependencies", preset.package_dev_dependencies),
        ("scripts", _PACKAGE_SCRIPTS),
    ):
        bucket = data.setdefault(section, {})
        for key, value in wanted.items():
            if key not in bucket:
                # Mantine peers pin each other exactly: an added @mantine/* follows the SPA's @mantine/core.
                if key.startswith("@mantine/"):
                    value = data.get("dependencies", {}).get("@mantine/core") or value
                bucket[key] = value
                changed.append(f"{section}.{key}")

    path.write_text(json.dumps(data, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")
    return changed


def _append_gitignore(repo_path: str) -> list[str]:
    """Append the missing Nesti .gitignore lines.  Returns the lines added."""
    path = Path(repo_path, ".gitignore")
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    present = {line.strip() for line in existing.splitlines()}
    missing = [line for line in _GITIGNORE_LINES if line not in present]
    if not missing:
        return []
    separator = "" if (not existing or existing.endswith("\n")) else "\n"
    path.write_text(existing + separator + "\n".join(missing) + "\n", encoding="utf-8")
    return missing


def _env_value(text: str, key: str) -> str | None:
    """The first uncommented ``KEY=`` value of a dotenv *text*, quotes and inline comment stripped."""
    match = re.search(rf"^[ \t]*{key}[ \t]*=(.*)$", text, re.MULTILINE)
    if not match:
        return None
    return re.sub(r"\s+#.*$", "", match.group(1)).strip().strip("'\"")


def _set_phpunit_env(text: str, key: str, value: str) -> str:
    """*text* with its uncommented ``<env name="key">`` set to *value*; added inside ``<php>`` when absent."""
    comments = [m.span() for m in re.finditer(r"<!--.*?-->", text, re.DOTALL)]

    def live(pattern: str, flags: int = 0) -> "re.Match | None":
        return next((m for m in re.finditer(pattern, text, flags)
                     if not any(start <= m.start() < end for start, end in comments)), None)

    entry = live(rf'(<env\s+name="{key}"\s+value=")[^"]*"')
    if entry:
        return text[:entry.end(1)] + value + text[entry.end() - 1:]
    line = f'<env name="{key}" value="{value}"/>'
    closing = live(r"^([ \t]*)</php>", re.MULTILINE)
    if closing:
        return text[:closing.start()] + f"{closing.group(1)}    {line}\n" + text[closing.start():]
    root = live(r"^([ \t]*)</phpunit>", re.MULTILINE)
    if not root:
        return text
    indent = root.group(1)
    block = f"{indent}    <php>\n{indent}        {line}\n{indent}    </php>\n"
    return text[:root.start()] + block + text[root.start():]


def _align_phpunit_database(app_root: Path) -> str:
    """
    Point phpunit.xml at a separate PostgreSQL database when the app runs on pgsql.

    The driver is ``.env.example``'s DB_CONNECTION (else config/database.php's
    default); mysql/mariadb/sqlite apps are left alone because the PHPUnit
    sandbox forces sqlite for them.  A phpunit.xml already on pgsql is never
    touched.  The database is ``<DB_DATABASE>_test`` (else ``testing``), served
    by docker_runner's postgres sidecar.  Text edits only, formatting kept.
    Returns the database name set, or "" when nothing changed.
    """
    env_file = app_root / ".env.example"
    env = env_file.read_text(encoding="utf-8", errors="replace") if env_file.is_file() else ""
    driver = _env_value(env, "DB_CONNECTION")
    if driver is None:
        config = app_root / "config" / "database.php"
        found = re.search(r"env\(\s*['\"]DB_CONNECTION['\"]\s*,\s*['\"]([^'\"]+)['\"]",
                          config.read_text(encoding="utf-8", errors="replace")) if config.is_file() else None
        driver = found.group(1) if found else ""
    if driver != "pgsql":
        return ""
    target = next((app_root / name for name in ("phpunit.xml", "phpunit.xml.dist")
                   if (app_root / name).is_file()), None)
    if target is None or _pgsql_settings(str(app_root)) is not None:
        return ""
    base = _env_value(env, "DB_DATABASE") or ""
    database = f"{base}_test" if base and _PG_IDENTIFIER.fullmatch(f"{base}_test") else "testing"
    original = target.read_text(encoding="utf-8")
    text = _set_phpunit_env(_set_phpunit_env(original, "DB_CONNECTION", "pgsql"), "DB_DATABASE", database)
    if text == original:
        return ""
    target.write_text(text, encoding="utf-8")
    return database


def _strip_frontend_assets(root: Path) -> int:
    """
    Delete the skeleton's frontend assets (Blade views, CSS, JS, …) under resources/
    and prune the emptied folders; returns the number of files removed.  An empty
    resources/views/.gitkeep stays: ``view:cache`` (and ``optimize``) fails without
    the views folder.
    """
    resources = root / "resources"
    removed = 0
    if resources.is_dir():
        # Reverse lexical order visits a folder's contents before the folder itself.
        for path in sorted(resources.rglob("*"), reverse=True):
            if path.is_file() and path.name.lower().endswith(_FRONTEND_ASSET_SUFFIXES):
                path.unlink()
                removed += 1
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    views = resources / "views"
    views.mkdir(parents=True, exist_ok=True)
    (views / ".gitkeep").touch()
    return removed


def _rewrite_user_references(files) -> list[Path]:
    """Point every ``App\\Models\\User`` reference in *files* at the User domain; returns the files changed."""
    changed: list[Path] = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        updated = _MODEL_USER_RE.sub(lambda m: m.group(1) + _DOMAIN_USER_CLASS, text)
        if updated != text:
            path.write_text(updated, encoding="utf-8")
            changed.append(path)
    return changed


def _domain_user_model(text: str) -> str:
    """
    The skeleton's ``App\\Models\\User`` source moved into the User domain namespace, its
    factory named with ``#[UseFactory]`` (Laravel guesses factories only for app/Models).
    Raises ValueError when the namespace or the class declaration is missing.
    """
    text, count = re.subn(r"^namespace\s+App\\Models\s*;", "namespace App\\\\Domains\\\\User\\\\Models;",
                          text, count=1, flags=re.MULTILINE)
    declaration = re.search(r"^(?:final\s+|abstract\s+)?class\s+User\b", text, re.MULTILINE)
    if not count or not declaration:
        raise ValueError("app/Models/User.php has no App\\Models namespace or no class User")
    if "#[UseFactory(" not in text:
        text = text[:declaration.start()] + "#[UseFactory(UserFactory::class)]\n" + text[declaration.start():]
    imports = list(re.finditer(r"^use\s+[\w\\]+(?:\s+as\s+\w+)?\s*;[ \t]*$", text[:declaration.start()],
                               re.MULTILINE))
    missing = [f"use {name};" for name in ("Database\\Factories\\UserFactory",
                                           "Illuminate\\Database\\Eloquent\\Attributes\\UseFactory")
               if not re.search(rf"^use\s+{re.escape(name)}\s*;", text, re.MULTILINE)]
    if missing:
        anchor = imports[-1].end() if imports else re.search(r"^namespace[^;]*;", text, re.MULTILINE).end()
        text = text[:anchor] + "".join(f"\n{line}" for line in missing) + text[anchor:]
    return text


def _factory_with_model(text: str) -> str:
    """UserFactory *text* with an explicit ``$model`` (its name no longer resolves to the User domain)."""
    if re.search(r"protected\s+\$model\b", text):
        return text
    opening = re.search(r"^class\s+UserFactory\b[^{]*\{", text, re.MULTILINE)
    if not opening:
        raise ValueError("database/factories/UserFactory.php has no class UserFactory")
    model = (
        "\n    /**\n     * The model this factory builds.\n     *\n"
        f"     * @var class-string<\\{_DOMAIN_USER_CLASS}>\n     */\n"
        f"    protected $model = \\{_DOMAIN_USER_CLASS}::class;\n"
    )
    return text[:opening.end()] + model + text[opening.end():]


def _move_user_to_domain(root: Path) -> Path:
    """
    Move the skeleton's User into the stemizer/laravel-domain-repositories layout
    (app/Domains/User/Models/User.php), give UserFactory an explicit model, point every
    ``App\\Models\\User`` reference under app/, config/, database/, routes/ and tests/ at
    it, and remove the emptied app/Models.  Validates before writing; returns the new path.
    """
    source, target = root / _MODEL_USER, root / _DOMAIN_USER
    factory = root / "database/factories/UserFactory.php"
    user_text = _domain_user_model(source.read_text(encoding="utf-8"))
    factory_text = _factory_with_model(factory.read_text(encoding="utf-8")) if factory.is_file() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(user_text, encoding="utf-8")
    source.unlink()
    if not any(source.parent.iterdir()):
        source.parent.rmdir()
    if factory_text is not None:
        factory.write_text(factory_text, encoding="utf-8")
    _rewrite_user_references(path for folder in _USER_REFERENCE_DIRS
                             for path in sorted((root / folder).rglob("*.php")))
    return target


def _top_up_spa(spa_path: str) -> tuple[list[str], list[str]]:
    """
    Add the preset's absent test-runner wiring to the SPA at *spa_path*, never overwriting a file
    except an unmodified vitest.config.js an earlier Nesti wrote.

    Returns (files written, prefixed with the SPA folder's name; package.json keys added).
    """
    preset = frontend_preset.current()
    applied: list[str] = []
    vitest_config = Path(spa_path, "vitest.config.js")
    if (vitest_config.is_file() and hashlib.sha256(vitest_config.read_bytes()).hexdigest()
            in preset.superseded_vitest_configs):
        shutil.copyfile(preset.topup_dir / "vitest.config.js", vitest_config)
        applied.append(f"{Path(spa_path).name}/vitest.config.js")
    applied += [
        f"{Path(spa_path).name}/{rel}" for rel in _apply_templates(
            spa_path, preset.topup_files, overwrite=False, source_dir=preset.topup_dir,
        )
    ]
    return applied, _merge_package_json(spa_path)


def _rust_bootstrap(repo_path: str, spa_path: str, domain_focused: bool) -> dict:
    """``tool_laravel_bootstrap`` for a Laravel for Rust backend; an existing app only gets its SPA topped up."""
    root = Path(repo_path)
    if backend_preset.detect(root) == "rust":
        if backend_preset.database_driver(root) == "mysql":
            return _err(MYSQL_UNSUPPORTED)
        applied, package = _top_up_spa(spa_path) if spa_path else ([], [])
        notes = ["added " + ", ".join(applied)] if applied else []
        if package:
            notes.append(f"added {len(package)} package.json key(s)")
        return _ok({"created": False, "mode": "top-up", "reason": "; ".join(notes) or "already fully wired",
                    "output": ""})
    if any((root / name).exists() for name in ("composer.json", _LARAVEL_MARKER, "Cargo.toml")):
        return _err("not a Laravel for Rust app and not greenfield")
    if domain_focused:
        return _err("the domain focused blank project is PHP only")
    root.mkdir(parents=True, exist_ok=True)
    passed, output = RustRunner().run_bootstrap(repo_path)
    if not passed:
        return _err(f"Laravel for Rust skeleton bootstrap failed:\n{output}")
    if backend_preset.detect(root) != "rust":
        return _err(f"bootstrap reported success but no Laravel for Rust app appeared in the repository:\n{output}")
    return _ok({
        "created": True,
        "mode": "scaffold",
        "reason": f"API-only Laravel for Rust {backend_preset.RUST_RELEASE} skeleton scaffolded",
        "output": output,
    })


def tool_laravel_bootstrap(repo_path: str, spa_path: str = "", domain_focused: bool = False) -> dict:
    """
    Make *repo_path* a Laravel 13 API with Scramble (plus the test-runner wiring
    of its frontend, when it has one).

    result: {"created": bool, "mode": str, "reason": str, "output": str}

    Exactly three outcomes:

    • greenfield (no artisan, no composer.json) → mode "scaffold".  Creates
      *repo_path*, runs ``composer create-project laravel/laravel`` +
      ``install:api`` (Sanctum) + ``composer require dedoc/scramble
      spatie/laravel-permission`` in the PHP sandbox, removes the skeleton's
      frontend assets under resources/, then writes the API templates (a JSON
      ``GET /`` in routes/web.php) and the spatie seed data over the skeleton
      (Nesti created those files seconds earlier, so overwriting is safe), a
      README.md when absent, the HasApiTokens/HasRoles traits on User, and
      appends .gitignore.  No Vue: the skeleton's own package.json/vite.config.js
      stay as they are.  *domain_focused* (the greenfield scaffold question's
      second option) also requires stemizer/laravel-domain-repositories, writes
      its config without example domains plus the User domain's repository
      contract, Eloquent implementation and test, and moves User to
      app/Domains/User/Models with every reference updated.

    • existing Laravel app (artisan present) → mode "top-up".  Never overwrites
      a file the repository already has: installs Scramble only when absent and
      writes the Scramble wiring test when absent.  routes/** is never touched.
      A pgsql app's phpunit.xml is pointed at a separate test database.

    • non-Laravel PHP project (composer.json without artisan) → success=False.
      Scaffolding a Laravel skeleton over a foreign application would destroy
      it, so this is reported as the configuration error it is.

    NESTI_BACKEND=rust, or a folder that already holds a Laravel for Rust app,
    takes the same three outcomes through ``_rust_bootstrap``: no PHP skeleton
    is ever copied over a Rust app.

    *spa_path* (*repo_path* is the Laravel API folder) also tops up the SPA
    folder with the absent vitest.config.js, vitest.setup.js (jsdom polyfills
    for matchMedia/ResizeObserver) and playwright.config.js plus missing
    package.json keys; an unmodified vitest.config.js an earlier Nesti wrote
    is upgraded in place so it loads the setup file.
    """
    try:
        root = Path(repo_path)
        if backend_preset.current().key == "rust" or backend_preset.detect(root) == "rust":
            return _rust_bootstrap(repo_path, spa_path, domain_focused)
        has_artisan = (root / _LARAVEL_MARKER).is_file()
        has_composer = (root / "composer.json").is_file()

        if not has_artisan and has_composer:
            return _err(
                "repository has composer.json but no artisan: not a Laravel app "
                "and not greenfield"
            )

        if not has_artisan and not spa_path:
            root.mkdir(parents=True, exist_ok=True)
            passed, output = DockerRunner().run_bootstrap(repo_path, domain_focused=domain_focused)
            if not passed:
                return _err(f"Laravel skeleton bootstrap failed:\n{output}")
            if not (root / _LARAVEL_MARKER).is_file():
                return _err(
                    "bootstrap reported success but no artisan file appeared in "
                    f"the repository:\n{output}"
                )
            stripped = _strip_frontend_assets(root)
            applied = _apply_templates(repo_path, _SCAFFOLD_TEMPLATES, overwrite=True)
            applied += _apply_templates(repo_path, starter_kit.DATA_FILES, overwrite=True,
                                        source_dir=starter_kit.BACKEND_TEMPLATES / "spatie")
            applied += _apply_templates(repo_path, ("README.md",), overwrite=False)
            user, packages = root / _MODEL_USER, "Sanctum, Scramble and spatie/laravel-permission"
            if domain_focused:
                applied += _apply_templates(repo_path, _DOMAIN_SCAFFOLD_TEMPLATES, overwrite=True)
                user = _move_user_to_domain(root)
                packages = "Sanctum, Scramble, spatie/laravel-permission and stemizer/laravel-domain-repositories"
            starter_kit.add_model_traits(user, starter_kit.MODEL_TRAITS["spatie"])
            ignored = _append_gitignore(repo_path)
            return _ok({
                "created": True,
                "mode": "scaffold",
                "reason": (
                    f"{'Domain focused' if domain_focused else 'Default'} Laravel API skeleton with {packages} "
                    f"scaffolded; {len(applied)} template(s), {stripped} frontend asset(s) removed, "
                    f"{len(ignored)} .gitignore line(s)"
                ),
                "output": output,
            })

        # ── top-up: an existing Laravel application ──────────────────────────
        notes: list[str] = []
        output = ""
        if not _has_scramble(root):
            passed, output = DockerRunner().run_scramble_install(repo_path)
            if not passed:
                return _err(f"dedoc/scramble installation failed:\n{output}")
            notes.append("installed dedoc/scramble")

        package: list[str] = []
        applied = _apply_templates(
            repo_path, ("tests/Feature/OpenApiDocumentationTest.php",), overwrite=False
        )
        if spa_path:
            spa_files, package = _top_up_spa(spa_path)
            applied += spa_files
        ignored = _append_gitignore(repo_path)
        database = _align_phpunit_database(root)
        if applied:
            notes.append("added " + ", ".join(applied))
        if package:
            notes.append(f"added {len(package)} package.json key(s)")
        if ignored:
            notes.append("extended .gitignore")
        if database:
            notes.append(f"phpunit.xml switched to the PostgreSQL test database {database}")

        return _ok({
            "created": False,
            "mode": "top-up",
            "reason": "; ".join(notes) if notes else "already fully wired",
            "output": output,
        })
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_laravel_bootstrap(%s) failed: %s", repo_path, exc)
        return _err(exc)


def _composer_requires(app: Path, package: str) -> bool:
    """True when *app*'s composer.json requires *package* (require or require-dev)."""
    try:
        composer = json.loads((app / "composer.json").read_text(encoding="utf-8"))
    except Exception as exc:  # pylint: disable=broad-except
        logger.debug("Unreadable composer.json in %s: %s", app, exc)
        return False
    return any(package in (composer.get(key) or {}) for key in ("require", "require-dev"))


_MAX_APP_FACTS_CHARS = 12000
# Laravel's own tables: noise in a schema summary meant for feature work.
_FRAMEWORK_TABLES = frozenset({
    "migrations", "cache", "cache_locks", "jobs", "job_batches", "failed_jobs", "sessions",
    "password_reset_tokens", "personal_access_tokens",
})


def _boost_payload(segment: str) -> dict:
    """The payload of one ``boost:execute-tool`` result printed in *segment*; ValueError when unusable."""
    start, end = segment.find("{"), segment.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON result")
    result = json.loads(segment[start:end + 1])
    if not isinstance(result, dict):
        raise ValueError("the result is not a JSON object")
    content = result.get("content") or []
    first = content[0] if content and isinstance(content[0], dict) else None
    if result.get("isError"):
        raise ValueError((first or {}).get("text") or "Boost reported an error")
    if first is None:
        raise ValueError("the result has no content")
    if not isinstance(first.get("text"), str):
        return first
    payload = json.loads(first["text"])
    if not isinstance(payload, dict):
        raise ValueError("the result text is not a JSON object")
    return payload


def _version_facts(segment: str) -> dict:
    """The ``php -r`` versions object printed in *segment* (Boost 2.x has no ApplicationInfo); ValueError when unusable."""
    start, end = segment.find("{"), segment.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no versions JSON")
    versions = json.loads(segment[start:end + 1])
    if not isinstance(versions, dict):
        raise ValueError("the versions result is not a JSON object")
    return versions


def _render_app_facts(info: dict, schema: dict) -> tuple[str, int]:
    """Versions, packages and the application tables, within _MAX_APP_FACTS_CHARS; returns (text, tables rendered)."""
    engine = info.get("database_engine") or schema.get("engine") or "unknown"
    lines = [f"PHP {info.get('php_version', '?')} · Laravel {info.get('laravel_version', '?')} · database {engine}"]
    packages = ", ".join(
        f"{p.get('package_name') or p.get('roster_name')} {p.get('version', '')}".strip()
        for p in info.get("packages") or [] if isinstance(p, dict)
    )
    if packages:
        lines.append(f"Packages: {packages}")
    lines.append("Tables (column type):")
    text = "\n".join(lines)
    raw_tables = schema.get("tables")
    tables = {
        name: columns for name, columns in (raw_tables.items() if isinstance(raw_tables, dict) else ())
        if name not in _FRAMEWORK_TABLES and isinstance(columns, dict) and "error" not in columns
    }
    names = sorted(tables)
    for index, name in enumerate(names):
        line = f"- {name}: " + ", ".join(f"{column} {kind}" for column, kind in tables[name].items())
        omitted = f"\n- … {len(names) - index} more table(s) omitted"
        rest = omitted if index < len(names) - 1 else ""
        if len(text) + 1 + len(line) + len(rest) > _MAX_APP_FACTS_CHARS:
            return text + omitted, index
        text += "\n" + line
    return text, len(names)


def tool_app_facts(backend_path: str) -> dict:
    """
    Laravel Boost DatabaseSchema summary of *backend_path* at its current
    checkout, with its versions, for the prompts.
    result: {"facts": str, "tables": int, "reason": str}.

    Versions come from Boost 1.x's ApplicationInfo when it answers, else from
    the Composer-installed versions the same sandbox run prints (Boost 2.x
    registers no ApplicationInfo tool), else render as "?"; only an unusable
    schema fails. Skips (success, empty facts) for a Rust app, without artisan or without
    laravel/boost in composer.json; never installs Boost. Packages are limited
    to the ones composer.json requires directly (Boost lists every installed package).
    """
    try:
        app = Path(backend_path)
        if backend_preset.detect(app) == "rust":
            return _ok({"facts": "", "tables": 0, "reason": "Laravel Boost is PHP only"})
        if not (app / _LARAVEL_MARKER).is_file():
            return _ok({"facts": "", "tables": 0, "reason": "no Laravel app"})
        if not _composer_requires(app, "laravel/boost"):
            return _ok({"facts": "", "tables": 0, "reason": "laravel/boost is not a dependency"})
        passed, output = DockerRunner().run_app_facts(backend_path)
        if not passed:
            return _err(f"app facts export failed:\n{condense(output, 2000)}")
        parts = output.split(APP_FACTS_MARK)
        if len(parts) < 5:
            return _err("app facts output carries no Boost results")
        info: dict = {}
        for parse, segment in ((_boost_payload, parts[1]), (_version_facts, parts[3])):
            try:
                info = parse(segment)
                break
            except ValueError as exc:
                logger.debug("App facts versions not in this segment: %s", exc)
        try:
            composer = json.loads((app / "composer.json").read_text(encoding="utf-8"))
            direct = {name for key in ("require", "require-dev") for name in composer.get(key) or {}}
            info["packages"] = [p for p in info.get("packages") or []
                                if isinstance(p, dict) and p.get("package_name") in direct]
            text, count = _render_app_facts(info, _boost_payload(parts[2]))
        except ValueError as exc:
            return _err(f"Boost result unreadable: {exc}")
        return _ok({"facts": text, "tables": count, "reason": f"{count} table(s)"})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_app_facts(%s) failed: %s", backend_path, exc)
        return _err(exc)


_RUST_SPA_README = (
    ("php artisan serve", "cargo run"),
    ("php artisan migrate", "cargo run -- migrate"),
    ("php artisan db:seed", "cargo run -- db:seed"),
    ("Sanctum tokens", "personal access tokens"),
)


def _rust_spa_readme(spa: Path) -> None:
    """Name the Rust backend's commands in the starter SPA's README.md."""
    readme = spa / "README.md"
    text = readme.read_text(encoding="utf-8")
    for php, rust in _RUST_SPA_README:
        text = text.replace(php, rust)
    readme.write_text(text, encoding="utf-8")


def _rust_starter_kit(repo: Path, backend_dir: str, spa_dir: str) -> dict:
    """The whole starter kit for an untouched Laravel for Rust scaffold: sign-in, sign-out and the user list."""
    app, preset = repo / backend_dir, frontend_preset.current()
    files = starter_kit.overlay_files(starter_kit.RUST_TEMPLATES, ["starter"])
    replaced = starter_kit.replaced_scaffold_files()
    conflicts = [rel for rel in files if rel not in replaced and (app / rel).exists()]
    if conflicts:
        return _err("starter kit files already exist: " + ", ".join(conflicts))
    spa_files = starter_kit.overlay_files(preset.starter_dir, ["base"])
    changed = []
    for folder, sources in ((backend_dir, files), (spa_dir, spa_files)):
        for rel, source in sources.items():
            target = Path(folder, rel)
            (repo / target).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, repo / target)
            changed.append(target.as_posix())
    _rust_spa_readme(repo / spa_dir)
    return _ok({
        "variant": "none",
        "backend": True,
        "files": changed,
        "reason": f"starter kit (none roles): {len(files)} backend file(s), "
                  f"{preset.starter_label} in {spa_dir}/ ({len(spa_files)} file(s))",
    })


def tool_starter_kit(repo_path: str, backend_dir: str, spa_dir: str, auth_profile: dict | None = None) -> dict:
    """
    Add Nesti's starter kit to the Laravel API *backend_dir* of *repo_path*:
    a sign-in + administration API (Sanctum login/logout, users, and roles /
    permissions when the app has a role schema) with seeders and tests, plus
    the preset's starter SPA in the absent *spa_dir*.  Graph-internal.

    *auth_profile* (``auth_profile.resolve``; scanned deterministically when
    None) decides the shape: a standard backend gets the whole kit; any other
    gets no backend file at all, only the SPA without the user administration
    page, its sign-in wired to the profile's resolved contract (Nesti's
    defaults when unresolved).

    Validates everything before writing anything: the SPA folder must be
    absent, no starter contract file may exist, User must be editable and, when
    seed data is written, DatabaseSeeder must accept the calls.  Sanctum and
    the permission migrations are installed in the PHP sandbox only when missing.
    A domain-focused scaffold's User (app/Domains/User/Models/User.php) is used
    when present, and the backend files written then reference it.

    A Laravel for Rust backend is standard only as Nesti's untouched scaffold; it gets the
    kit without roles (``_rust_starter_kit``), any other Rust app the SPA alone.

    result: {"variant": "spatie"|"custom"|"none", "backend": bool (backend files written),
             "files": [repo-relative paths], "reason": str}
    """
    try:
        repo = Path(repo_path)
        app = repo / backend_dir
        spa = repo / spa_dir
        if spa.exists():
            return _err(f"{spa_dir}/ already exists; the starter kit only fills an absent SPA folder")
        profile = auth_profile if auth_profile is not None else auth_profiles.scan(app)
        preset = frontend_preset.current()
        rust = backend_preset.detect(app) == "rust"
        if not profile["standard"]:
            sources, generated = starter_kit.spa_only_files(preset, auth_profiles.spa_config(profile))
            changed = []
            for rel, source in sources.items():
                (spa / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, spa / rel)
                changed.append(f"{spa_dir}/{rel}")
            for rel, text in generated.items():
                (spa / rel).parent.mkdir(parents=True, exist_ok=True)
                (spa / rel).write_text(text, encoding="utf-8")
                changed.append(f"{spa_dir}/{rel}")
            if rust:
                _rust_spa_readme(spa)
            wiring = "the backend's sign-in" if profile.get("spa") else "Nesti's default sign-in"
            return _ok({
                "variant": "none", "backend": False, "files": changed,
                "reason": f"{preset.starter_label} in {spa_dir}/ ({len(changed)} file(s)), SPA only, "
                          f"wired to {wiring}: {auth_profiles.summary(profile)}",
            })

        if rust:
            return _rust_starter_kit(repo, backend_dir, spa_dir)

        variant = starter_kit.role_schema(app)
        overlays = starter_kit.backend_overlays(variant)
        files = starter_kit.overlay_files(starter_kit.BACKEND_TEMPLATES, overlays)
        stub = starter_kit.routes_stub(starter_kit.BACKEND_TEMPLATES, overlays)
        spa_files = starter_kit.overlay_files(
            preset.starter_dir, ["base"] if variant == "none" else ["base", "roles"])
        if stub is None:
            return _err(f"starter kit template missing: routes.stub for {overlays}")
        data = {rel: src for rel, src in files.items() if rel in starter_kit.DATA_FILES}
        contract = {rel: src for rel, src in files.items() if rel not in starter_kit.DATA_FILES}
        routes = app / _API_ROUTES_FILE
        had_routes = routes.is_file()
        conflicts = [rel for rel in contract if (app / rel).exists()]
        if had_routes and "// Nesti starter kit" in routes.read_text(encoding="utf-8", errors="replace"):
            conflicts.append(_API_ROUTES_FILE)
        if conflicts:
            return _err("starter kit files already exist: " + ", ".join(conflicts))

        notes: list[str] = []
        present = [rel for rel in data if (app / rel).exists()]
        write_data = not present
        if present:
            notes.append(f"kept existing seed data ({', '.join(present)}); demo accounts may differ")
        domain_user = (app / _DOMAIN_USER).is_file()
        user_rel = _DOMAIN_USER if domain_user else _MODEL_USER
        user = app / user_rel
        seeder = app / "database/seeders/DatabaseSeeder.php"
        if not user.is_file():
            return _err(f"{_MODEL_USER} is missing")
        try:
            starter_kit.model_with_traits(user.read_text(encoding="utf-8"), starter_kit.MODEL_TRAITS[variant])
            if write_data and seeder.is_file():
                starter_kit.seeder_with_calls(seeder.read_text(encoding="utf-8"),
                                              starter_kit.seeder_classes(variant))
        except ValueError as exc:
            return _err(exc)

        migrations = app / "database" / "migrations"
        install_api = not _composer_requires(app, "laravel/sanctum") or not had_routes
        publish_sanctum = not install_api and not any(
            migrations.glob("*_create_personal_access_tokens_table.php"))
        publish_permission = variant == "spatie" and not any(
            migrations.glob("*_create_permission_tables.php"))
        if install_api or publish_sanctum or publish_permission:
            passed, output = DockerRunner().run_starter_install(
                str(app), install_api=install_api, publish_sanctum=publish_sanctum,
                publish_permission=publish_permission,
            )
            if not passed:
                return _err(f"starter kit install failed:\n{condense(output, 4000)}")
            notes.append("installed " + ", ".join(name for name, flag in (
                ("Sanctum (install:api)", install_api), ("the Sanctum migration", publish_sanctum),
                ("the spatie/laravel-permission migration", publish_permission)) if flag))
        if not routes.is_file() or not _composer_requires(app, "laravel/sanctum"):
            return _err("starter kit install left no routes/api.php or no laravel/sanctum requirement")

        if not had_routes:
            # Drops install:api's /user closure stub: the starter's routes are the whole surface.
            shutil.copyfile(_TEMPLATES_DIR / _API_ROUTES_FILE, routes)
        starter_kit.append_routes(routes, stub)
        written = [_API_ROUTES_FILE]
        for rel, source in [*contract.items(), *(data.items() if write_data else ())]:
            (app / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, app / rel)
            written.append(rel)
        if domain_user:
            _rewrite_user_references(app / rel for rel in written)
        if write_data and starter_kit.register_seeders(seeder, starter_kit.seeder_classes(variant)):
            written.append("database/seeders/DatabaseSeeder.php")
        if starter_kit.add_model_traits(user, starter_kit.MODEL_TRAITS[variant]):
            written.append(user_rel)
        changed = [(Path(backend_dir) / rel).as_posix() for rel in written]
        for rel, source in spa_files.items():
            (spa / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, spa / rel)
            changed.append(f"{spa_dir}/{rel}")
        return _ok({
            "variant": variant,
            "backend": True,
            "files": changed,
            "reason": "; ".join([
                f"starter kit ({variant} roles): {len(written)} backend file(s), "
                f"{preset.starter_label} in {spa_dir}/ ({len(spa_files)} file(s))",
                *notes,
            ]),
        })
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_starter_kit(%s) failed: %s", repo_path, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# OpenAPI layer
# ─────────────────────────────────────────────────────────────────────────────

def _load_json_document(text: str):
    """
    Parse JSON that may be prefixed with PHP notices.

    ``php artisan route:list --json`` writes only JSON on a clean install, but
    a single deprecation notice on stdout would otherwise fail the whole layer
    for a reason the model cannot fix by rewriting its code.
    """
    try:
        return json.loads(text)
    except ValueError:
        for opener, closer in (("[", "]"), ("{", "}")):
            start = text.find(opener)
            end = text.rfind(closer)
            if 0 <= start < end:
                return json.loads(text[start:end + 1])
        raise


def _index_openapi_paths(document: dict) -> tuple[dict, list[str]]:
    """
    Return ``(lookup, full_paths)`` for the exported OpenAPI document.

    Scramble serves the document with the API prefix in ``servers[0].url`` and
    the path keys relative to it, so ``/api/tasks`` is stored as ``/tasks``.
    The lookup therefore holds both the raw key and the server-prefixed form:
    the gate must detect a genuinely *missing* route, never a convention
    difference in where the prefix lives.
    """
    raw = document.get("paths") or {}
    prefix = ""
    servers = document.get("servers") or []
    if servers and isinstance(servers[0], dict):
        prefix = urlsplit(str(servers[0].get("url", ""))).path.rstrip("/")

    lookup: dict[str, dict] = {}
    full_paths: list[str] = []
    for key, item in raw.items():
        if not isinstance(item, dict):
            continue
        prefixed = key if (not prefix or key.startswith(prefix)) else prefix + key
        for form in {key, prefixed}:
            lookup.setdefault(form, item)
        full_paths.append(prefixed)
    return lookup, sorted(set(full_paths))


def _expected_api_routes(routes: list) -> list[tuple[str, list[str]]]:
    """Extract ``(openapi_path, methods)`` for every route under /api."""
    expected: list[tuple[str, list[str]]] = []
    for entry in routes:
        if not isinstance(entry, dict):
            continue
        uri = str(entry.get("uri") or "").strip().strip("/")
        if uri != "api" and not uri.startswith("api/"):
            continue
        # Laravel writes optional parameters as {task?}; OpenAPI has no such
        # notation and Scramble emits {task}.
        path = "/" + uri.replace("?}", "}")
        methods = [
            method
            for method in str(entry.get("method") or "").split("|")
            if method and method not in _IMPLICIT_METHODS
        ]
        if methods:
            expected.append((path, methods))
    return expected


def _is_prefixed(routes: list) -> bool:
    """True when any registered URI lives under /api (the conventional apiPrefix)."""
    for entry in routes:
        uri = str(entry.get("uri") or "").strip().strip("/") if isinstance(entry, dict) else ""
        if uri == "api" or uri.startswith("api/"):
            return True
    return False


def _route_keys(routes: list) -> set[str]:
    """``"METHOD uri"`` for every explicit verb of every route-list entry."""
    keys: set[str] = set()
    for entry in routes:
        if isinstance(entry, dict):
            uri = str(entry.get("uri") or "").strip().strip("/")
            keys.update(f"{method} {uri}" for method in str(entry.get("method") or "").split("|")
                        if method and method not in _IMPLICIT_METHODS)
    return keys


def _new_api_group_routes(routes: list, baseline: list[str]) -> list[tuple[str, list[str]]]:
    """``(openapi_path, methods)`` for ``api``-group routes absent from the HEAD route list."""
    known = set(baseline)
    expected: list[tuple[str, list[str]]] = []
    for entry in routes:
        if not isinstance(entry, dict) or "api" not in (entry.get("middleware") or []):
            continue
        uri = str(entry.get("uri") or "").strip().strip("/")
        methods = [
            method for method in str(entry.get("method") or "").split("|")
            if method and method not in _IMPLICIT_METHODS and f"{method} {uri}" not in known
        ]
        if methods:
            expected.append(("/" + uri.replace("?}", "}"), methods))
    return expected


def _head_route_list(workspace_path: str) -> list[str]:
    """
    Export the clone's HEAD route list as sorted ``"METHOD uri"`` strings.

    A detached worktree of HEAD under /tmp (host-identical, like every sandbox
    mount) gets its own route:list run; the clone itself is never touched and
    the worktree is removed in ``finally``. Raises when the list cannot be
    produced — the caller fails closed.
    """
    repo = git.Repo(workspace_path, search_parent_directories=True)
    relative = Path(workspace_path).resolve().relative_to(Path(repo.working_tree_dir).resolve())
    with tempfile.TemporaryDirectory(prefix="nesti-head-", dir="/tmp", ignore_cleanup_errors=True) as tmp:
        head = Path(tmp, "head")
        repo.git.worktree("add", "--detach", str(head), "HEAD")
        try:
            ok, output = DockerRunner().run_route_list(str(head / relative))
            dump = head / relative / _ROUTE_DUMP_REL
            if not ok or not dump.is_file():
                raise RuntimeError(f"route:list failed at HEAD:\n{output[-2000:]}")
            routes = _load_json_document(dump.read_text(encoding="utf-8"))
        finally:
            repo.git.worktree("remove", "--force", str(head))
            repo.git.worktree("prune")
    return sorted(_route_keys(routes if isinstance(routes, list) else []))


def tool_openapi_export(workspace_path: str, baseline_routes: list[str] | None = None) -> dict:
    """
    Export the OpenAPI document and verify the API routes are documented.

    result: {"passed": bool, "output": str, "paths": list[str],
             "undocumented": list[str], "baseline_routes": list[str]}
             (``baseline_routes`` only for an unprefixed project)

    This is the gate: ``php artisan scramble:export`` writes ``openapi.json``
    and ``php artisan route:list --json`` writes the registered surface, then
    the two are compared.  ``scramble:analyze`` runs advisory-only inside the
    container — it exits non-zero on any unresolved type anywhere in the
    application, including pre-existing code, so gating on it would strand
    every issue.  Its output still reaches the model through ``output``.

    A project with routes under /api must document every one of them. A
    project whose ``apiPrefix`` is not ``api`` must document every ``api``-group
    route the change added: routes absent from the HEAD route list
    (*baseline_routes*, exported via ``_head_route_list`` when not supplied
    and returned for the caller to cache). Routes already registered at HEAD
    are not re-checked; a failed HEAD export fails the gate.

    A failing comparison appends the undocumented routes to ``output`` so the
    retry prompt names exactly what to fix.
    """
    try:
        if backend_preset.detect(Path(workspace_path)) == "rust":
            return _err("Laravel for Rust has no OpenAPI export; the layer does not run for it")
        _, output = DockerRunner().run_openapi_export(workspace_path)
        root = Path(workspace_path)

        document_path = root / "openapi.json"
        if not document_path.is_file():
            return _ok({
                "passed": False,
                "output": f"{output}\n\nopenapi.json was not produced by the export step.",
                "paths": [],
                "undocumented": [],
            })
        try:
            document = _load_json_document(document_path.read_text(encoding="utf-8"))
        except Exception as exc:  # pylint: disable=broad-except
            return _ok({
                "passed": False,
                "output": f"{output}\n\nopenapi.json is not valid JSON: {exc}",
                "paths": [],
                "undocumented": [],
            })

        lookup, full_paths = _index_openapi_paths(document if isinstance(document, dict) else {})
        if not lookup:
            return _ok({
                "passed": False,
                "output": f"{output}\n\nThe exported OpenAPI document contains no paths.",
                "paths": [],
                "undocumented": [],
            })

        routes_path = root / _ROUTE_DUMP_REL
        if not routes_path.is_file():
            return _ok({
                "passed": False,
                "output": (
                    f"{output}\n\n{_ROUTE_DUMP_REL} was not produced: the documented "
                    "surface could not be verified against the registered routes."
                ),
                "paths": full_paths,
                "undocumented": [],
            })
        try:
            routes = _load_json_document(routes_path.read_text(encoding="utf-8"))
        except Exception as exc:  # pylint: disable=broad-except
            return _ok({
                "passed": False,
                "output": f"{output}\n\nroute:list output is not valid JSON: {exc}",
                "paths": full_paths,
                "undocumented": [],
            })

        route_list = routes if isinstance(routes, list) else []
        extra: dict = {}
        if _is_prefixed(route_list):
            expected = _expected_api_routes(route_list)
            if not expected:
                return _ok({
                    "passed": False,
                    "output": (
                        f"{output}\n\nThe change touches API code but no route under "
                        "/api is registered."
                    ),
                    "paths": full_paths,
                    "undocumented": [],
                })
        else:
            try:
                if baseline_routes is None:
                    baseline_routes = _head_route_list(workspace_path)
            except Exception as exc:  # pylint: disable=broad-except
                return _ok({
                    "passed": False,
                    "output": (
                        f"{output}\n\nCould not export the HEAD route list to find the "
                        f"routes this change added: {exc}"
                    ),
                    "paths": full_paths,
                    "undocumented": [],
                })
            extra = {"baseline_routes": baseline_routes}
            expected = _new_api_group_routes(route_list, baseline_routes)
            if not expected:
                output += "\n\nNo new API route; routes registered at HEAD are not re-checked."

        undocumented: list[str] = []
        for path, methods in expected:
            item = lookup.get(path)
            for method in methods:
                if not item or method.lower() not in item:
                    undocumented.append(f"{method} {path}")

        if undocumented:
            output = (
                f"{output}\n\nUndocumented API routes:\n"
                + "\n".join(f"- {route}" for route in undocumented)
            )

        return _ok({
            "passed": not undocumented,
            "output": output,
            "paths": full_paths,
            "undocumented": undocumented,
            **extra,
        })
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_openapi_export(%s) failed: %s", workspace_path, exc)
        return _err(exc)

# ─────────────────────────────────────────────────────────────────────────────
# Frontend test tools
# ─────────────────────────────────────────────────────────────────────────────

def tool_vitest_run_tests(workspace_path: str) -> dict:
    """
    Run Vitest component tests in the Node sandbox.
    result: {"passed": bool, "output": str}.

    Same semantics as tool_docker_run_tests: FrontendRunner never raises, so a
    failing suite is passed=False with success=True; success=False means the
    Docker client itself could not be driven.
    """
    try:
        passed, output = FrontendRunner().run_vitest(workspace_path)
        return _ok({"passed": passed, "output": output})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_vitest_run_tests(%s) failed: %s", workspace_path, exc)
        return _err(exc)


def tool_playwright_run_tests(workspace_path: str) -> dict:
    """
    Run Playwright E2E tests in the browser sandbox.
    result: {"passed": bool, "output": str}.

    The sandbox builds the SPA and Playwright's webServer config serves it;
    no server needs to be running beforehand.  Same semantics as
    tool_vitest_run_tests.
    """
    try:
        passed, output = FrontendRunner().run_playwright(workspace_path)
        return _ok({"passed": passed, "output": output})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_playwright_run_tests(%s) failed: %s", workspace_path, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Skill tools
# ─────────────────────────────────────────────────────────────────────────────

def tool_skill_fetch(issue: dict) -> dict:
    """
    Fetch skill documentation URLs from the issue.  result: list of Skill objects.

    load_skills already reports individual URL failures to Telegram and never
    raises for per-URL problems; success=False covers only unexpected errors.
    """
    try:
        return _ok(load_skills(issue))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_skill_fetch(issue #%s) failed: %s", issue.get("id", "?"), exc)
        return _err(exc)


def tool_skill_catalog_select(
    text: str,
    max_component_docs: int = 3,
    max_topic_docs: int = 2,
    max_practice_docs: int = 1,
) -> dict:
    """
    Select vendored frontend-preset / Laravel / practice docs matching *text*.
    result: list of Skill objects (same in-process dataclass exception as
    tool_skill_fetch — the MCP wrapper serialises them).

    Deterministic and offline: the corpus in ``skills/`` is generated once by
    ``scripts/fetch_skills.py`` and selection is pure alias/trigger matching,
    so the same issue text always yields the same documentation.
    """
    try:
        return _ok(
            select_skills(
                text,
                max_component_docs=max_component_docs,
                max_topic_docs=max_topic_docs,
                max_practice_docs=max_practice_docs,
            )
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_skill_catalog_select failed: %s", exc)
        return _err(exc)


def tool_skill_catalog_status() -> dict:
    """
    Report whether the vendored skill corpus is present and how large it is.
    result: {"available": bool, "components": int, "topics": int,
             "practices": int, "<registry_key>_version": str, "laravel_branch": str}.
    """
    try:
        return _ok(catalog_status())
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_skill_catalog_status failed: %s", exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Plugin skill bindings and event subscriptions
# ─────────────────────────────────────────────────────────────────────────────
#
# The host CLI (scripts/nesti_plugins.py) publishes the enabled bindings and
# subscriptions in state/plugins/runtime/active.json; the sources are mounted
# read-only at CONTAINER_PACKAGES_DIR, the event signing keys at
# CONTAINER_SECRETS_DIR.  No runtime file or no binding means plugin-free
# prompts.  A binding that is enabled but cannot be used is an error: an issue
# must never be planned with a silently missing skill.

_PLUGIN_RUNTIME = project_layout.STATE_DIR / "plugins" / "runtime" / "active.json"
_PLUGIN_PACKAGES = Path(nesti_plugins.CONTAINER_PACKAGES_DIR)
_PLUGIN_SECRETS = Path(nesti_plugins.CONTAINER_SECRETS_DIR)
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")


def _plugin_runtime(key: str) -> list | None:
    """The runtime file's *key* list (``skills`` / ``subscriptions``); None without a file, ValueError when malformed."""
    try:
        raw = _PLUGIN_RUNTIME.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"plugin runtime {_PLUGIN_RUNTIME} is unreadable: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"plugin runtime {_PLUGIN_RUNTIME} is not valid JSON: {exc}") from exc
    if (not isinstance(data, dict) or data.get("version") != nesti_plugins.RUNTIME_VERSION
            or not isinstance(data.get(key), list)):
        raise ValueError(f"plugin runtime {_PLUGIN_RUNTIME} is not a version "
                         f"{nesti_plugins.RUNTIME_VERSION} runtime file")
    return data[key]


def _plugin_binding(entry: object, packages: Path) -> dict:
    """One validated runtime binding with its skill text read from the package sources."""
    if not isinstance(entry, dict):
        raise ValueError("a plugin skill binding is not an object")
    package, skill = entry.get("package"), entry.get("skill")
    if not (isinstance(package, str) and nesti_plugins.NAME_RE.match(package)
            and isinstance(skill, str) and nesti_plugins.SKILL_RE.match(skill)):
        raise ValueError(f"invalid plugin skill name {package!r}/{skill!r}")
    where = f"enabled plugin skill {package}/{skill}"
    revision, ref, phases, arguments, path = (
        entry.get(key) for key in ("revision", "ref", "phases", "arguments", "path")
    )
    if not isinstance(revision, str) or not _REVISION_RE.match(revision):
        raise ValueError(f"{where}: revision {revision!r} is not a full commit SHA")
    if not isinstance(ref, str) or not ref:
        raise ValueError(f"{where}: the ref is missing")
    if (not isinstance(phases, list) or not phases or len(set(phases)) != len(phases)
            or not set(phases) <= set(nesti_plugins.PHASES)):
        raise ValueError(f"{where}: phases {phases!r} are not drawn from {', '.join(nesti_plugins.PHASES)}")
    if not isinstance(arguments, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in arguments.items()):
        raise ValueError(f"{where}: arguments must map names to strings")
    if not isinstance(path, str) or not path:
        raise ValueError(f"{where}: the skill path is missing")
    root = (packages / package / revision).resolve()
    source = Path(path).resolve()
    if not source.is_relative_to(root):
        raise ValueError(f"{where}: {path} is outside its package sources {root}")
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"{where}: cannot read {path}: {exc}") from exc
    if not text.strip():
        raise ValueError(f"{where}: {path} is empty")
    return {"package": package, "skill": skill, "revision": revision, "ref": ref,
            "arguments": dict(arguments), "phases": list(phases), "text": text}


def tool_plugin_skills() -> dict:
    """
    Snapshot of the enabled plugin skill bindings, with each skill's text.
    result: [{"package", "skill", "revision", "ref", "arguments", "phases", "text"}]
    in runtime order; [] without a runtime file or without bindings.

    A malformed runtime file, or an enabled binding whose text is missing,
    unreadable, empty, outside its package sources or over the per-phase limit,
    is an error (never truncated, never skipped).
    """
    try:
        skills = [_plugin_binding(entry, _PLUGIN_PACKAGES) for entry in _plugin_runtime("skills") or []]
        for phase in nesti_plugins.PHASES:
            total = sum(len(skill["text"]) for skill in skills if phase in skill["phases"])
            if total > nesti_plugins.PHASE_BINDING_CHAR_LIMIT:
                return _err(f"enabled {phase}-phase plugin skills total {total} characters, above the "
                            f"{nesti_plugins.PHASE_BINDING_CHAR_LIMIT} limit (nothing is truncated)")
        return _ok(skills)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_plugin_skills failed: %s", exc)
        return _err(exc)


def _plugin_subscriptions(event: str) -> list[dict]:
    """The enabled subscriptions to *event*; every runtime entry is validated, a malformed one raises ValueError."""
    matching = []
    for entry in _plugin_runtime("subscriptions") or []:
        if not isinstance(entry, dict):
            raise ValueError("a plugin subscription is not an object")
        package, revision, name, url, secret_file = (
            entry.get(key) for key in ("package", "revision", "event", "url", "secret_file")
        )
        if not (isinstance(package, str) and nesti_plugins.NAME_RE.match(package)):
            raise ValueError(f"invalid plugin subscription package {package!r}")
        where = f"plugin {package} subscription"
        if not isinstance(revision, str) or not _REVISION_RE.match(revision):
            raise ValueError(f"{where}: revision {revision!r} is not a full commit SHA")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{where}: the event is missing")
        parts = urlsplit(url) if isinstance(url, str) else None
        if not parts or parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"{where}: url {url!r} is not an http(s) URL")
        if not isinstance(secret_file, str) or not Path(secret_file).resolve().is_relative_to(
                _PLUGIN_SECRETS.resolve()):
            raise ValueError(f"{where}: signing key {secret_file!r} is outside {_PLUGIN_SECRETS}")
        if name == event:
            matching.append(entry)
    return matching


def tool_plugin_pr_ready(pr_number: int | None) -> dict:
    """
    Deliver this forge's PR-ready plugin event for PR *pr_number* to every
    enabled subscription, read from the runtime file now.
    result: [{"package", "revision", "url", "reply"} | {"package", "revision", "url", "error"}],
    one per subscription; [] when the forge emits no such event or nothing
    subscribes (then nothing is called).

    A malformed runtime, a missing PR number or an unreadable PR is an error;
    a failed receiver or signing key fails only its own entry.  No retry.
    """
    try:
        event = forge.pr_ready_event()
        subscriptions = _plugin_subscriptions(event) if event else []
        if not subscriptions:
            return _ok([])
        if not pr_number:
            return _err(f"the {forge.term('mr')} carries no number")
        client = forge.repo_client()
        body, headers = client.pull_request_event(pr_number)
        deliveries = []
        for sub in subscriptions:
            delivery = {"package": sub["package"], "revision": sub["revision"], "url": sub["url"]}
            try:
                secret = Path(sub["secret_file"]).read_bytes()
                if not secret:
                    raise ValueError(f"signing key {sub['secret_file']} is empty")
                delivery["reply"] = client.deliver_event(sub["url"], body, headers, secret)
            except Exception as exc:  # pylint: disable=broad-except
                delivery["error"] = str(exc)
            deliveries.append(delivery)
        return _ok(deliveries)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_plugin_pr_ready(%s) failed: %s", pr_number, exc)
        return _err(exc)


# ─────────────────────────────────────────────────────────────────────────────
# Hierarchical vector memory
# ─────────────────────────────────────────────────────────────────────────────
#
# Disabled memory is not an error.  When a backing store reports
# ``available is False`` (Qdrant not running, pre-8 Redis, embedder missing,
# NESTI_MEMORY_ENABLED=false) the read tools return an empty list and the
# write tools ``{"stored": False, "reason": "memory unavailable"}``, both with
# success=True.  success=False is reserved for a genuine exception — otherwise
# every attempt of every issue would log a warning on an install that simply
# chose not to run the memory layer.
#
# The two stores are process-wide singletons constructed on first call, so
# importing this module performs no network I/O.

_MEMORY_UNAVAILABLE = {"stored": False, "reason": "memory unavailable"}
_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_RUN_ID_ERROR = "run_id must be 1-64 characters from A-Z a-z 0-9 _ -"


def tool_memory_search_docs(text: str, stack: str = "", limit: int = 6) -> dict:
    """
    Semantic search over the vendored skills/ corpus indexed in Qdrant.
    The backend's stack ("php" or "rust") / the preset's stack ("vue" or "react") narrows the search to Laravel /
    frontend docs; any other value searches both stacks and interleaves them
    rank by rank, so the frontend-heavy corpus cannot crowd out the Laravel docs.
    result: [{"doc_title", "doc_url", "doc_path", "source", "stack",
              "heading", "text", "score"}, ...]; [] when unavailable.
    """
    try:
        memory = get_document_memory()
        if not memory.available:
            return _ok([])
        return _ok(memory.search(text, stack=stack, limit=limit))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_search_docs failed: %s", exc)
        return _err(exc)


def tool_memory_find_similar(text: str, limit: int = 2) -> dict:
    """
    Previously merged issues of this project similar to *text* (Redis solution cache).
    result: [{"issue_id", "subject", "plan", "mr_url", "stack", "similarity"},
             ...] most similar first, above NESTI_SOLUTION_MIN_SCORE.
    """
    try:
        project = forge.identity()
        memory = get_semantic_memory()
        if not memory.available:
            return _ok([])
        return _ok(memory.find_similar_solutions(project, text, limit=limit))
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_find_similar failed: %s", exc)
        return _err(exc)


def tool_memory_remember_solution(
    issue_id: int, subject: str, description: str, plan: str, stack: str, mr_url: str
) -> dict:
    """
    Store the plan that produced a merged issue in the solution cache.
    result: {"stored": bool} (plus "reason" when not stored).
    """
    try:
        project = forge.identity()
        memory = get_semantic_memory()
        if not memory.available:
            return _ok(dict(_MEMORY_UNAVAILABLE))
        stored = memory.remember_solution(
            project, issue_id, subject, description, plan, stack, mr_url
        )
        return _ok({"stored": True} if stored else {"stored": False, "reason": "write failed"})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_remember_solution(issue #%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_memory_remember_failure(
    issue_id: int, run_id: str, attempt: int, layer: str, output: str
) -> dict:
    """
    Store one failed attempt of an issue's run *run_id* in episodic memory.
    result: {"stored": bool} (plus "reason" when not stored).
    """
    if not _RUN_ID.fullmatch(run_id or ""):
        return _err(_RUN_ID_ERROR)
    try:
        project = forge.identity()
        memory = get_semantic_memory()
        if not memory.available:
            return _ok(dict(_MEMORY_UNAVAILABLE))
        stored = memory.remember_failure(project, issue_id, run_id, attempt, layer, output)
        return _ok({"stored": True} if stored else {"stored": False, "reason": "write failed"})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_remember_failure(issue #%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_memory_recall_failures(
    issue_id: int, run_id: str, text: str, attempt: int, limit: int = 2
) -> dict:
    """
    Older failed attempts of an issue's run *run_id* similar to *text*.  ``attempt`` is the
    attempt about to run; the one that just failed (attempt - 1) is excluded
    because its output is already in the conversation history.
    result: [{"issue_id", "attempt", "layer", "summary", "similarity"}, ...].
    """
    if not _RUN_ID.fullmatch(run_id or ""):
        return _err(_RUN_ID_ERROR)
    try:
        project = forge.identity()
        memory = get_semantic_memory()
        if not memory.available:
            return _ok([])
        return _ok(
            memory.recall_failures(project, issue_id, run_id, text, attempt=attempt, limit=limit)
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_recall_failures(issue #%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_memory_forget_episodes(issue_id: int, run_id: str) -> dict:
    """
    Drop every episodic-memory row of an issue's run *run_id*.  result: {"deleted": int}.
    """
    if not _RUN_ID.fullmatch(run_id or ""):
        return _err(_RUN_ID_ERROR)
    try:
        project = forge.identity()
        return _ok({"deleted": get_semantic_memory().forget_episodes(project, issue_id, run_id)})
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_forget_episodes(issue #%s) failed: %s", issue_id, exc)
        return _err(exc)


def tool_memory_status() -> dict:
    """
    Report both memory tiers.
    result: {"qdrant": {"available", "url", "collection", "points", "model",
                        "dim", "error"},
             "redis": {"available", "url", "solutions", "episodes", "engine"}}.
    Counts are None, never guessed, when they cannot be read.
    """
    try:
        return _ok({
            "qdrant": get_document_memory().status(),
            "redis": get_semantic_memory().status(),
        })
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_memory_status failed: %s", exc)
        return _err(exc)



# ─────────────────────────────────────────────────────────────────────────────
# OAuth consumer-provider quota
# ─────────────────────────────────────────────────────────────────────────────

def tool_quota_check() -> dict:
    """
    Report remaining usage/quota for every OAuth consumer provider
    (scripts/oauth.py) authenticated via '/provider login'.
    result: {"<provider>": {"remaining": int | None, "limit": int | None,
             "reset_time": ISO-8601 str | None, ...}, ...} — claude
             and chatgpt add "windows" (label /
             used_percent / resets_at per rate-limit window). A provider
             never logged in is omitted, never reported with a fake value.
             Credentials renewed on the way are persisted
             (scripts.oauth.fetch_usage).

    node_on_layer_failure calls this instead of importing scripts.oauth
    directly, so the quota check follows the same nodes.py -> tools.py
    {"success": bool, ...} contract as every other tool_* here and stays
    reachable from MCP clients, which only ever wrap this module.
    """
    try:
        store = TokenStore()
        usage_by_provider = {
            name: fetch_usage(store, name, token_data)
            for name, token_data in store.get_all_tokens().items()
        }
        return _ok(usage_by_provider)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("tool_quota_check failed: %s", exc)
        return _err(exc)
stats.instrument(globals())  # record tool_* runs for nesti /stats
