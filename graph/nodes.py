"""
graph/nodes.py – LangGraph node functions.

Each node is a function ``(state: IssueState) -> dict`` returning a *partial
state update* — only the fields it changes.  LangGraph merges the update into
the running state.

Conversation semantics
──────────────────────────────────────────
The stored transcript is diagnostic, not provider input. Each provider call
gets one compiled current request: issue, plan, current repository, previous
change set and latest failure. Raw responses are retained and applied intact.
Planning starts a fresh transcript, even after an interrupted previous run.

Error strategy per node
───────────────────────
• node_setup      – a refused claim returns ``failure_reason`` and routes
                    straight to cleanup (nothing cloned, no LLM call); raises
                    on unrecoverable git errors (after removing its own
                    tempdir); TaskEngine's try/except reopens the issue.
• node_bootstrap  – a failed bootstrap or starter kit posts one note, pauses
                    the issue and returns ``failure_reason`` → cleanup; it is
                    never handed back to the pending pool to fail every poll.
• node_plan       – an unusable enabled plugin skill, or RuntimeError ("all
                    planners failed"), leaves ``plan`` empty with ``error``
                    set; route_after_plan then routes to failure.
• node_code       – catches RuntimeError ("all coders exhausted") and jumps
                    ``attempt`` to ``max_attempts`` so route_after_code routes
                    straight to failure. Unapplied code never starts a test layer.
• node_commit     – tool failures reopen the issue + notify instead of raising,
                    so the commit → cleanup edge still runs.

Test layering
───────────────────────────
node_bootstrap runs right after node_setup and guarantees the clone is a
Laravel application; node_detect_stack then runs between node_code and the
test layers and decides which of them apply to the files the attempt wrote:

    PHP touched            → phpunit [→ openapi]
    frontend touched       → vitest → playwright     (needs the preset's SPA in the repo)
    both touched           → phpunit [→ openapi] → vitest → playwright
    neither applies        → phpunit                 (never no-tests)
    frontend-only stack    → vitest → playwright     (phpunit skipped entirely)

The optional openapi layer runs when the attempt touched routes/api.php or an
app/Http/{Controllers,Resources,Requests} file in a Laravel repo that has an
API surface.

Every layer failure funnels into one escalate-and-retry node
(node_on_layer_failure), so the retry budget (max_attempts) is shared across
all four layers rather than per layer.

Task scope
──────────
node_plan decides whether the issue is backend, frontend or fullstack work
(issue text first, then the planner's ``SCOPE:`` line) and logs it as the run's
one ``SCOPE:`` line.  The scope narrows the prompts, the reference docs and the
retrieved chunks; it never gates a test layer.
"""

import html
import logging
import json
import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import git

from graph.state import IssueState
from graph.tools import (
    tool_skill_fetch, tool_gitlab_clone, tool_gitlab_create_branch, tool_gitlab_open_branch, tool_issue_followups,
    tool_docker_run_tests, tool_gitlab_commit_and_push, tool_gitlab_open_mr,
    tool_issue_set_status, tool_detect_stack, tool_vitest_run_tests,
    tool_playwright_run_tests, tool_laravel_bootstrap, tool_openapi_export, tool_starter_kit,
    tool_skill_catalog_select, tool_skill_catalog_status, tool_quota_check,
    tool_memory_search_docs, tool_memory_find_similar, tool_memory_remember_solution,
    tool_memory_remember_failure, tool_memory_recall_failures,
    tool_memory_forget_episodes,
    tool_issue_domain_answer, tool_issue_ask_domain, tool_app_facts, tool_plugin_skills, tool_plugin_pr_ready,
    tool_issue_scaffold_answer, tool_issue_ask_scaffold, tool_issue_pause_with_note,
    tool_issue_record_claim, tool_issue_release_claim, tool_issue_drop_claim, tool_project_record,
    _STACK_SCAN_PRUNE, _composer_requires,
)
import auth_profile as auth_profiles
import backend_preset
import forge
import frontend_preset
from forge import failed_run_marker
from issue_domain import (
    classify as classify_domain,
    codebase_wide,
    detect as detect_domain,
    domain_catalog,
    file_targets,
    selection,
)
from issue_scope import ScopeDecision, classify_issue, declared_scope, documentation_only, widen
from llm_client import LLMClient
from project_layout import (
    SCAFFOLD_BACKEND_DIR, UNSUPPORTED_NOTE, LayoutError, UnsupportedProjectError, app_mode, clone_layout,
    spa_dir_for,
)
from conversation_store import ConversationStore
from prompt_builder import (
    build_plan_prompt, build_code_prompt, drop_injected_chunks, format_catalog_for_prompt,
)
import code_skeleton
from layer_output import condense
from telegram_notifier import notify as telegram_notify

logger = logging.getLogger(__name__)

_llm = LLMClient()
_store = ConversationStore()

# Output budgets. Both are applied by layer_output.condense, which strips
# installer chatter and keeps the TAIL — the assertion failure and the
# `Tests: N failed` summary are always last, so slicing from the front used to
# leave a note containing nothing but npm advisories.
#
# The reopen note is the only thing a human sees on a failed issue, and 1000
# chars of *condensed* output is still thin for a PHPUnit stack trace; GitLab
# comments have no practical size limit, so the budget is 3000.
_MAX_NOTE_CHARS = 3000
_MAX_MR_TEST_OUTPUT_CHARS = 2000

# Documented /api paths listed in the Merge Request body.  A large API surface
# would otherwise bury the test output under hundreds of bullet lines.
_MAX_MR_OPENAPI_PATHS = 40

# Fallback when the initial state somehow lacks max_attempts (unit tests).
_ENV_MAX_ATTEMPTS = int(os.environ.get("MAX_CODE_RETRIES", "2")) + 1

# retrieval sizes. Qdrant is asked for more chunks than a prompt keeps
# so that dropping the passages the keyword catalog already injected still
# leaves a full set of complementary ones.
_DOC_CHUNK_SEARCH_LIMIT = 8
_DOC_CHUNK_KEEP = 6
_DOC_RERANK_SEARCH_LIMIT = 20
# The failure text used to query episodic memory is condensed exactly like the
# stored episodes (semantic_cache._EPISODE_OUTPUT_LIMIT); embedding the raw
# output would embed its first 512 tokens — installer chatter, not the error.
_EPISODE_QUERY_CHARS = 1200

# Corrective feedback for an unapplied coding response, before any test layer.
_NO_FILE_BLOCKS_OUTPUT = (
    "No file changes could be applied or tested. Output each created file in "
    "full using '### FILE: <path>' blocks, each change to an existing file as "
    "'### EDIT: <path>' search/replace pairs (or a FILE block) and each requested "
    "physical removal using '### DELETE: <path>' directives."
)

# Reference-doc lanes per scope: (PrimeVue component docs, Laravel topic docs).
# A backend issue spends no catalog budget on PrimeVue pages and a frontend
# issue none on Laravel topics.  The code prompt keeps one topic doc instead of
# two to leave room for the plan itself.
_PLAN_CATALOG_LIMITS = {"backend": (0, 2), "frontend": (3, 0), "fullstack": (3, 2)}
_CODE_CATALOG_LIMITS = {"backend": (0, 1), "frontend": (3, 0), "fullstack": (3, 1)}


def _catalog_limits(phase: str, scope: str) -> tuple[int, int]:
    """(component, topic) document counts of *phase*; a scope with backend topics gets the backend preset's count."""
    limits = _PLAN_CATALOG_LIMITS if phase == "plan" else _CODE_CATALOG_LIMITS
    components, topics = limits.get(scope, limits["fullstack"])
    preset = backend_preset.current()
    return components, topics and (preset.plan_topics if phase == "plan" else preset.code_topics)


# Qdrant payload filter per scope.  A fullstack scope searches both stacks.
def _scope_doc_stack(scope: str) -> str:
    """The doc-search stack for a narrow *scope*; "" for fullstack."""
    return {"backend": backend_preset.current().stack, "frontend": frontend_preset.current().stack}.get(scope, "")


# Why the frontend cannot be changed (node_bootstrap's "api" mode / non-preset "folder"): the sentence the
# MR body and the closing note carry for a UI request, and the pause note for a frontend-only issue.
_FRONTEND_NOTES = {
    "api": "The frontend is disabled for this Nesti installation (NESTI_APP_MODE=api); "
           "only the backend part was implemented.",
    "folder": "The frontend folder {spa_dir}/ is not a {spa_label}, so Nesti left it untouched; "
              "only the backend part was implemented.",
}
_FRONTEND_ONLY_NOTES = {
    "api": "This issue asks only for frontend work, but the frontend is disabled for this Nesti "
           "installation (NESTI_APP_MODE=api).",
    "folder": "This issue asks only for frontend work, but the frontend folder {spa_dir}/ is not a "
              "{spa_label}, so Nesti does not change it.",
}
# The starter SPA was added beside a backend with its own authentication that could not be resolved.
_UNRESOLVED_AUTH_NOTE = (
    "The starter SPA in {spa_dir}/ uses Nesti's default sign-in wiring because this backend's own "
    "authentication could not be resolved; connecting its login to that authentication is a separate issue."
)
# A bootstrap or starter-kit failure no rewrite of the code can fix: the issue waits for a human.
_BOOTSTRAP_NOTE = (
    "Nesti could not prepare the project ({what}):\n\n{error}\n\n"
    "The issue is paused; remove the pause label once the project is fixed to retry."
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _cleared_layer_outputs() -> dict:
    """
    Empty results for every test layer, merged into node_code's return.

    The layers follow the files each attempt writes, so one attempt can run
    Vitest and the next only PHPUnit.  A red output left over from an earlier
    attempt would then be fed back as this attempt's failure
    (``_last_failure_output`` picks the newest red layer with any output),
    widen the scope on the wrong side, and reach the MR body as a layer that
    never ran on the merged code.  Clearing them in node_code's *return* keeps
    its own episodic-recall query on the failure that led to it.
    """
    return {
        "test_output": "",
        "openapi_output": "",
        "openapi_paths": [],
        "vitest_output": "",
        "playwright_output": "",
    }


def _select_catalog_skills(
    text: str, max_component_docs: int, max_topic_docs: int, max_practice_docs: int = 0
) -> list:
    """
    Pick vendored PrimeVue / Laravel / practice reference docs matching *text*.

    Selection is deterministic and offline (see ``skill_catalog``).  A missing
    or broken corpus must never block a run, so any failure degrades to an
    empty list and the prompt is built without reference documentation.

    Practice docs are cross-cutting engineering guidance, not API reference, so
    they default to zero: only the plan phase asks for one.  The plan text is
    part of the code prompt, which is how that guidance reaches the coder
    without spending the tighter code budget on it a second time.
    """
    result = tool_skill_catalog_select(
        text, max_component_docs, max_topic_docs, max_practice_docs
    )
    if not result["success"]:
        logger.warning("Skill catalog selection failed: %s", result["error"])
        return []
    selected = result["result"]
    if selected:
        logger.info(
            "Reference docs selected: %s",
            ", ".join(skill.title for skill in selected),
        )
    return selected


def _retrieve_chunks(
    text: str, catalog_skills: list, stack: str = "", limit: int = _DOC_CHUNK_SEARCH_LIMIT,
    *, phase: str = "plan", scope: str = "fullstack",
) -> list[dict]:
    """
    Semantic doc chunks from Qdrant, minus passages the catalog already injected.

    The test is on content, not URL: a catalog document is capped at 7 000
    chars, and its passages past the cap must stay retrievable.  Memory is
    optional: an unavailable store yields ``[]`` silently (the tool reports
    success with an empty list); only a genuine error is logged.
    Opt-in reranking expands candidates only after retaining the exact dense
    baseline, which is returned unchanged whenever expansion or scoring fails.
    """
    result = tool_memory_search_docs(text, stack=stack, limit=limit)
    if not result["success"]:
        logger.warning("Document memory search failed: %s", result["error"])
        return []
    injected = format_catalog_for_prompt(catalog_skills, phase, scope)
    chunks = drop_injected_chunks(result["result"], injected)[:_DOC_CHUNK_KEEP]
    if chunks:
        logger.info(
            "Retrieved doc chunks%s: %s",
            f" (stack={stack})" if stack else "",
            ", ".join(f"{c['doc_title']} — {c['heading']}" for c in chunks),
        )
    if os.environ.get("NESTI_RERANKER_ENABLED", "").strip().lower() not in {
        "true", "1", "yes", "on",
    }:
        return chunks

    started = time.monotonic()
    candidate_count = 0
    reason = "baseline_empty"
    if chunks:
        try:
            reason = "expansion_error"
            expanded = tool_memory_search_docs(
                text, stack=stack, limit=_DOC_RERANK_SEARCH_LIMIT
            )
            if not expanded["success"]:
                raise ValueError("Expansion failed")
            reason = "expansion_malformed"
            candidates = expanded["result"]
            if not isinstance(candidates, list) or not all(
                isinstance(c, dict) and isinstance(c.get("text"), str)
                for c in candidates
            ):
                raise ValueError("Malformed expansion")
            candidates = drop_injected_chunks(candidates, injected)
            candidate_count = len(candidates)
            reason = "expansion_empty"
            if candidates:
                reason = "adapter_unavailable"
                from reranker import rerank_candidates

                slots = [c["stack"] for c in chunks]
                selected = rerank_candidates(text, candidates, slots)
                return chunks if selected is None else selected
        except Exception as exc:
            # Memory enrichment must never fail the issue or expose its text.
            reason = f"{reason}:{type(exc).__name__}"
    logger.info(
        "RERANK candidates=%d scored=0 selected=%d model=unknown revision=unknown "
        "elapsed_ms=%.1f fallback=%s",
        candidate_count, len(chunks), (time.monotonic() - started) * 1000, reason,
    )
    return chunks


def _committed_paths(root: str, relatives: list[str]) -> set[str]:
    """
    The subset of *relatives* (normalised, repo-relative) committed in the
    clone's HEAD.  Empty outside a git repository or before its first commit.
    """
    if not relatives:
        return set()
    try:
        with git.Repo(root) as repo:
            if not repo.head.is_valid():
                return set()
            listed = repo.git.ls_tree("-r", "-z", "--name-only", "HEAD", "--", *relatives)
    except (git.InvalidGitRepositoryError, git.NoSuchPathError, git.GitCommandError) as exc:
        logger.debug("No committed baseline for the stale files: %s", exc)
        return set()
    return {path for path in listed.split("\0") if path}


def _commit_bootstrap(repo_path: str, message: str) -> list[str]:
    """
    Commit everything the bootstrap/starter changed in the clone, locally (the
    MR push carries it).  Returns the committed repo-relative paths; ``[]``
    when nothing changed or outside a git repository.

    With the scaffold in HEAD, ``_prune_stale_files`` restores a scaffold file
    a retry omits instead of deleting it, the MR shows a separate bootstrap
    commit, and ``commit_and_push`` still sees the coder's diff against HEAD.
    """
    try:
        with git.Repo(repo_path) as repo:
            repo.git.add(A=True)
            files = [p for p in repo.git.diff("--cached", "--name-only", "-z").split("\0") if p]
            if files:
                repo.index.commit(message)
    except (git.InvalidGitRepositoryError, git.NoSuchPathError) as exc:
        logger.debug("Bootstrap not committed: %s", exc)
        return []
    if files:
        logger.info("Bootstrap committed locally: %d file(s)", len(files))
    return files


def _prune_stale_files(
    previous: list[str], current: list[str], repo_path: str
) -> list[str]:
    """
    Revert file changes the previous attempt made that this attempt did not re-emit.

    The workspace persists across retries, so without this an attempt that
    renames a file leaves both versions behind.  For Laravel that is fatal
    rather than untidy: two ``*_create_tasks_table.php`` migrations both run
    and the second dies with "table already exists" — on every remaining
    attempt, for a reason the model cannot see in its own output.

    Retries are asked for the complete set of affected files (see
    ``ConversationStore.append_test_failure``), so anything the new response
    omits is no longer part of the change.  "Reverted" depends on the file:

    * committed in the clone (README.md, routes/api.php, …) → restored to its
      committed content.  Deleting it would put a deletion no issue asked for
      into the Merge Request — an unrequested README edit dropped on a retry
      would otherwise come back as a deleted README;
    * anything else → deleted, and directories left empty go with it, so a
      renamed package does not leave a stray tree in the Merge Request.
    """
    root = os.path.abspath(repo_path)

    def _normalised(relative: str) -> str:
        return os.path.relpath(os.path.abspath(os.path.join(root, relative)), root)

    # Compared after normalisation: "./README.md" and "README.md" are one file,
    # and reverting the spelling the current attempt did not use would undo
    # the file it just wrote.
    current_paths = {_normalised(relative) for relative in current}
    stale: dict[str, str] = {}
    for relative in previous:
        normalised = _normalised(relative)
        # Never step outside the clone, whatever the model emitted as a path.
        outside = normalised == os.pardir or normalised.startswith(os.pardir + os.sep)
        if normalised not in current_paths and not outside:
            stale[relative] = normalised
    committed = _committed_paths(root, sorted(set(stale.values())))
    reverted: list[str] = []

    for relative, normalised in stale.items():
        target = os.path.join(root, normalised)
        if normalised in committed:
            try:
                with git.Repo(root) as repo:
                    repo.git.checkout("HEAD", "--", normalised)
                reverted.append(relative)
            except git.GitCommandError as exc:
                logger.warning("Could not restore stale file %s: %s", relative, exc)
            continue
        if not os.path.isfile(target):
            continue
        try:
            os.remove(target)
            reverted.append(relative)
        except OSError as exc:
            logger.warning("Could not remove stale file %s: %s", relative, exc)
            continue
        # Walk up while directories are empty, stopping at the repo root.
        parent = os.path.dirname(target)
        while parent != root and os.path.isdir(parent) and not os.listdir(parent):
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)

    return reverted


# Directories whose contents the coder needs to know about, with the cap on how
# many entries each contributes. Migrations are listed in full: a duplicate
# create-table migration is the one mistake that cannot be recovered from.
# Entries are paths relative to the listed directory, so same-named files in
# different subdirectories stay distinguishable.
_INVENTORY_DIRS = (
    ("database/migrations", 60),
    ("database/factories", 40),
    ("database/seeders", 40),
    ("app/Models", 40),
    ("app/Http/Controllers", 40),
    ("app/Http/Resources", 40),
    ("app/Http/Requests", 40),
    ("app/Services", 40),
    ("resources/views", 40),
    ("tests/Feature", 40),
)

# Route files are quoted rather than listed: the coder must see which URIs are
# already registered, not merely that the file exists. Route files kept in
# routes/ subdirectories (loaded by api.php/web.php) are quoted too, within
# their own total; the rest are named.
_INVENTORY_ROUTE_FILES = ("routes/api.php", "routes/web.php")
_MAX_ROUTE_FILE_CHARS = 1500
_MAX_ROUTE_SUBDIR_CHARS = 8000

# Every scope quotes the default seeder so backend removals can preserve
# unrelated registrations, and bootstrap/app.php, whose withRouting() decides
# the URL prefix of routes/api.php. Only COMPLETE bodies are quoted; an
# oversized or unreadable body is named as omitted, never safe to rewrite.
_BACKEND_QUOTED_FILES = (("database/seeders/DatabaseSeeder.php", "php"), ("bootstrap/app.php", "php"))
_MAX_QUOTED_FILE_CHARS = 24000
_MAX_QUOTED_TOTAL_CHARS = 48000
# A Feature test qualifies as the convention example when it sends a request.
_HTTP_TEST_CALL = re.compile(r"\$this->(?:get|post|put|patch|delete|json)(?:Json)?\(")

# The same three sets for a Laravel for Rust backend. A new module compiles only once its parent
# file declares it, so every mod.rs/lib.rs the coder must EDIT is quoted.
_RUST_INVENTORY_DIRS = (
    ("database/migrations", 60),
    ("database/seeders", 40),
    ("src/models", 40),
    ("src/http/handlers", 60),
    ("src/http/middleware", 40),
    ("src/routes", 20),
    ("src/config", 20),
    ("tests", 60),
)
_RUST_ROUTE_FILES = ("src/routes/api.rs", "src/routes/web.rs")
_RUST_QUOTED_FILES = (
    ("Cargo.toml", "toml"), ("src/lib.rs", "rs"), ("src/app.rs", "rs"), ("src/http/mod.rs", "rs"),
    ("src/http/handlers/mod.rs", "rs"), ("src/models/mod.rs", "rs"), ("src/models/user.rs", "rs"),
    ("src/testing.rs", "rs"), ("database/seeders/mod.rs", "rs"), ("AGENTS.md", "md"),
)
_RUST_HTTP_TEST_CALL = re.compile(r"\bapp\s*\.(?:get|post|put|patch|delete)\(")


# Code search: the inline code spans an issue (and, for the coder, its plan) quotes are
# looked up in every file the inventory enumerates, so a literal that lives in a file
# nobody named (`size="LARGE"` in a third form) is quoted and listed too.
_SEARCH_MAX_TERMS = 12
_SEARCH_MAX_QUOTED = 8          # files with hits quoted in full, per application folder
_SEARCH_MAX_LISTED = 40         # path:line hits listed in the Code search section
_SEARCH_SECTION_CHARS = 4000
_SEARCH_LINE_CHARS = 160
_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_FENCED_CODE = re.compile(r"```.*?(?:```|\Z)", re.S)
# A bare path or file name: the name match already quotes it.
_PATH_SPAN = re.compile(r"[\w./-]+\.(?:php|rs|toml|vue|[cm]?[jt]sx?|json|s?css|md|ya?ml|xml|html)", re.I)
_GENERIC_SPANS = frozenset({
    "true", "false", "null", "return", "const", "let", "var", "function", "class", "public",
    "private", "this", "self", "name", "value", "type", "string", "int", "div", "span",
    "template", "script", "style", "import", "export", "default", "props", "data",
})


def _search_terms(text: str) -> list[str]:
    """The inline code spans of *text* worth searching for, in order (paths, generic words, < 3 chars dropped)."""
    terms: list[str] = []
    for span in _CODE_SPAN.findall(_FENCED_CODE.sub(" ", text or "")):
        term = span.strip()
        if (3 <= len(term) <= 120 and term not in terms and term.lower() not in _GENERIC_SPANS
                and re.search(r"[A-Za-z]", term) and not _PATH_SPAN.fullmatch(term)):
            terms.append(term)
            if len(terms) == _SEARCH_MAX_TERMS:
                break
    return terms


def _term_pattern(term: str) -> re.Pattern[str]:
    """*term* as a fixed string that never starts or ends inside a longer identifier (`LARGE` ≠ ENLARGE)."""
    return re.compile(("(?<!\\w)" if re.match(r"\w", term) else "") + re.escape(term)
                      + ("(?!\\w)" if re.search(r"\w$", term) else ""))


def _search_files(root: Path, paths: list[str], terms: list[str]) -> list[tuple[str, list[tuple[int, str, str]]]]:
    """``(path, [(line, text, term), …])`` per file under *root* holding a term, most hits first."""
    patterns = [(term, _term_pattern(term)) for term in terms]
    found: list[tuple[str, list[tuple[int, str, str]]]] = []
    for relative in paths:
        path = root / relative
        try:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                continue
            with path.open(encoding="utf-8") as handle:
                body = handle.read(_MAX_QUOTED_FILE_CHARS)
        except (OSError, UnicodeDecodeError):
            continue
        hits = [(number, line.strip()[:_SEARCH_LINE_CHARS], term)
                for number, line in enumerate(body.splitlines(), 1)
                for term, pattern in patterns if pattern.search(line)]
        if hits:
            found.append((relative, hits))
    return sorted(found, key=lambda entry: -len(entry[1]))


def _search_section(terms: list[str], found: list[tuple[str, list[tuple[int, str, str]]]]) -> str:
    """The Code search block: per term its ``path:line: text`` hits, capped; '' without terms."""
    if not terms:
        return ""
    lines = ["\nCode search — every line in the repository holding a code literal the issue quotes "
             "(path:line: text). Cover each one the request applies to, also in files whose body "
             "is not quoted above:"]
    listed, chars, omitted, omitted_files = 0, 0, 0, set()
    for term in terms:
        hits = [(path, number, text) for path, entries in found for number, text, hit in entries if hit == term]
        if not hits:
            lines.append(f"`{term}`: no occurrence")
            continue
        lines.append(f"`{term}`")
        for path, number, text in hits:
            entry = f"- {path}:{number}: {text}"
            if listed < _SEARCH_MAX_LISTED and chars + len(entry) <= _SEARCH_SECTION_CHARS:
                lines.append(entry)
                listed, chars = listed + 1, chars + len(entry)
            else:
                omitted += 1
                omitted_files.add(path)
    if omitted:
        lines.append(f"… {omitted} more hit(s) in {len(omitted_files)} file(s)")
    return "\n".join(lines)


def _inventory_listing(directory: Path) -> list[str]:
    """Every file under *directory*, relative to it, pruning dependency trees."""
    names: list[str] = []
    for dirpath, dirnames, filenames in os.walk(directory):
        # In-place mutation is what makes os.walk skip these subtrees.
        dirnames[:] = [d for d in dirnames if d not in _STACK_SCAN_PRUNE]
        names += [Path(dirpath, name).relative_to(directory).as_posix() for name in filenames]
    return sorted(names)


def _quoted_entry_files(
    root: Path, referenced_files: list[tuple[str, str]], prefix: str,
    quoted: tuple[tuple[str, str], ...], skeleton_paths: frozenset[str] = frozenset(),
    skeletons: list[str] | None = None,
) -> list[str]:
    """
    Quote complete task targets and entry bodies within one budget, never fragments.

    With *skeletons* (a list), PHP files in *skeleton_paths* are quoted as tree-sitter
    skeletons, and the prefixed paths whose skeleton quote is emitted are appended to it.
    """
    files = dict((referenced_files or []) + list(quoted))
    entries: list[tuple[str | None, str, str | None]] = []
    for relative, language in files.items():
        path = root / relative
        skeletal = skeletons is not None and relative in skeleton_paths and language == "php"
        relative = prefix + relative
        if path.is_symlink():
            entries.append((None, f"\n{relative}: exists, body omitted (symbolic link).", None))
            continue
        if not path.is_file():
            continue
        try:
            body = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            entries.append((None,
                f"\n{relative}: exists, body omitted (unreadable: {type(exc).__name__}). "
                "Do not recreate it.", None))
            continue
        label, skeleton_path = "complete", None
        if skeletal and (skeleton := code_skeleton.php_skeleton(body, _HTTP_TEST_CALL)) is not None:
            body, skeleton_path = skeleton, relative
            label = "skeleton: long method bodies elided as { … }; reference only, never emit a FILE block for it"
        if len(body) > _MAX_QUOTED_FILE_CHARS:
            telegram_notify(
                f"⚠️ Nodes :: _MAX_QUOTED_FILE_CHARS limit:{_MAX_QUOTED_FILE_CHARS} exceeded: <b>{len(body)}</b>"
                f"\nF:{relative}"
            )
            entries.append((None,
                f"\n{relative}: exists, body omitted ({len(body)} characters, over the "
                f"{_MAX_QUOTED_FILE_CHARS}-character quote limit). Do not recreate it from memory.", None))
            continue
        quote = f"\nCurrent {relative} ({label}):\n```{language}\n{body}\n```"
        omitted = (
            f"\n{relative}: exists, body omitted (the {_MAX_QUOTED_TOTAL_CHARS}-character "
            "quote budget is spent). Do not recreate it from memory."
        )
        entries.append((quote, omitted, skeleton_path))

    # Reserve every omission notice first so later files can always be named;
    # headings, fences, separators and notices all count toward the budget.
    remaining = _MAX_QUOTED_TOTAL_CHARS - len("\n\n".join(omitted for _, omitted, _ in entries))
    sections: list[str] = []
    for quote, omitted, skeleton_path in entries:
        extra = len(quote) - len(omitted) if quote is not None else 0
        if quote is not None and extra <= remaining:
            sections.append(quote)
            remaining -= extra
            if skeleton_path is not None and skeletons is not None:
                skeletons.append(skeleton_path)
        else:
            sections.append(omitted)
    return sections


def _api_contract_files(root: Path, routes: str) -> list[tuple[str, str]]:
    """Follow local API class references without executing PHP or reading dependencies."""
    files: dict[str, str] = {}
    sources = [routes]
    remaining = _MAX_QUOTED_TOTAL_CHARS
    # shortcut: conventional App namespace only; custom PSR-4/grouped imports need a PHP resolver.
    for source in sources:
        for name in re.findall(r"\bApp\\(?:[A-Za-z_]\w*\\)*[A-Za-z_]\w*", source):
            relative = "app/" + name.removeprefix("App\\").replace("\\", "/") + ".php"
            path = root / relative
            if relative in files or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            files[relative] = "php"
            if remaining <= 0:
                continue
            try:
                with path.open(encoding="utf-8") as handle:
                    body = handle.read(min(_MAX_QUOTED_FILE_CHARS, remaining) + 1)
            except (OSError, UnicodeDecodeError):
                continue
            if len(body) <= min(_MAX_QUOTED_FILE_CHARS, remaining):
                remaining -= len(body)
                sources.append(body)
    return list(files.items())


def _rust_contract_files(root: Path, routes: str) -> list[tuple[str, str]]:
    """The handler files whose module *routes* names, plus the response structs."""
    routed = [path for path in sorted((root / "src/http/handlers").glob("*.rs"))
              if re.search(rf"\b{re.escape(path.stem)}\b", routes)]
    return [(path.relative_to(root).as_posix(), "rs") for path in (*routed, root / "src/http/resources.rs")
            if path.resolve().is_relative_to(root.resolve())]


def _convention_test(
    root: Path, task_text: str, pattern: str = "tests/Feature/**/*Test.php",
    http_call: re.Pattern[str] = _HTTP_TEST_CALL,
) -> tuple[tuple[str, str], ...]:
    """
    The existing Feature test that best shows how this project's HTTP tests
    build, authorise and authenticate users, as a quote entry (or nothing).

    Only tests that send a request qualify. Task words are weighted by rarity
    across the suite, so a word every test uses counts for nothing; ties go to
    the smallest file.
    """
    tests: dict[Path, tuple[str, set[str]]] = {}
    for path in sorted(root.glob(pattern)):
        try:
            if path.resolve().is_relative_to(root.resolve()):
                body = path.read_text(encoding="utf-8")
                tests[path] = (body, set(re.findall(r"[a-z]{4,}", body.lower())))
        except (OSError, UnicodeDecodeError):
            continue
    words = set(re.findall(r"[a-z]{4,}", task_text.lower()))

    def rank(path: Path) -> tuple[float, int]:
        body, vocabulary = tests[path]
        weight = sum(math.log(len(tests) / sum(word in v for _, v in tests.values()))
                     for word in words & vocabulary)
        return weight, -len(body)

    candidates = [path for path, (body, _) in tests.items() if http_call.search(body)]
    if not candidates:
        return ()
    best = max(candidates, key=rank)
    return ((best.relative_to(root).as_posix(), best.suffix.lstrip(".")),)


def _scramble_filter_provider(root: Path) -> tuple[tuple[str, str], ...]:
    """The first provider calling ``Scramble::routes(``, as a quote entry: new /api routes must pass it."""
    for path in sorted((root / "app/Providers").glob("**/*.php")):
        try:
            if (path.resolve().is_relative_to(root.resolve())
                    and "Scramble::routes(" in path.read_text(encoding="utf-8")):
                return ((path.relative_to(root).as_posix(), "php"),)
        except (OSError, UnicodeDecodeError):
            continue
    return ()


_SPA_INVENTORY_DIRS = (("src", 80), ("e2e", 40))


def _spa_session_sources(spa_root: Path) -> tuple[tuple[str, str], ...]:
    """Without e2e/support/session.*, the first 4 src/ files holding the SPA's session storage or router."""
    preset = frontend_preset.current()
    if any((spa_root / "e2e/support" / name).exists() for name in ("session.js", "session.ts")):
        return ()
    found: list[tuple[str, str]] = []
    for rel in _inventory_listing(spa_root / "src"):
        if len(found) == 4:
            break
        if not rel.endswith(preset.source_suffixes):
            continue
        try:
            with (spa_root / "src" / rel).open(encoding="utf-8") as handle:
                body = handle.read(_MAX_QUOTED_FILE_CHARS + 1)
        except (OSError, UnicodeDecodeError):
            continue
        if any(marker in body for marker in preset.session_markers):
            found.append((f"src/{rel}", rel.rsplit(".", 1)[-1]))
    return tuple(found)



def _domain_quotes(backend: Path, domain: dict | None) -> tuple[tuple[str, str], ...]:
    """The chosen domains' route files and every PHP file of their folders, as backend-relative quote entries."""
    if not domain or not domain["selected"]:
        return ()
    bases = [f"app/{domain['root']}/{name}" for name in domain["selected"]]
    return tuple((f, "php") for f in domain["route_files"]) + tuple(
        (f"{base}/{rel}", "php") for base in bases
        for rel in _inventory_listing(backend / base) if rel.endswith(".php")
    )


def _foreign_paths(domain: dict | None) -> tuple[str, ...]:
    """Backend-relative prefixes of the unchosen domains' folders and solely-owned route files."""
    if not domain or not domain["selected"]:
        return ()
    return tuple(f"app/{domain['root']}/{name}/" for name in domain["names"]
                 if name not in domain["selected"]) + tuple(domain["foreign_route_files"])


def _repo_inventory(
    repo_path: str, layout: dict, scope: str = "fullstack", task_text: str = "",
    previous_files: list[str] | None = None, domain: dict | None = None,
    skeletons: list[str] | None = None, search_text: str | None = None,
    search: dict | None = None,
) -> str:
    """
    Describe what the cloned repository already contains, for the prompts.

    The model otherwise sees only the issue text and cannot distinguish a
    greenfield clone from an application that already has the feature's
    foundations.  Observed consequence: on a repository that already had
    ``/api/tasks``, a frontend-only issue made the coder re-emit the whole
    backend including a second ``create_tasks_table`` migration, and the PHP
    layer then failed with "table already exists" on every attempt.

    Every scope gets the backend listing, route files (including those in
    routes/ subdirectories), the default seeder and bootstrap/app.php, whose
    withRouting() fixes the API prefix. Backend/fullstack also get
    tests/TestCase.php and one existing HTTP Feature test (``_convention_test``)
    so new tests follow the project's own user and authentication setup.
    Files named by the issue or plan get complete bodies before fixed entry
    files, so modifying an existing component does not require guessing its
    implementation. Tests importing a named SFC bring their existing mount
    setup even when the issue names no test. Frontend/fullstack also get the SPA entry files
    and configs within the same bounded quote section; an SPA without e2e/support/session.*
    also gets the files that hold its session storage and router, so the coder can write the
    shared sign-in helper. API
    class references also supply validation, serialization and pagination
    contracts; a response field alone does not establish a writable field.
    A Laravel for Rust backend uses the ``_RUST_*`` sets: its routed handlers are the
    API contract, and there is no TestCase or Scramble provider.
    With *skeletons* (a list; coding prompt only) the example Feature test,
    when nobody named it, becomes a tree-sitter PHP skeleton, and its prefixed
    path is appended to it.

    Code search: the inline code spans of *search_text* (default *task_text*;
    ``_search_terms``) are looked up as fixed strings, never inside a longer
    identifier, in every file the listings enumerate (pruned, foreign domains
    excluded). Up to _SEARCH_MAX_QUOTED files per folder with hits are quoted
    after the named ones, most hits first, within the same budget, and a capped
    ``path:line: text`` Code search block ends the inventory. *search* (a dict)
    receives ``{terms, files, hits}``. Without terms nothing changes.

    Never raises: an unreadable workspace yields an empty string and the
    prompts are built without the section, exactly as before; one unreadable
    file is named, never fatal for the rest.
    """
    terms = _search_terms(task_text if search_text is None else search_text)
    found: list[tuple[str, list[tuple[int, str, str]]]] = []
    if search is not None:
        search.update(terms=terms, files=0, hits=0)
    try:
        root = Path(repo_path)
        if not root.is_dir():
            return ""

        backend = root / layout["backend"]
        source = backend_preset.current().src_dir
        dirs, quoted, route_files, http = (
            (_RUST_INVENTORY_DIRS, _RUST_QUOTED_FILES, _RUST_ROUTE_FILES, "http")
            if backend_preset.current().key == "rust"
            else (_INVENTORY_DIRS, _BACKEND_QUOTED_FILES, _INVENTORY_ROUTE_FILES, "Http"))
        app = backend / source
        custom = tuple(
            (f"{source}/{d.name}", 40) for d in sorted(app.iterdir()) if d.is_dir()
            and d.name != http and f"{source}/{d.name}" not in dict(dirs)
        ) if app.is_dir() else ()
        lines = _inventory_lines(
            backend, "" if layout["backend"] == "." else layout["backend"] + "/",
            scope, task_text, previous_files,
            dirs + custom, quoted, route_files,
            extra_quoted=_domain_quotes(backend, domain) if scope != "frontend" else (),
            foreign=_foreign_paths(domain) if scope != "frontend" else (),
            skeletons=skeletons, terms=terms, found=found,
        )
        if scope != "backend" and layout.get("frontend"):
            lines += _inventory_lines(
                root / layout["frontend"], layout["frontend"] + "/", scope, task_text,
                previous_files, _SPA_INVENTORY_DIRS,
                tuple((n, n.rsplit(".", 1)[-1]) for n in frontend_preset.current().quoted_files), (),
                extra_quoted=_spa_session_sources(root / layout["frontend"]),
                terms=terms, found=found,
            )
        if search is not None:
            search.update(files=len(found), hits=sum(len(hits) for _, hits in found))

        if not lines:
            return (
                "The repository is a freshly scaffolded Laravel application "
                "with no feature code yet."
            )
        return (
            "These files already exist in the repository. Reuse them; do not "
            "re-create them and do not add a create-table migration for a "
            "table an existing migration already creates.\n"
            + "\n".join(lines) + _search_section(terms, found)
        )
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Could not build the repository inventory: %s", exc)
        return ""


# Per preset: the relative-import pattern of a test file, and the endings tried when resolving
# a match onto a component file (React imports usually omit the extension).
_COMPONENT_IMPORTS: dict[str, tuple[re.Pattern[str], tuple[str, ...]]] = {
    "primevue": (re.compile(r"""from\s*['"](\.[^'"]+\.vue)['"]"""), ("",)),
    "react-mantine": (
        re.compile(r"""from\s*['"](\.{1,2}/[^'"]+)['"]"""),
        ("", ".tsx", ".jsx", ".ts", ".js", "/index.tsx", "/index.jsx"),
    ),
}


def _inventory_lines(
    root: Path, prefix: str, scope: str, task_text: str, previous_files: list[str] | None,
    dirs: tuple[tuple[str, int], ...], quoted: tuple[tuple[str, str], ...],
    route_files: tuple[str, ...], extra_quoted: tuple[tuple[str, str], ...] = (),
    skeletons: list[str] | None = None, foreign: tuple[str, ...] = (),
    terms: list[str] | None = None, found: list | None = None,
) -> list[str]:
    """
    Inventory lines for one application folder; every emitted path is *prefix* + relative.

    *extra_quoted* is quoted right after the files the task names, ahead of the API
    contract files and the fixed entries. Paths starting with a *foreign* prefix
    (unchosen domains) are left out of the listings, API contracts and route quotes.
    Files holding one of the code-search *terms* are quoted after the named ones
    (``_SEARCH_MAX_QUOTED``, most hits first); their prefixed hits extend *found*.
    """
    if not root.is_dir():
        return []
    rust = bool(route_files) and backend_preset.current().key == "rust"
    lines: list[str] = []
    referenced_files: list[tuple[str, str]] = [("package.json", "json")] if scope != "backend" else []
    referenced_files = [
        (path[len(prefix):], Path(path).suffix.lstrip("."))
        for path in (previous_files or []) if path.startswith(prefix)
    ] + referenced_files
    api_files: list[tuple[str, str]] = []
    test_files: list[str] = []
    listed: list[str] = []
    for relative, cap in dirs:
        directory = root / relative
        if not directory.is_dir():
            continue
        names = [n for n in _inventory_listing(directory) if not f"{relative}/{n}".startswith(foreign)]
        if not names:
            continue
        shown = names[:cap]
        suffix = f" … (+{len(names) - cap} more)" if len(names) > cap else ""
        lines.append(f"- {prefix}{relative}/: {', '.join(shown)}{suffix}")
        for name in names:
            path = f"{relative}/{name}"
            listed.append(path)
            basename = name.rsplit("/", 1)[-1]
            if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name):
                test_files.append(path)
            # The app-relative path is how sandbox output names a file ("at tests/Feature/X.php:26").
            pattern = (rf"(?<![\w./-])(?:{re.escape(prefix + path)}|{re.escape(path)}|{re.escape(basename)})"
                       r"(?![\w./-])")
            if task_text and re.search(pattern, task_text):
                language = Path(name).suffix.lstrip(".")
                referenced_files.append((path, language))

    if terms:
        hits = _search_files(root, listed, terms)
        named = {path for path, _ in referenced_files}
        referenced_files += [(path, Path(path).suffix.lstrip("."))
                             for path, _ in hits if path not in named][:_SEARCH_MAX_QUOTED]
        if found is not None:
            found += [(prefix + path, entries) for path, entries in hits]

    preset = frontend_preset.current()
    suffixes = preset.component_suffixes
    import_re, endings = _COMPONENT_IMPORTS[preset.key]
    targets = {(root / path).resolve() for path, _ in referenced_files if path.endswith(suffixes)}
    e2e_names = {re.sub(r"(?<!^)(?=[A-Z])", "-", path.stem).lower() for path in targets}
    # shortcut: relative component imports; Vite aliases need a resolver for alias-only suites.
    for relative in test_files if targets else []:
        path = root / relative
        if relative.startswith("e2e/") and path.name.split(".")[0] in e2e_names:
            referenced_files.append((relative, path.suffix.lstrip(".")))
            continue
        if not path.resolve().is_relative_to(root.resolve()):
            continue
        try:
            with path.open(encoding="utf-8") as handle:
                body = handle.read(_MAX_QUOTED_FILE_CHARS + 1)
        except (OSError, UnicodeDecodeError):
            continue
        imports = import_re.findall(body)
        if any((path.parent / f"{name}{ending}").resolve() in targets for name in imports for ending in endings):
            referenced_files.append((relative, path.suffix.lstrip(".")))

    api_context = task_text
    if scope == "frontend":
        for relative, _ in referenced_files:
            path = root / relative
            if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                with path.open(encoding="utf-8") as handle:
                    api_context += "\n" + handle.read(_MAX_QUOTED_FILE_CHARS)
            except (OSError, UnicodeDecodeError):
                continue

    rust_routes = ""
    for relative in route_files:
        route_file = root / relative
        if not route_file.is_file():
            continue
        try:
            body = route_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            lines.append(f"\n{prefix}{relative}: exists, body omitted (unreadable: {type(exc).__name__}).")
            continue
        rust_routes += body + "\n"
        if relative == "routes/api.php":
            contract_routes = body
            if (
                scope == "frontend" and (targets or "/api/" in task_text)
                and not re.search(r"(?:Route::|->)(?:prefix|group)\s*\(", body)
            ):
                # shortcut: literal ungrouped routes; grouped routes keep all contracts.
                relevant = [
                    route for route in re.findall(r"Route::[^;]+;", body)
                    if any(
                        re.search(rf"{re.escape('/api/' + uri.strip('/'))}(?![\w-])", api_context)
                        for uri in re.findall(r"""Route::\w+\(\s*['"]([^'"]+)['"]""", route)
                    )
                ]
                aliases = "\n".join(relevant)
                imports = []
                for name, alias in re.findall(r"use\s+(App\\[\w\\]+)(?:\s+as\s+(\w+))?;", body):
                    alias = alias or name.rsplit("\\", 1)[-1]
                    if re.search(rf"\b{re.escape(alias)}::", aliases):
                        imports.append(f"use {name};")
                contract_routes = "\n".join(imports + relevant)
            api_files = [f for f in _api_contract_files(root, contract_routes) if not f[0].startswith(foreign)]
        if len(body) > _MAX_ROUTE_FILE_CHARS:
            body = body[:_MAX_ROUTE_FILE_CHARS] + "\n… (truncated)"
        lines.append(f"\nCurrent {prefix}{relative}:\n```{Path(relative).suffix.lstrip('.')}\n{body}\n```")

    remaining = _MAX_ROUTE_SUBDIR_CHARS
    folder, pattern = ("src/routes", "**/*.rs") if rust else ("routes", "*/**/*.php")
    for path in sorted((root / folder).glob(pattern)) if route_files else []:
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            continue
        if path.relative_to(root).as_posix() in route_files:
            continue
        if path.relative_to(root).as_posix().startswith(foreign):
            continue
        relative = prefix + path.relative_to(root).as_posix()
        try:
            body = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError as exc:
            lines.append(f"\n{relative}: exists, body omitted (unreadable: {type(exc).__name__}).")
            continue
        rust_routes += body + "\n"
        if len(body) > _MAX_ROUTE_FILE_CHARS:
            body = body[:_MAX_ROUTE_FILE_CHARS] + "\n… (truncated)"
        quote = f"\nCurrent {relative}:\n```{path.suffix.lstrip('.')}\n{body}\n```"
        if len(quote) > remaining:
            lines.append(f"\n{relative}: exists, body omitted (route quote budget spent).")
            continue
        lines.append(quote)
        remaining -= len(quote)

    convention: tuple[tuple[str, str], ...] = ()
    if rust:
        if scope != "frontend":
            convention = _convention_test(root, task_text, "tests/**/*.rs", _RUST_HTTP_TEST_CALL)
        # Before the handlers: the coder cannot EDIT a mod.rs whose body the quote budget left out.
        extra_quoted = (*extra_quoted, *quoted, *convention)
        api_files = _rust_contract_files(root, rust_routes)
    elif scope != "frontend" and route_files:
        convention = _convention_test(root, task_text)
        quoted += (("tests/TestCase.php", "php"),) + convention + _scramble_filter_provider(root)
    named = {path for path, _ in referenced_files}
    skeleton_paths = frozenset({p for p, _ in convention} - named)
    lines += _quoted_entry_files(root, referenced_files + list(extra_quoted) + api_files, prefix,
                                 quoted, skeleton_paths, skeletons)
    return lines


def _last_failure_output(state: IssueState) -> tuple[str, str]:
    """
    Return ``(failure_kind, output)`` for generation rejection or the red test layer.

    Layers are checked newest-first (Playwright → Vitest → OpenAPI → PHPUnit)
    so the retry turn and the reopen note carry the failure the model actually
    has to fix.  Without this, a Vue-only issue would reopen with an empty
    note: PHPUnit never ran, so ``test_output`` is blank.
    """
    if state.get("files_written") is False:
        output = state.get("error") or _NO_FILE_BLOCKS_OUTPUT
        response = state.get("code_response", "").strip()
        if response and not state.get("error"):
            output += f"\n\nCoder response:\n{condense(response, _MAX_NOTE_CHARS)}"
        return "Code generation", output

    candidates = (
        ("Playwright (E2E tests)", state.get("playwright_passed", False),
         state.get("playwright_output", "")),
        ("Vitest (component tests)", state.get("vitest_passed", False),
         state.get("vitest_output", "")),
        ("OpenAPI documentation", state.get("openapi_passed", False),
         state.get("openapi_output", "")),
        (backend_preset.current().layer, state.get("test_passed", False), state.get("test_output", "")),
    )
    for label, passed, output in candidates:
        if not passed and output:
            return label, output
    return backend_preset.current().layer, state.get("test_output", "")


def _openapi_section(state: IssueState) -> str:
    """Render the documented API surface for the Merge Request body."""
    paths = state.get("openapi_paths") or []
    if not paths:
        return state.get("openapi_output", "")
    listing = "\n".join(f"- {path}" for path in paths[:_MAX_MR_OPENAPI_PATHS])
    if len(paths) > _MAX_MR_OPENAPI_PATHS:
        listing += f"\n- … {len(paths) - _MAX_MR_OPENAPI_PATHS} more"
    return f"{len(paths)} path(s) documented:\n{listing}"


def _test_report(state: IssueState) -> str:
    """Render the output of every layer that ran, for the Merge Request body."""
    sections: list[tuple[str, str]] = []
    if state.get("test_output"):
        sections.append((backend_preset.current().layer, state["test_output"]))
    if state.get("openapi_paths") or state.get("openapi_output"):
        sections.append(("OpenAPI", _openapi_section(state)))
    if state.get("vitest_output"):
        sections.append(("Vitest", state["vitest_output"]))
    if state.get("playwright_output"):
        sections.append(("Playwright", state["playwright_output"]))
    if not sections:
        if not state.get("run_phpunit", True) and not state.get("run_frontend", False):
            return "_No test layer ran: the change touches documentation files only._"
        sections.append((backend_preset.current().layer, ""))

    return "\n\n".join(
        f"### {label}\n```\n{condense(output, _MAX_MR_TEST_OUTPUT_CHARS)}\n```"
        for label, output in sections
    )


def _layer_path(state: IssueState, side: str) -> str:
    """Absolute folder of the layout's *side* ("backend"/"frontend") inside the clone."""
    return os.path.normpath(os.path.join(state["repo_path"], state["layout"][side]))


def _prompt_layout(state: IssueState) -> dict:
    """The layout for the prompts, with the SPA's installed versions and the backend's repository convention."""
    layout = state["layout"]
    versions: dict[str, str] = {}
    if layout.get("frontend"):
        try:
            package = json.loads(
                Path(_layer_path(state, "frontend"), "package.json").read_text(encoding="utf-8")
            )
            installed = {**package.get("devDependencies", {}), **package.get("dependencies", {})}
            versions = {name: installed[name] for name in frontend_preset.current().version_packages
                        if name in installed}
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Could not read the SPA package.json: %s", exc)
    domain_repositories = layout.get("backend") is not None and _composer_requires(
        Path(_layer_path(state, "backend")), "stemizer/laravel-domain-repositories")
    return {**layout, "spa_versions": versions, "domain_repositories": domain_repositories}


# ─────────────────────────────────────────────────────────────────────────────
# Nodes
# ─────────────────────────────────────────────────────────────────────────────

def node_setup(state: IssueState) -> dict:
    """
    Lock the issue (status → in-progress), then create the tempdir workspace,
    clone the repo, resolve its layout and create the branch.
    Re-read the provider priority and put the coder chain back on its head tier: ``_llm`` lives for the whole
    loop process, and one issue's escalations must not start the next one.

    Only a verified claim continues: the lock refuses an issue that stopped
    being pending since it was listed (paused, taken by another worker), and
    then nothing is cloned and no LLM is called
    — ``failure_reason`` routes straight to cleanup.

    A clone whose Laravel app renders its own frontend (rule 31) gets one
    refusal note and a pause, logs one ``UNSUPPORTED:`` line and goes to
    cleanup before the branch, bootstrap and any LLM call.

    An issue branch under an open MR/PR is checked out before the layout is
    read (a revision run: ``open_mr_url``, one ``REVISION:`` line); the trusted
    comments since Nesti's last MR/PR note become ``followups`` for the prompts.
    """
    logger.debug("→ node_setup")
    issue_id = state["issue_id"]
    subject = state.get("subject", f"issue-{issue_id}")
    _llm.apply_provider_priority()

    # Lock first so no other worker grabs the issue during the clone.
    lock = tool_issue_set_status(issue_id, "in_progress")
    if not lock["success"]:
        reason = f"Could not claim issue #{issue_id}: {lock['error']}"
        logger.warning("%s – leaving it untouched.", reason)
        logger.debug("← node_setup (claim refused)")
        return {"failure_reason": reason}
    workspace = tempfile.mkdtemp(prefix=f"ai-dev-{issue_id}-")
    # Our own lock, so a restart can release it (and remove this workspace and the run's
    # labelled sandboxes) if this run never finishes; MCP locks get none.
    claim = tool_issue_record_claim(issue_id, state.get("instance", ""), state.get("run_id", ""), workspace)
    if not claim["success"]:
        logger.warning("Issue #%s: %s – a restart mid-run would leave it locked.", issue_id, claim["error"])
    repo_path = os.path.join(workspace, "repo")
    # The host menu's Projects list orders projects by their last claim; never changes the run.
    recorded = tool_project_record()
    if not recorded["success"]:
        logger.warning("Issue #%s: projects registry not updated: %s", issue_id, recorded["error"])

    cloned = tool_gitlab_clone(repo_path)
    if not cloned["success"]:
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Repository clone failed: {cloned['error']}")
    # Before the layout: the open MR/PR's branch may carry the scaffold or SPA the first run added.
    reopened = tool_gitlab_open_branch(repo_path, issue_id)
    if not reopened["success"]:
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Open {forge.term('mr')} lookup failed: {reopened['error']}")

    try:
        layout = clone_layout(Path(repo_path))
    except UnsupportedProjectError as exc:
        shutil.rmtree(workspace, ignore_errors=True)
        refused = tool_issue_pause_with_note(
            issue_id, UNSUPPORTED_NOTE.format(reason=exc.reason, spa=frontend_preset.current().note_label))
        if not refused["success"]:
            raise RuntimeError(f"Unsupported project note failed: {refused['error']}") from exc
        logger.warning(f"UNSUPPORTED: paused · {forge.term('forge')} issue #%s · %s", issue_id, exc.reason)
        logger.debug("← node_setup (unsupported project)")
        return {"failure_reason": f"Paused: the project is unsupported ({exc.reason})"}
    except LayoutError as exc:
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Project layout: {exc}") from exc

    branch_name, open_mr_url = reopened["result"]["branch_name"], reopened["result"]["mr_url"]
    followups = tool_issue_followups(issue_id)
    if not followups["success"]:
        shutil.rmtree(workspace, ignore_errors=True)
        raise RuntimeError(f"Follow-up comment lookup failed: {followups['error']}")
    if open_mr_url and not followups["result"]:
        # Nothing new to do: the open MR/PR already implements the issue as written.
        shutil.rmtree(workspace, ignore_errors=True)
        closed = tool_issue_set_status(
            issue_id, "closed",
            note=f"Nesti developer: reopened without a new comment; {forge.term('mr')} {open_mr_url} "
                 "already implements this issue. Comment what to change, then reopen it.",
        )
        if not closed["success"]:
            raise RuntimeError(f"Issue close failed: {closed['error']}")
        logger.info(f"REVISION: skipped · %s · {forge.term('forge')} issue #%s · no follow-up comment",
                    open_mr_url, issue_id)
        logger.debug("← node_setup (reopened without a follow-up comment)")
        return {"failure_reason": f"Reopened without a follow-up comment: {open_mr_url} already implements it"}
    if not branch_name:
        branched = tool_gitlab_create_branch(repo_path, issue_id, subject)
        if not branched["success"]:
            shutil.rmtree(workspace, ignore_errors=True)
            raise RuntimeError(f"Branch creation failed: {branched['error']}")
        branch_name = branched["result"]["branch_name"]

    if open_mr_url:
        logger.info(f"REVISION: %s · {forge.term('forge')} issue #%s · %d follow-up comment(s)",
                    open_mr_url, issue_id, len(followups["result"]))
    logger.debug("← node_setup (workspace=%s, branch=%s)", workspace, branch_name)
    return {
        "workspace": workspace,
        "repo_path": repo_path,
        "base_sha": cloned["result"]["head_sha"],
        "branch_name": branch_name,
        "open_mr_url": open_mr_url,
        "followups": followups["result"],
        "layout": layout,
    }


def _issue_description(state: IssueState) -> str:
    """The issue description plus its trusted follow-up comments, as every node reads the issue."""
    return "\n\n".join([state["issue"].get("description", "") or "", *(state.get("followups") or [])])


def _scaffold_choice(state: IssueState) -> dict:
    """
    The greenfield API skeleton the issue's trusted human chose, or the scaffold
    question posted and the issue paused (``failure_reason`` → cleanup, before
    bootstrap and any LLM call).  Laravel for Rust has a single skeleton: nothing
    is asked.  Logs exactly one ``SCAFFOLD:`` line.
    """
    issue_id = state["issue_id"]

    def log(value: str, basis: str) -> None:
        logger.info(f"SCAFFOLD: %s · {forge.term('forge')} issue #%s · %s", value, issue_id, basis)

    if backend_preset.current().key == "rust":
        log("default", "Laravel for Rust has one blank project")
        return {"scaffold": "default"}

    answered = tool_issue_scaffold_answer(issue_id)
    if not answered["success"]:
        shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
        raise RuntimeError(f"Scaffold answer lookup failed: {answered['error']}")
    if answered["result"]:
        log(answered["result"], f"answered in {forge.term('forge')}")
        return {"scaffold": answered["result"]}
    asked = tool_issue_ask_scaffold(issue_id)
    if not asked["success"]:
        shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
        raise RuntimeError(f"Scaffold question failed: {asked['error']}")
    log("asked", "empty repository, no answer yet")
    return {"failure_reason": "Paused for the scaffold question: the target repository is empty"}


def node_detect_domain(state: IssueState) -> dict:
    """
    Decide which domain of a domain-split backend the issue changes, before planning.

    A greenfield clone or a backend without domains gets ``domain: None`` and the
    run continues unchanged.  Otherwise an earlier human answer to Nesti's
    question wins, then issue_domain.detect (every stated domain plus every
    domain owning a named route), then the planner classification (accepted
    only when exactly one domain is plausible).  A frontend-scope issue, one
    whose only targets are explicit file paths outside every domain, or a
    codebase-wide request (issue_domain.codebase_wide, or the planner's
    ``codebase_wide`` mark in that classification) skips the decision with no
    domain filter; for a frontend scope node_plan decides it after planning when the
    planner widens the scope (``_widened_domain``), and the DOMAIN line names
    what detect would pick then.  When nothing decides, the issue gets the domain question and is
    paused; ``failure_reason`` routes to cleanup.  Logs exactly one ``DOMAIN:``
    line per invocation.

    An empty clone (no backend, no frontend) instead needs the API skeleton to
    scaffold — unless the issue is frontend-only and this installation cannot
    build a frontend (``NESTI_APP_MODE=api``): ``_pause_frontend_only`` then
    posts the one frontend-only note and pauses the issue, so the scaffold
    question is never asked.  Otherwise ``_scaffold_choice`` reads the answer
    to Nesti's scaffold question or asks it and pauses the issue.
    """
    logger.debug("→ node_detect_domain")
    issue_id = state["issue_id"]

    def log(value: str, basis: str) -> None:
        logger.info(f"DOMAIN: %s · {forge.term('forge')} issue #%s · %s", value, issue_id, basis)

    layout = state.get("layout") or {}
    if layout.get("backend") is None:
        log("none", "greenfield repository")
        if layout.get("frontend") is None:
            paused = _pause_frontend_only(state, _frontend_plan(state))
            if paused:
                logger.debug("← node_detect_domain (frontend-only issue paused)")
                return {"domain": None, **paused}
            return {"domain": None, **_scaffold_choice(state)}
        return {"domain": None}
    catalog = domain_catalog(Path(_layer_path(state, "backend")))
    if catalog is None:
        log("none", "no domain architecture")
        return {"domain": None}
    names = [d["name"] for d in catalog["domains"]]
    subject = state.get("subject", "")
    description = _issue_description(state)
    if documentation_only(subject, description):
        log("skipped", "documentation-only issue")
        return {"domain": selection(catalog, [])}
    if classify_issue(subject, description).scope == "frontend":
        decision = detect_domain(subject, description, catalog)
        if decision.domains and not decision.ask:
            log("skipped", f"frontend scope; {', '.join(decision.domains)} if the planner widens it "
                           f"({decision.basis})")
        else:
            log("skipped", "frontend scope; decided after planning if the planner widens it")
        return {"domain": selection(catalog, [])}
    targets = file_targets(subject, description, catalog)
    if targets:
        log("skipped", "explicit file targets: " + ", ".join(targets))
        return {"domain": selection(catalog, [])}
    if codebase_wide(subject, description, catalog):
        log("skipped", "codebase-wide request")
        return {"domain": selection(catalog, [])}

    answered = tool_issue_domain_answer(issue_id, names)
    if not answered["success"]:
        shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
        raise RuntimeError(f"Domain answer lookup failed: {answered['error']}")
    domains, basis = answered["result"], f"answered in {forge.term('forge')}"
    if not domains:
        decision = detect_domain(subject, description, catalog)
        domains, basis = list(decision.domains), decision.basis
        if not domains and not decision.ask:
            picked, reason, wide = classify_domain(subject, description, catalog, _llm)
            if wide:
                log("skipped", f"planner: codebase-wide request ({reason})")
                return {"domain": selection(catalog, [])}
            if len(picked) == 1:
                domains, basis = picked, f"planner: {reason}"
            else:
                basis = (reason if not picked and reason.startswith("classification failed")
                         else f"planner found {len(picked)} plausible domains: {', '.join(picked) or 'none'}")
    if not domains:
        asked = tool_issue_ask_domain(issue_id, names)
        if not asked["success"]:
            shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
            raise RuntimeError(f"Domain question failed: {asked['error']}")
        log("asked", basis)
        return {"domain": None, "failure_reason": f"Paused for a domain question: {basis}"}
    log(", ".join(domains), basis)
    return {"domain": selection(catalog, domains)}


def _frontend_plan(state: IssueState) -> dict:
    """
    The run's frontend decision from ``NESTI_APP_MODE``, before any Docker work.

    result: {"layout" (the run's layout; api mode drops its SPA), "spa_dir",
    "decision" (classify_issue), "unavailable" ("" | "api" | "folder": why the
    frontend cannot be changed), "asks_ui", "verdict" ("add" | "skipped"), "basis"}.
    """
    layout = dict(state.get("layout") or {})
    greenfield = layout.get("backend") is None and layout.get("frontend") is None
    spa_dir = spa_dir_for(SCAFFOLD_BACKEND_DIR if greenfield else layout["backend"])
    decision = classify_issue(state.get("subject", ""), state["issue"].get("description", "") or "")
    unavailable = ""
    if app_mode() == "api":
        ignored, layout["frontend"], unavailable = layout.get("frontend"), None, "api"
        verdict, basis = "skipped", "api mode" + (f", existing SPA {ignored}/ ignored" if ignored else "")
    elif layout.get("frontend"):
        verdict, basis = "skipped", f"spa mode, existing SPA {layout['frontend']}/"
    elif os.path.lexists(os.path.join(state["repo_path"], spa_dir)):
        verdict, basis, unavailable = (
            "skipped", f"spa mode, {spa_dir}/ is not a {frontend_preset.current().spa_label}", "folder")
    else:
        verdict, basis = "add", "spa mode, no SPA folder"
    asks_ui = decision.scope != "backend" and decision.basis != "no signals"
    if unavailable and asks_ui:
        basis += f"; issue asks for a user interface ({decision.evidence()})"
    return {"layout": layout, "spa_dir": spa_dir, "decision": decision, "unavailable": unavailable,
            "asks_ui": asks_ui, "verdict": verdict, "basis": basis}


def _log_starter(issue_id: int, verdict: str, basis: str) -> None:
    """The run's one ``STARTER:`` line."""
    logger.info(f"STARTER: %s · {forge.term('forge')} issue #%s · %s", verdict, issue_id, basis)


def _pause_frontend_only(state: IssueState, plan: dict) -> dict | None:
    """
    Note + pause a frontend-only issue whose frontend *plan* cannot serve; None otherwise.

    Logs the run's STARTER line and one ``FRONTEND:`` line; the returned
    ``failure_reason`` routes to cleanup before bootstrap and any LLM call.
    """
    unavailable = plan["unavailable"]
    if not unavailable or plan["decision"].scope != "frontend":
        return None
    issue_id = state["issue_id"]
    _log_starter(issue_id, plan["verdict"], plan["basis"])
    paused = tool_issue_pause_with_note(issue_id, _FRONTEND_ONLY_NOTES[unavailable].format(
        spa_dir=plan["spa_dir"], spa_label=frontend_preset.current().spa_label))
    if not paused["success"]:
        shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
        raise RuntimeError(f"Frontend-only note failed: {paused['error']}")
    logger.warning(f"FRONTEND: paused · {forge.term('forge')} issue #%s · frontend-only issue; %s",
                   issue_id, plan["basis"].split(";")[0])
    return {"layout": plan["layout"], "failure_reason": "Paused: the issue asks only for frontend work, "
                                                        "which this installation cannot change"}


def node_bootstrap(state: IssueState) -> dict:
    """
    Guarantee the clone holds a Laravel 13 + Scramble API, plus the SPA ``NESTI_APP_MODE`` allows.

    A greenfield repository gets the API skeleton its issue chose (``scaffold``,
    answered in node_detect_domain) scaffolded in ``webservice/`` inside the PHP
    sandbox; an existing Laravel app is topped up with what it lacks.

    The frontend follows the install-time mode, never the issue text; exactly
    one ``STARTER:`` line records the decision:
      - ``spa``: an existing SPA of the active preset is kept; without one, the
        preset's starter kit fills the absent conventional folder (``frontend/``, or
        ``.frontend/`` beside a root app); a conventional folder that is not such an SPA is never
        touched and the run is backend-only.
      - ``api``: no starter kit, and an existing SPA is ignored for the run.
    When the frontend is unavailable (``api``, or that other folder) and the
    issue asks for a user interface, ``frontend_note`` tells the MR and the
    closing note that only the backend part was implemented; a frontend-only
    issue instead gets one note and a pause (one ``FRONTEND:`` line) and goes
    to cleanup before any sandbox or LLM work.

    Whatever bootstrap and starter changed is committed locally before coding;
    only a scaffold's or starter kit's files are returned to gate the test
    layers — top-up wiring of an existing app never decides a layer.

    A non-Laravel PHP project, or a starter kit that cannot apply, is a
    configuration error no model can fix by rewriting its code: the issue gets
    one note and a pause (``_pause_bootstrap``, one ``BOOTSTRAP:`` line) and
    ``failure_reason`` routes to cleanup, so it is never retried every poll.

    Before the starter kit the backend's authentication profile is resolved
    (``auth_profile.resolve``; planner calls only when the starter SPA is
    added to a non-standard backend) and logged as the run's one ``AUTH:``
    line; it shapes the starter kit and the prompts, never a gate.
    """
    logger.debug("→ node_bootstrap")
    plan = _frontend_plan(state)
    paused = _pause_frontend_only(state, plan)
    if paused:
        logger.debug("← node_bootstrap (frontend-only issue paused)")
        return paused
    issue_id, repo = state["issue_id"], state["repo_path"]
    layout, spa_dir, unavailable, verdict = plan["layout"], plan["spa_dir"], plan["unavailable"], plan["verdict"]
    greenfield = layout.get("backend") is None and layout.get("frontend") is None

    if greenfield:
        result = tool_laravel_bootstrap(os.path.join(repo, SCAFFOLD_BACKEND_DIR),
                                        domain_focused=state.get("scaffold") == "domain")
        layout = {"backend": SCAFFOLD_BACKEND_DIR, "frontend": None}
    else:
        result = tool_laravel_bootstrap(
            _layer_path(state, "backend"),
            spa_path=_layer_path(state, "frontend") if layout["frontend"] else "",
        )
    if not result["success"]:
        logger.debug("← node_bootstrap (bootstrap failed)")
        return _pause_bootstrap(state, "Laravel bootstrap", result["error"])

    detail = result["result"]
    if detail["created"]:
        logger.info(
            "Laravel skeleton scaffolded (mode=%s): %s", detail["mode"], detail["reason"]
        )
    else:
        logger.info(
            "Existing Laravel application detected (mode=%s): %s",
            detail["mode"],
            detail["reason"],
        )

    backend = os.path.join(repo, layout["backend"])
    profile = auth_profiles.resolve(Path(backend), layout["backend"], _llm if verdict == "add" else None)
    logger.info(f"AUTH: %s · {forge.term('forge')} issue #%s · %s",
                profile["status"], issue_id, auth_profiles.summary(profile))

    reasons, gates, note = [detail["reason"]], detail["created"], ""
    if verdict == "add":
        starter = tool_starter_kit(repo, layout["backend"], spa_dir, profile)
        if not starter["success"]:
            _log_starter(issue_id, "failed", plan["basis"])
            logger.debug("← node_bootstrap (starter kit failed)")
            return _pause_bootstrap(state, "starter kit", starter["error"])
        layout, gates = {**layout, "frontend": spa_dir}, True
        reasons.append(starter["result"]["reason"])
        if starter["result"]["backend"]:
            verdict = f"added {spa_dir}/ (roles: {starter['result']['variant']})"
        else:
            verdict = f"added {spa_dir}/ (SPA only)"
            if profile["status"] == "unresolved":
                note = _UNRESOLVED_AUTH_NOTE.format(spa_dir=spa_dir)
    _log_starter(issue_id, verdict, plan["basis"])

    files = _commit_bootstrap(repo, "Nesti bootstrap\n\n" + "\n".join(reasons))
    logger.debug("← node_bootstrap (created=%s)", detail["created"])
    if unavailable and plan["asks_ui"]:
        note = _FRONTEND_NOTES[unavailable].format(spa_dir=spa_dir, spa_label=frontend_preset.current().spa_label)
    return {"is_laravel": True, "bootstrapped": detail["created"], "layout": layout,
            "bootstrap_files": files if gates else [], "auth_profile": profile, "frontend_note": note}


def _pause_bootstrap(state: IssueState, what: str, error: str) -> dict:
    """
    Note + pause the issue after *what* failed during bootstrap; logs one ``BOOTSTRAP:`` line.

    The returned ``failure_reason`` routes to cleanup (which removes the
    workspace); only a note or pause that cannot be applied still raises.
    """
    issue_id = state["issue_id"]
    paused = tool_issue_pause_with_note(issue_id, _BOOTSTRAP_NOTE.format(
        what=what, error=condense(error, _MAX_NOTE_CHARS)))
    if not paused["success"]:
        shutil.rmtree(state.get("workspace") or "", ignore_errors=True)
        raise RuntimeError(f"{what} failed: {error}; the pause note failed: {paused['error']}")
    logger.warning(f"BOOTSTRAP: paused · {forge.term('forge')} issue #%s · %s: %s",
                   issue_id, what, (error.splitlines() or [""])[0])
    return {"failure_reason": f"Paused: {what} failed"}


def node_load_skills(state: IssueState) -> dict:
    """Fetch skill documentation URLs found in the issue."""
    logger.debug("→ node_load_skills")
    issue_id = state["issue_id"]
    logger.info("Loading skill URLs for issue #%s …", issue_id)

    result = tool_skill_fetch(state["issue"])
    skills = result.get("result", []) if result["success"] else []
    if not result["success"]:
        # parity: unexpected skill-loading errors are reported but
        # never block the pipeline.
        logger.warning(
            "Skill loading failed for issue #%s: %s", issue_id, result["error"]
        )
        telegram_notify(
            f"⚠️ Skill loading error for issue <b>#{issue_id}</b> – "
            f"<i>{state.get('subject', '')}</i>\n"
            f"<code>{result['error']}</code>\n"
            f"Continuing without skill documentation."
        )

    status = tool_skill_catalog_status()
    if status["success"] and status["result"].get("available"):
        catalog = status["result"]
        preset = frontend_preset.current()
        library = preset.display.split()[0]
        framework = backend_preset.current().display.rpartition(" ")[0]
        logger.info(
            "Skill catalog ready: %d %s component doc(s), %d %s topic(s) "
            "(%s %s / %s %s).",
            catalog["components"],
            library,
            catalog["topics"],
            framework,
            library,
            catalog[f"{preset.registry_key}_version"],
            framework,
            catalog["laravel_branch"],
        )
    else:
        logger.warning(
            "Vendored skill catalog unavailable – run scripts/fetch_skills.py. "
            "Prompts will carry no %s/%s reference documentation.",
            backend_preset.current().display.rpartition(" ")[0],
            frontend_preset.current().display.split()[0],
        )

    logger.info("Loaded %d skill(s) for issue #%s.", len(skills), issue_id)
    logger.debug("← node_load_skills")
    return {"skills": skills}


def _log_scope(issue_id: int, scope: str, decision: ScopeDecision, planner: str) -> None:
    """
    Emit the run's one SCOPE line: the scope the coder works in first, then its
    two sources — the issue-text classification and the planner's declaration
    ("no declaration" / "failed" when there is none).
    """
    logger.info(
        f"SCOPE: %s · {forge.term('forge')} issue #%s · issue text: %s (%s) · planner: %s",
        scope, issue_id, decision.scope, decision.evidence(), planner,
    )


def _app_facts(state: IssueState, scope: str, widened: str = "", docs_only: bool = False) -> str:
    """
    Boost facts of the backend at the cloned HEAD for the prompts; logs the run's one ``APP FACTS:`` line.

    *widened* (``"frontend → fullstack"``) marks an export the planner's widened scope triggered;
    *docs_only* skips the export for a documentation-only issue.
    """
    facts, backend = "", state["layout"].get("backend")
    if docs_only:
        verdict, basis = "skipped", "documentation-only issue"
    elif scope == "frontend" or backend is None:
        verdict, basis = "skipped", "frontend scope" if scope == "frontend" else "no backend"
    else:
        result = tool_app_facts(_layer_path(state, "backend"))
        if result["success"]:
            facts = result["result"]["facts"]
            verdict, basis = ("exported" if facts else "skipped"), result["result"]["reason"]
        else:
            verdict, basis = "failed", (result["error"].splitlines() or [""])[0]
    if widened:
        basis += f"; scope widened by the planner: {widened}"
    logger.info(f"APP FACTS: %s · {forge.term('forge')} issue #%s · %s", verdict, state["issue_id"], basis)
    return facts


def _widened_domain(state: IssueState) -> dict:
    """
    The domain selection for a frontend text scope the planner widened, for the code prompts.

    Deterministic detect first, else one planner classification accepted only for exactly
    one plausible domain; explicit file targets, conflicting routes or a codebase-wide
    request (deterministic or marked by the planner) give none.  Never asks or pauses.
    Logs one ``Widened domain:`` line (the run's DOMAIN line came earlier).
    """
    subject = state.get("subject", "")
    description = _issue_description(state)
    catalog = domain_catalog(Path(_layer_path(state, "backend")))
    if catalog is None:
        return {}
    decision = detect_domain(subject, description, catalog)
    domains, basis = list(decision.domains), decision.basis
    if not domains and not decision.ask:
        targets = file_targets(subject, description, catalog)
        if targets:
            basis = "explicit file targets: " + ", ".join(targets)
        elif codebase_wide(subject, description, catalog):
            basis = "codebase-wide request"
        else:
            picked, reason, wide = classify_domain(subject, description, catalog, _llm)
            if wide:
                basis = f"planner: codebase-wide request ({reason})"
            elif len(picked) == 1:
                domains, basis = picked, f"planner: {reason}"
            else:
                basis = (reason if not picked and reason.startswith("classification failed")
                         else f"planner found {len(picked)} plausible domains: {', '.join(picked) or 'none'}")
    logger.info(f"Widened domain: %s · {forge.term('forge')} issue #%s · %s",
                ", ".join(domains) or "none", state["issue_id"], basis)
    return {"domain": selection(catalog, domains)} if domains else {}


def _log_search(issue_id: int, search: dict | None, skipped: str = "") -> None:
    """The run's one ``SEARCH:`` line: the issue's code spans and what the inventory search found."""
    terms = (search or {}).get("terms") or []
    if skipped or not terms:
        logger.info(f"SEARCH: skipped · {forge.term('forge')} issue #%s · %s", issue_id, skipped or "no code spans")
        return
    logger.info(
        f"SEARCH: %s · {forge.term('forge')} issue #%s · %d term(s) (%s) · %d file(s), %d hit(s)",
        "found" if search["hits"] else "none", issue_id, len(terms),
        ", ".join(f"`{term}`" for term in terms), search["files"], search["hits"],
    )


def node_plan(state: IssueState) -> dict:
    """
    Generate implementation plan via LLM planner chain.
    Appends plan turns to the shared conversation history.

    The issue is classified first (issue_scope, offline), so the plan prompt,
    its reference docs and its retrieved chunks are narrowed to the side of the
    application the issue changes.  The planner confirms or corrects that
    scope on line 1 of its plan; the result is the scope the coder works in,
    logged as the run's one ``SCOPE:`` line.

    The enabled plugin skill bindings are snapshotted here, once per run, into
    ``plugin_skills``; node_code reuses that snapshot on every attempt.  An
    unusable enabled binding fails the run before any sandbox or LLM call.
    """
    logger.debug("→ node_plan")
    issue_id = state["issue_id"]
    logger.info("Step 1 – Generating plan for issue #%s …", issue_id)

    subject = state.get("subject", "")
    description = _issue_description(state)
    issue_text = f"{subject}\n{description}"
    decision = classify_issue(subject, description)
    docs_only = documentation_only(subject, description)
    plugins = tool_plugin_skills()
    if not plugins["success"]:
        error = f"Plugin skills unusable: {plugins['error']}"
        logger.error("Issue #%s: %s", issue_id, error)
        _log_scope(issue_id, decision.scope, decision, "not run")
        logger.info(f"APP FACTS: skipped · {forge.term('forge')} issue #%s · plugin skills unusable", issue_id)
        _log_search(issue_id, None, "plugin skills unusable")
        logger.debug("← node_plan (plugin skills unusable)")
        return {"plan": "", "scope": decision.scope, "error": error, "plugin_skills": []}
    plugin_skills = plugins["result"]
    logger.info(
        "Plugin skills · issue #%s · %s", issue_id,
        ", ".join(f"{s['package']}/{s['skill']}@{s['revision'][:12]} ({', '.join(s['phases'])})"
                  for s in plugin_skills) or "none",
    )
    components, topics = _catalog_limits("plan", decision.scope)
    catalog_skills = _select_catalog_skills(
        issue_text,
        max_component_docs=components,
        max_topic_docs=topics,
        max_practice_docs=1,
    )
    search: dict = {}
    repo_context = _repo_inventory(
        state.get("repo_path", ""), state["layout"], decision.scope, issue_text,
        domain=state.get("domain"), search=search,
    )
    _log_search(issue_id, search)
    # A frontend text scope defers its one APP FACTS line until the planner's scope is known.
    app_facts = (_app_facts(state, decision.scope, docs_only=docs_only)
                 if docs_only or decision.scope != "frontend" else "")

    # memory: how similar issues were solved before (Redis solution
    # cache) and the corpus passages the keyword catalog missed (Qdrant).
    past = tool_memory_find_similar(issue_text, limit=2)
    if not past["success"]:
        logger.warning("Solution cache lookup failed: %s", past["error"])
    past_solutions = past["result"] if past["success"] else []
    retrieved = _retrieve_chunks(
        issue_text, catalog_skills, stack=_scope_doc_stack(decision.scope),
        phase="plan", scope=decision.scope,
    )
    if past_solutions or retrieved:
        logger.info(
            "Memory: %d past solution(s), %d doc chunk(s) selected for the plan prompt.",
            len(past_solutions),
            len(retrieved),
        )
    memory_counts = {
        "retrieved_chunks": len(retrieved),
        "past_solutions": len(past_solutions),
    }

    metrics: dict = {}
    system_prompt, user_prompt = build_plan_prompt(
        state["issue"],
        skills=state.get("skills", []),
        catalog_skills=catalog_skills,
        repo_context=repo_context,
        retrieved_chunks=retrieved,
        past_solutions=past_solutions,
        scope=decision.scope,
        layout=_prompt_layout(state),
        domain=state.get("domain"),
        app_facts=app_facts,
        auth_profile=auth_profiles.prompt_block(state.get("auth_profile")),
        plugin_skills=plugin_skills,
        scope_evidence=decision.evidence(),
        followups=state.get("followups") or [],
        open_mr_url=state.get("open_mr_url", ""),
        metrics=metrics,
    )
    messages = [{"role": "user", "content": user_prompt}]
    _store.save(issue_id, messages)
    memory_counts["retrieved_chunks"] = metrics["rag_rendered"]
    logger.info("Context plan · issue #%s · %s", issue_id, metrics)
    try:
        plan = _llm.generate_plan(system_prompt, user_prompt, messages=messages)
    except RuntimeError as exc:
        # All planners failed – route_after_plan will send us to node_failure.
        logger.error("All planners failed for issue #%s: %s", issue_id, exc)
        _log_scope(issue_id, decision.scope, decision, "failed")
        if decision.scope == "frontend" and not docs_only:
            _app_facts(state, "frontend")
        logger.debug("← node_plan (failed)")
        return {
            "plan": "", "scope": decision.scope, "error": str(exc), "plugin_skills": plugin_skills,
            "messages": messages, "app_facts": app_facts, **memory_counts,
        }

    logger.debug("Plan:\n%s", plan)
    declared = declared_scope(plan)
    scope = declared or decision.scope
    if scope == "frontend" and not state["layout"].get("frontend"):
        scope = "backend"  # a planner's frontend declaration without an SPA to change: backend part only
    _log_scope(issue_id, scope, decision, declared or "no declaration")
    widened: dict = {}
    if decision.scope == "frontend" and not docs_only:
        # The planner ran without facts or domain; a widened scope still gets both in the code prompts.
        change = f"frontend → {scope}" if scope != "frontend" else ""
        app_facts = _app_facts(state, scope, change)
        if change and state.get("domain") is not None:
            widened = _widened_domain(state)
    messages = _store.append(issue_id, "assistant", plan)
    logger.debug("← node_plan")
    return {
        "plan": plan, "scope": scope, "messages": messages, "app_facts": app_facts,
        "plugin_skills": plugin_skills, **memory_counts, **widened,
    }


def node_code(state: IssueState) -> dict:
    """
    Generate code via LLM coder chain.
    Applies FILE blocks and DELETE directives. Appends code turns to the history.
    The prompt, its reference docs and its retrieved chunks follow ``scope``.
    """
    logger.debug("→ node_code")
    issue_id = state["issue_id"]
    attempt = state.get("attempt", 0) + 1
    max_attempts = state.get("max_attempts", _ENV_MAX_ATTEMPTS)
    scope = state.get("scope", "fullstack")
    logger.info(
        "Step 2 – Generating code (attempt %d/%d, scope: %s, provider: %s) …",
        attempt,
        max_attempts,
        scope,
        _llm.current_coder_name,
    )

    # The plan is part of the haystack here: it names the PrimeVue components
    # and Laravel artefacts the issue text may only have implied.
    haystack = (
        f"{state.get('subject', '')}\n"
        f"{state['issue'].get('description', '') or ''}\n"
        + "".join(f"{comment}\n" for comment in state.get("followups") or [])
        + f"{state.get('plan', '')}"
    )
    components, topics = _catalog_limits("code", scope)
    catalog_skills = _select_catalog_skills(
        haystack,
        max_component_docs=components,
        max_topic_docs=topics,
    )
    # Rebuilt every attempt: the previous attempt's own files are part of the
    # repository now, and a retry must see them rather than re-inventing them.
    # A retry also quotes the existing files its failure names (a red existing
    # test), so they are corrected in place instead of rewritten from memory.
    previous_files = state.get("written_files") or []
    # The formatted failure, not the raw output: raw sandbox output wraps paths in
    # ANSI colour codes, which hide "at tests/Feature/X.php:26" from the match.
    failure = ""
    if attempt > 1:
        layer, last_output = _last_failure_output(state)
        failure = _store.format_test_failure(last_output, layer)
    inventory_text = haystack + "\n" + failure
    skeletons: list[str] | None = [] if code_skeleton.enabled() else None
    # The failure output is matched for file names only: its backticks are no issue literals.
    search: dict = {}
    repo_context = _repo_inventory(
        state.get("repo_path", ""), state["layout"], scope, inventory_text, previous_files,
        domain=state.get("domain"), skeletons=skeletons, search_text=haystack, search=search,
    )

    # memory.  A narrow scope filters the doc search from the first
    # attempt.  A fullstack scope falls back to the detected stack, and only
    # from attempt 2: before node_detect_stack has run, ``stack`` is merely the
    # seeded default (the backend's), and filtering on it would hide every PrimeVue doc
    # from a Vue issue's first attempt.
    detected = state.get("stack", "") if attempt > 1 else ""
    stack_filter = _scope_doc_stack(scope) or (
        detected if detected in (backend_preset.current().stack, frontend_preset.current().stack) else "")
    retrieved = _retrieve_chunks(
        haystack, catalog_skills, stack=stack_filter, phase="code", scope=scope,
    )
    # The latest failure goes into the current request; recall only older episodes.
    recalled: list[dict] = []
    if attempt > 2:
        layer, last_output = _last_failure_output(state)
        rc = tool_memory_recall_failures(
            issue_id,
            state["run_id"],
            f"{layer} failure: {condense(last_output, _EPISODE_QUERY_CHARS)}",
            attempt=attempt,
            limit=2,
        )
        if not rc["success"]:
            logger.warning("Episodic memory recall failed: %s", rc["error"])
        recalled = rc["result"] if rc["success"] else []
        if recalled:
            logger.info(
                "Memory: %d earlier failed attempt(s) recalled into the code prompt.",
                len(recalled),
            )
    memory_counts = {
        "retrieved_chunks": len(retrieved),
        "recalled_failures": len(recalled),
    }

    metrics: dict = {}
    system_prompt, user_prompt = build_code_prompt(
        state["issue"],
        state.get("plan", ""),
        skills=state.get("skills", []),
        catalog_skills=catalog_skills,
        repo_context=repo_context,
        retrieved_chunks=retrieved,
        recalled_failures=recalled,
        scope=scope,
        layout=_prompt_layout(state),
        domain=state.get("domain"),
        app_facts=state.get("app_facts", ""),
        auth_profile=auth_profiles.prompt_block(state.get("auth_profile")),
        plugin_skills=state.get("plugin_skills") or [],
        followups=state.get("followups") or [],
        open_mr_url=state.get("open_mr_url", ""),
        metrics=metrics,
    )
    base_user_chars = len(user_prompt)
    if previous_files:
        user_prompt += (
            "\n\n## Previous attempt's change set\n"
            + "\n".join(f"- `{path}`" for path in previous_files)
            + "\nName every path above that the feature still needs: KEEP a change that is "
            "already right, EDIT or FILE one that needs correcting. A test-only correction still "
            "keeps the component and E2E files. Omit a path only to deliberately revert that "
            "change; retain required DELETE directives."
        )
    change_set_chars = len(user_prompt) - base_user_chars
    feedback = ""
    if attempt > 1:
        feedback = "\n\n## Latest failure\n" + failure
        user_prompt += feedback
    metrics.update(
        change_set_chars=change_set_chars, latest_failure_chars=len(feedback),
        user_chars=len(user_prompt), skeleton_files=len(skeletons or []),
        search_files=search.get("files", 0), search_hits=search.get("hits", 0),
    )
    memory_counts["retrieved_chunks"] = metrics["rag_rendered"]
    logger.info("Context code · issue #%s · attempt %d · %s", issue_id, attempt, metrics)
    messages = _store.append(issue_id, "user", user_prompt)

    try:
        code_response = _llm.generate_code(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            messages=[{"role": "user", "content": user_prompt}],
        )
    except RuntimeError as exc:
        # Every reachable coder failed: exhaust the shared budget so
        # route_after_code goes straight to failure without a test verdict.
        logger.error("All coding providers exhausted on attempt %d: %s", attempt, exc)
        logger.debug("← node_code (providers exhausted)")
        return {
            "code_response": "",
            "messages": messages,
            "files_written": False,
            "attempt": max_attempts,
            "error": str(exc),
            **_cleared_layer_outputs(),
            **memory_counts,
        }

    attribution = _llm.last_coder_attribution()
    logger.info(
        "Issue #%s – code generated by %s", issue_id, _llm.last_coder_label
    )
    messages = _store.append(issue_id, "assistant", code_response)

    from docker_runner import DockerRunner
    # Static file application needs neither a Docker client nor a container.
    apply_error = ""
    try:
        files_written, written = DockerRunner.write_files(
            code_response, state["repo_path"], skeletons or (), previous=previous_files)
    except ValueError as exc:
        files_written, written = False, []
        apply_error = f"File changes rejected: {exc}"
        logger.warning("%s", apply_error)
    if files_written:
        logger.info("Applied %d file change(s): %s", len(written), ", ".join(written))
    else:
        logger.warning("No file changes applied (attempt %d).", attempt)
        # A rejected/empty response must not lose earlier changes: the next
        # valid complete response still needs to restore omitted deletions.
        written = state.get("written_files") or []

    if files_written:
        pruned = _prune_stale_files(
            state.get("written_files") or [], written, state["repo_path"]
        )
        if pruned:
            logger.info(
                "Reverted %d stale file(s) from the previous attempt: %s",
                len(pruned), ", ".join(pruned),
            )

    logger.debug("← node_code (attempt=%d, files_written=%s)", attempt, files_written)
    return {
        "code_response": code_response,
        "messages": messages,
        "files_written": files_written,
        "written_files": written,
        "attempt": attempt,
        "error": apply_error,
        "coder_provider": attribution["provider"],
        "coder_model": attribution["model"],
        "coder_billing": attribution["billing"],
        **_cleared_layer_outputs(),
        **memory_counts,
    }


def node_detect_stack(state: IssueState) -> dict:
    """
    Decide which test layers apply to the files the last attempt wrote.

    Runs between node_code and the test layers.  Detection is automatic — the
    developer never declares the stack in the issue, and the issue's scope
    never decides a layer: a backend change skips Vitest and Playwright even
    in a repository full of .vue files, a frontend-only change skips PHPUnit,
    a code change on neither side still runs PHPUnit, and a change of
    documentation files only runs no layer.
    """
    logger.debug("→ node_detect_stack")

    # route_after_code admits only responses with accepted file operations.

    layout = state["layout"]
    written = state.get("written_files")
    # A scaffold/starter-kit bootstrap is part of the change: its files gate the
    # layers too (top-up wiring never does — node_bootstrap returns [] for it).
    result = tool_detect_stack(
        state["repo_path"],
        None if written is None else [*written, *state.get("bootstrap_files", [])],
        backend_dir=layout["backend"], frontend_dir=layout["frontend"] or "",
    )
    if not result["success"]:
        # Detection is advisory: a scan error must never strand an issue.
        # Fall back to previous behaviour and run the backend layer.
        logger.warning("Stack detection failed: %s – assuming '%s'.", result["error"], backend_preset.current().stack)
        logger.debug("← node_detect_stack (scan error)")
        return {
            "has_vue_files": False,
            "stack": backend_preset.current().stack,
            "run_phpunit": True,
            "run_frontend": False,
            "run_openapi": False,
        }

    detected = result["result"]
    stack = detected["stack"]
    has_vue = detected["has_vue"]
    run_phpunit = detected["run_phpunit"]
    run_frontend = detected["run_frontend"]
    run_openapi = detected["run_openapi"]

    logger.info(
        "Repository stack: %s (%s) – %s: %s, OpenAPI: %s, frontend layers: %s%s",
        stack,
        detected["source"],
        backend_preset.current().layer,
        "yes" if run_phpunit else "skipped",
        "yes" if run_openapi else "skipped",
        "yes" if run_frontend else "skipped",
        f" [{len(detected['vue_files'])} {frontend_preset.current().component_label} file(s)]" if has_vue else "",
    )
    if not run_phpunit and not run_frontend:
        logger.info(f"Test layers skipped · {forge.term('forge')} issue #%s · documentation-only change",
                    state.get("issue_id", "?"))
    logger.debug("← node_detect_stack (stack=%s)", stack)
    return {
        "has_vue_files": has_vue,
        "stack": stack,
        "run_phpunit": run_phpunit,
        "run_frontend": run_frontend,
        "is_laravel": detected["is_laravel"],
        "has_api_routes": detected["has_api_routes"],
        "run_openapi": run_openapi,
    }


def _log_layer_verdict(layer: str, passed: bool, state: IssueState, reason: str = "") -> None:
    """Emit the one-line verdict for a test layer.

    Exactly one line per layer run, green or red, always carrying the GitLab
    issue number and the provider/model/billing that produced the code — this
    is the line an operator greps for in `docker-compose logs`. Green goes to
    INFO, red to ERROR so a failure stays visible at any sane log level.

    The attribution comes from IssueState, written by node_code from the coder
    that actually answered: the chain head moves under escalation and would
    misattribute the run.
    """
    message = (
        f"{layer} %s · {forge.term('forge')} issue #%s · attempt %d/%d · provider: %s · "
        "model: %s · %s" + (" · reason: %s" if reason else "")
    )
    args = [
        "PASSED" if passed else "FAILED",
        state.get("issue_id", "?"),
        state.get("attempt", 0),
        state.get("max_attempts", _ENV_MAX_ATTEMPTS),
        state.get("coder_provider", "unknown"),
        state.get("coder_model", "unknown"),
        state.get("coder_billing", "unknown"),
    ]
    if reason:
        args.append(reason)
    (logger.info if passed else logger.error)(message, *args)


def node_test(state: IssueState) -> dict:
    """Run the backend tests (PHPUnit, or cargo test for a Rust backend) in the Docker sandbox."""
    logger.debug("→ node_test")


    logger.info("Running tests (attempt %d) …", state.get("attempt", 0))
    result = tool_docker_run_tests(_layer_path(state, "backend"))
    passed = result.get("result", {}).get("passed", False) if result["success"] else False
    output = (
        result.get("result", {}).get("output", "")
        if result["success"]
        else result.get("error", "")
    )

    _log_layer_verdict(backend_preset.current().layer, passed, state)

    logger.debug("← node_test (passed=%s)", passed)
    return {"test_passed": passed, "test_output": output}


def node_openapi_test(state: IssueState) -> dict:
    """
    Export the OpenAPI document and gate on its completeness.

    Reached only when route_after_phpunit saw ``run_openapi`` True, so there is
    deliberately no guard here: routing decides whether this layer applies.
    The HEAD route list an unprefixed project needs is exported at most once
    per issue run and cached in ``openapi_baseline_routes``.
    """
    logger.debug("→ node_openapi_test")
    logger.info("Exporting OpenAPI document (attempt %d) …", state.get("attempt", 0))

    cached = state.get("openapi_baseline_routes")
    result = tool_openapi_export(_layer_path(state, "backend"), cached)
    baseline = cached
    if result["success"]:
        detail = result["result"]
        passed = detail.get("passed", False)
        output = detail.get("output", "")
        paths = detail.get("paths", [])
        undocumented = detail.get("undocumented", [])
        baseline = detail.get("baseline_routes", cached)
    else:
        passed, output, paths, undocumented = False, result["error"], [], []

    if passed:
        logger.info("✓ OpenAPI: %d path(s) documented.", len(paths))
    elif undocumented:
        logger.warning(
            "OpenAPI gate failed on attempt %d – undocumented: %s",
            state.get("attempt", 0),
            ", ".join(undocumented),
        )
    else:
        logger.warning("OpenAPI gate failed on attempt %d.", state.get("attempt", 0))

    logger.debug("← node_openapi_test (passed=%s)", passed)
    return {
        "openapi_passed": passed,
        "openapi_output": output,
        "openapi_paths": paths,
        "openapi_baseline_routes": baseline,
    }


def node_vitest_test(state: IssueState) -> dict:
    """Run Vitest component tests in the Node sandbox."""
    logger.debug("→ node_vitest_test")
    logger.info("Running Vitest component tests (attempt %d) …", state.get("attempt", 0))

    result = tool_vitest_run_tests(_layer_path(state, "frontend"))
    passed = result.get("result", {}).get("passed", False) if result["success"] else False
    output = (
        result.get("result", {}).get("output", "")
        if result["success"]
        else result.get("error", "")
    )

    _log_layer_verdict("Vitest", passed, state)

    logger.debug("← node_vitest_test (passed=%s)", passed)
    return {"vitest_passed": passed, "vitest_output": output}


def node_playwright_test(state: IssueState) -> dict:
    """Run Playwright E2E tests in the browser sandbox."""
    logger.debug("→ node_playwright_test")
    logger.info("Running Playwright E2E tests (attempt %d) …", state.get("attempt", 0))

    result = tool_playwright_run_tests(_layer_path(state, "frontend"))
    passed = result.get("result", {}).get("passed", False) if result["success"] else False
    output = (
        result.get("result", {}).get("output", "")
        if result["success"]
        else result.get("error", "")
    )

    _log_layer_verdict("Playwright", passed, state)

    logger.debug("← node_playwright_test (passed=%s)", passed)
    return {"playwright_passed": passed, "playwright_output": output}


def node_on_layer_failure(state: IssueState) -> dict:
    """
    Append the failing layer's output to the conversation and escalate the
    coder tier.  Runs between any red gate and the next code attempt.

    One node serves all four layers (PHPUnit, OpenAPI, Vitest, Playwright).
    They previously had two near-identical escalation nodes that differed only
    in wording and in which flags they reset; folding them together keeps the
    feedback format and the 2000-char budget defined in exactly one place —
    ``ConversationStore.append_test_failure``.

    Every layer flag is reset so the next attempt is judged on its own results
    rather than inheriting a stale pass from the previous round.

    The retry prompt must carry the standards of the layer that failed, so a
    red layer outside the scope widens it: a frontend scope whose change broke
    PHPUnit becomes fullstack. An unapplied coding response says nothing about
    the backend or frontend and never widens the scope.
    """
    logger.debug("→ node_on_layer_failure")

    quota = tool_quota_check()
    if quota["success"]:
        for name, usage in quota["result"].items():
            remaining = usage.get("remaining")
            limit = usage.get("limit")
            # A provider with no quota-introspection API honestly reports
            # remaining=None instead of a guessed number; read that as "unknown",
            # never as "critically low".
            if remaining is None:
                continue
            if remaining < 3 or (limit and limit > 0 and (remaining / limit) < 0.1):
                telegram_notify(
                    f"⚠️ Low Quota Warning: Provider '{name}' has only {remaining} requests left."
                )
                logger.warning("Low Quota Warning for %s: %d left", name, remaining)
    else:
        logger.warning("Failed to check provider usage quota: %s", quota["error"])

    layer, failure_output = _last_failure_output(state)
    scope = state.get("scope", "fullstack")
    widened = scope
    if state.get("files_written", False):
        side = "frontend" if layer.startswith(("Vitest", "Playwright")) else "backend"
        widened = widen(scope, side)
    logger.info(
        "Retry %d/%d – %s failed, escalating coder tier%s …",
        state.get("attempt", 0),
        state.get("max_attempts", _ENV_MAX_ATTEMPTS) - 1,
        layer,
        f"; scope widened {scope} → {widened}" if widened != scope else "",
    )
    messages = _store.append_test_failure(
        state["issue_id"], failure_output, layer=layer
    )
    # After the conversation append on purpose: a memory outage must never cost
    # the pipeline its primary corrective feedback.
    stored = tool_memory_remember_failure(
        state["issue_id"], state["run_id"], state.get("attempt", 0), layer, failure_output
    )
    if not stored["success"]:
        logger.warning("Failed to store episodic memory: %s", stored["error"])
    _llm.escalate_coder()
    logger.debug("← node_on_layer_failure (%s)", layer)
    return {
        "messages": messages,
        "scope": widened,
        "test_passed": False,
        "openapi_passed": False,
        "vitest_passed": False,
        "playwright_passed": False,
    }


def _notify_plugins(issue_id: int, subject: str, mr: dict) -> None:
    """Deliver the PR-ready plugin event to the enabled subscriptions; logs and alerts only, never raises."""
    result = tool_plugin_pr_ready(mr.get("iid"))
    failures = [("plugins", result["error"])] if not result["success"] else []
    for delivery in result.get("result") or []:
        if "error" in delivery:
            failures.append((delivery["package"], delivery["error"]))
        else:  # a 202 "queued" is acceptance, not completed work
            logger.info("Plugin %s accepted the %s event of issue #%s: %s",
                        delivery["package"], forge.term("mr"), issue_id, delivery["reply"])
    for package, error in failures:
        logger.error("Plugin event delivery to %s failed for issue #%s: %s", package, issue_id, error)
        telegram_notify(
            f"⚠️ Plugin event delivery to <b>{html.escape(package)}</b> failed for issue <b>#{issue_id}</b> – "
            f"<i>{html.escape(subject)}</i>\n<code>{html.escape(str(error))}</code>"
        )


def node_commit(state: IssueState) -> dict:
    """
    Commit, push, open MR, close the issue, notify plugin subscribers, drop the history.
    A revision run (``open_mr_url``) fast-forwards the open MR/PR and gives it the new description instead.
    """
    logger.debug("→ node_commit")
    issue_id = state["issue_id"]
    subject = state.get("subject", f"issue-{issue_id}")
    revised = bool(state.get("open_mr_url"))

    commit_message = (
        f"{'fix: revise' if revised else 'feat: resolve'} issue #{issue_id} – {subject}\n\n"
        f"Automated implementation by Nesti developer.\n"
        f"Closes #{issue_id}"
    )
    pushed = tool_gitlab_commit_and_push(
        state["repo_path"], state["branch_name"], commit_message
    )
    if not pushed["success"]:
        # Unexpected git error – outer handler would have reopened
        # the issue; do the same here so the cleanup edge still runs.
        reason = f"Commit/push failed: {pushed['error']}"
        logger.error("%s (issue #%s)", reason, issue_id)
        telegram_notify(
            f"💥 Commit/push failed for issue <b>#{issue_id}</b> – "
            f"<i>{subject}</i>\n<code>{pushed['error']}</code>"
        )
        note = f"Nesti developer crashed: {pushed['error']}"
        if pushed.get("mr_url") and state.get("base_sha"):
            # The open MR stays until a human acts; re-running every poll would only repeat this note.
            issue = state.get("issue") or {}
            note += "\n\n" + failed_run_marker(
                issue.get("subject", "") or "", issue.get("description", "") or "", state["base_sha"]
            )
        tool_issue_set_status(issue_id, "new", note=note)
        logger.debug("← node_commit (push error)")
        return {"failure_reason": reason, "error": pushed["error"]}

    if not pushed["result"]["pushed"]:
        # Nothing was staged – reopened with the same note.
        logger.warning("Nothing was pushed for issue #%s.", issue_id)
        tool_issue_set_status(issue_id, "new", note="Nesti developer: no files were generated.")
        logger.debug("← node_commit (nothing pushed)")
        return {"failure_reason": "No files were generated."}

    # The attribution line is the first thing under "## Summary" on purpose:
    # a reviewer opening the MR must see which AI produced the change, and
    # whether it came from a consumer subscription or a billed platform API,
    # before reading a line of the plan.
    provider_line = (
        f"**AI provider:** {state.get('coder_provider', 'unknown')} — "
        f"{state.get('coder_billing', 'unknown')} "
        f"(model `{state.get('coder_model', 'unknown')}`)"
    )
    # Provenance from the run's own snapshot, so a receiver can match the exact standard.
    skills = "; ".join(
        f"{s['package']}/{s['skill']}@{s['revision']}"
        + (f" ({', '.join(f'{k}={v}' for k, v in sorted(s['arguments'].items()))})" if s["arguments"] else "")
        for s in state.get("plugin_skills") or []
    )
    if skills:
        provider_line += f" · plugin skills: {skills}"
    mr = tool_gitlab_open_mr(
        branch_name=state["branch_name"],
        issue_id=issue_id,
        subject=subject,
        description=(
            f"## Summary\n{provider_line}\n\n"
            + (f"{state['frontend_note']}\n\n" if state.get("frontend_note") else "")
            + f"{state.get('plan', '')}\n\n"
            f"## Test output\n"
            f"_Stack: {state.get('stack', 'php')} · "
            f"scope: {state.get('scope', 'fullstack')} · "
            f"Laravel: {state.get('is_laravel', False)} · "
            f"bootstrapped: {state.get('bootstrapped', False)} · "
            f"memory: {state.get('retrieved_chunks', 0)} doc chunk(s), "
            f"{state.get('past_solutions', 0)} past solution(s)_\n\n"
            f"{_test_report(state)}"
        ),
    )
    if not mr["success"]:
        # parity: MR failure is logged and run_once returns False;
        # the issue stays in-progress for a human to inspect, so it is no orphan for recovery.
        logger.error(f"{forge.term('mr')} creation failed for issue #%s: %s", issue_id, mr["error"])
        dropped = tool_issue_drop_claim(issue_id)
        if not dropped["success"]:
            logger.warning("Issue #%s: %s – a restart would requeue the held issue.", issue_id, dropped["error"])
        logger.debug("← node_commit (MR failed)")
        return {"failure_reason": f"{forge.term('mr')} creation failed: {mr['error']}"}

    mr_url = mr["result"]["mr_url"]
    # A lock left after an opened MR is a hold for a human; recovering it would open a duplicate.
    dropped = tool_issue_drop_claim(issue_id)
    if not dropped["success"]:
        logger.warning("Issue #%s: %s – a restart could requeue it if the close fails.", issue_id, dropped["error"])
    tool_issue_set_status(
        issue_id, "closed", note=f"Nesti developer {'updated' if revised else 'opened'} {forge.term('mr')}: {mr_url}"
        + (f"\n\n{state['frontend_note']}" if state.get("frontend_note") else ""),
    )
    _notify_plugins(issue_id, subject, mr["result"].get("mr") or {})
    # self-updating loop: the plan that produced this MR becomes the
    # next similar issue's "past experience".  Episodes die with the run —
    # a reopened issue reusing this iid must not recall them as its own.
    remembered = tool_memory_remember_solution(
        issue_id=issue_id,
        subject=subject,
        description=state["issue"].get("description", "") or "",
        plan=state.get("plan", ""),
        stack=state.get("stack", ""),
        mr_url=mr_url,
    )
    if not remembered["success"]:
        logger.warning(
            "Failed to store the solution of issue #%s: %s", issue_id, remembered["error"]
        )
    elif remembered["result"].get("stored"):
        logger.info("Solution of issue #%s stored in the solution cache.", issue_id)
    tool_memory_forget_episodes(issue_id, state["run_id"])
    # Work is done – drop the conversation history for this issue.
    _store.delete(issue_id)
    logger.debug("← node_commit (mr=%s)", mr_url)
    return {"mr_url": mr_url}


def node_failure(state: IssueState) -> dict:
    """
    All attempts exhausted, planning failed, or an unrecoverable error.
    Return the issue to the pending pool with a failure note and alert Telegram.
    """
    logger.debug("→ node_failure")
    issue_id = state["issue_id"]
    subject = state.get("subject", f"issue-{issue_id}")
    attempts = state.get("attempt", 0)

    if not state.get("plan", "").strip():
        # node_plan's error: unusable plugin skills or every planning provider exhausted.
        error = state.get("error", "") or "no plan was produced."
        reason = f"Planning failed – {error.splitlines()[0]}"
        note = f"Nesti developer: planning failed.\n{error}"
        telegram_notify(
            f"❌ Planning failed for issue <b>#{issue_id}</b> – <i>{subject}</i>\n"
            f"<code>{error}</code>\n"
            f"Reopening issue."
        )
    else:
        layer, failure_output = _last_failure_output(state)
        reason = f"{layer} failed after {attempts} attempt(s)."
        note = (
            f"Nesti developer failed to produce passing tests ({layer}).\n\n"
            f"{condense(failure_output, _MAX_NOTE_CHARS)}"
        )
        telegram_notify(
            f"❌ Issue <b>#{issue_id}</b> – <i>{subject}</i>\n"
            f"All code generation attempts exhausted. Reopening."
        )
        # Exhausted coder providers are transient quota, like a failed plan: no marker, retry next poll.
        if state.get("base_sha") and (state.get("code_response") or not state.get("error")):
            issue = state.get("issue") or {}
            note += "\n\n" + failed_run_marker(
                issue.get("subject", "") or "", issue.get("description", "") or "", state["base_sha"]
            )
        logger.error("%s failed after %d attempt(s). Reopening issue #%s.", layer, attempts, issue_id)

    tool_issue_set_status(issue_id, "new", note=note)

    # Every reopened issue starts fresh, including failures before coding.
    _store.delete(issue_id)
    tool_memory_forget_episodes(issue_id, state["run_id"])

    logger.debug("← node_failure (%s)", reason)
    return {"failure_reason": reason}


def node_cleanup(state: IssueState) -> dict:
    """Remove the tempdir workspace and the run claim once the lock is gone. Always runs (success or failure)."""
    logger.debug("→ node_cleanup")
    if state.get("workspace") and os.path.exists(state["workspace"]):
        shutil.rmtree(state["workspace"], ignore_errors=True)
        logger.info("Workspace %s removed.", state["workspace"])
    if state.get("issue_id") is not None:
        released = tool_issue_release_claim(state["issue_id"])
        if not released["success"]:
            logger.debug("Run claim of issue #%s kept: %s", state["issue_id"], released["error"])
    logger.debug("← node_cleanup")
    return {}
