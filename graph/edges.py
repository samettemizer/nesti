"""
graph/edges.py – conditional routing logic.

Each function inspects the current state and returns a string matching a key
of the corresponding ``add_conditional_edges`` mapping in graph/builder.py.

Test layering
───────────────────────────
``route_after_test`` was replaced by one router per layer:

    detect_stack ─→ phpunit_test ─→ openapi_test ─→ vitest_test
                                                 ─→ playwright_test ─→ commit

Each router skips forward over the layers that do not apply to *this change*
(the ``run_*`` gates node_detect_stack derives from the files the coder wrote):
a backend change never starts a Node container even in a repository full of
SPA component files, a frontend-only change never starts a PHP one, and a change that
did not touch the API surface never pays for a Scramble export; a change of
documentation only goes from detect_stack straight to commit.  Every layer
shares the same retry budget: ``attempt`` is incremented once per node_code
run, not once per layer, and every red gate routes to the same escalation node.

``route_after_code`` rejects unapplied responses before these layers, using
the same retry budget without assigning a failed test verdict.
``route_after_setup`` lets only a verified claim reach the clone and the LLMs.
"""

import logging
import os

from graph.state import IssueState

logger = logging.getLogger(__name__)

# Fallback when the state lacks max_attempts (e.g. isolated node tests);
# TaskEngine always seeds max_attempts from the same env var.
MAX_ATTEMPTS = int(os.environ.get("MAX_CODE_RETRIES", "2")) + 1


def _retry_or_fail(state: IssueState, retry_target: str) -> str:
    """Shared tail for every test router: retry while the budget allows."""
    if state.get("attempt", 0) < state.get("max_attempts", MAX_ATTEMPTS):
        return retry_target
    return "failure"


def route_after_setup(state: IssueState) -> str:
    """
    After node_setup:
      - the issue was claimed and cloned       → "detect_domain"
      - the claim was refused                  → "cleanup"
      - the project is unsupported (paused)    → "cleanup"

    Only a verified claim may clone, bootstrap or reach an LLM: an issue that
    stopped being pending between listing and locking (paused, taken by
    someone else) is left exactly as it is.
    """
    if state.get("failure_reason"):
        logger.debug("route_after_setup → cleanup (%s)", state["failure_reason"])
        return "cleanup"
    return "detect_domain"


def route_after_domain(state: IssueState) -> str:
    """After node_detect_domain: "bootstrap", or "cleanup" when the issue was paused for a domain or scaffold question."""
    return "cleanup" if state.get("failure_reason") else "bootstrap"


def route_after_bootstrap(state: IssueState) -> str:
    """After node_bootstrap: "load_skills", or "cleanup" when the issue was paused (frontend-only, failed bootstrap)."""
    return "cleanup" if state.get("failure_reason") else "load_skills"


def route_after_plan(state: IssueState) -> str:
    """
    After node_plan:
      - plan is non-empty → "code"
      - plan is empty (all planners failed) → "failure"
    """
    if state.get("plan", "").strip():
        logger.debug("route_after_plan → code")
        return "code"
    logger.debug("route_after_plan → failure")
    return "failure"


def route_after_code(state: IssueState) -> str:
    """Reject unapplied code before stack detection or any test-layer verdict."""
    if state.get("files_written", False):
        return "detect_stack"
    return _retry_or_fail(state, "on_layer_failure")


def route_after_detect_stack(state: IssueState) -> str:
    """
    After node_detect_stack:
      - run_phpunit (the change touched PHP, or nothing else applies) → "phpunit_test"
      - frontend-only change, or a frontend-only stack ("vue" / "react")  → "vitest_test"
      - documentation only (neither gate)                                → "commit"

    The frontend-only branch is the whole point of stack detection: a repository with
    no composer.json cannot run PHPUnit, and forcing it through that layer
    burned every retry and drove the issue to permanent failure.  run_phpunit
    is True whenever the frontend layers do not run and a non-documentation
    file changed, so an unclassified code change is still tested rather than
    waved through to commit.

    """
    if state.get("run_phpunit", True):
        logger.debug("route_after_detect_stack → phpunit_test (stack=%s)", state.get("stack"))
        return "phpunit_test"
    if not state.get("run_frontend", True):
        logger.debug("route_after_detect_stack → commit (documentation only)")
        return "commit"
    logger.debug("route_after_detect_stack → vitest_test (stack=%s)", state.get("stack"))
    return "vitest_test"


def route_after_phpunit(state: IssueState) -> str:
    """
    After node_test (PHPUnit):
      - passed + API surface touched → "openapi_test"
      - passed + frontend touched    → "vitest_test"
      - passed + backend only        → "commit"
      - failed + retries remain      → "on_layer_failure"
      - failed + no retries          → "failure"
    """
    if state.get("test_passed", False):
        if state.get("run_openapi", False):
            logger.debug("route_after_phpunit → openapi_test")
            return "openapi_test"
        if state.get("run_frontend", False):
            logger.debug("route_after_phpunit → vitest_test")
            return "vitest_test"
        logger.debug("route_after_phpunit → commit")
        return "commit"
    target = _retry_or_fail(state, "on_layer_failure")
    logger.debug("route_after_phpunit → %s", target)
    return target


def route_after_openapi(state: IssueState) -> str:
    """
    After node_openapi_test:
      - passed + frontend touched   → "vitest_test"
      - passed + backend only       → "commit"
      - failed + retries remain     → "on_layer_failure"
      - failed + no retries         → "failure"

    A red gate here means an /api route exists that the exported OpenAPI
    document does not describe.  That is a code defect the coder can fix, so it
    consumes a retry exactly like a failing assertion.
    """
    if state.get("openapi_passed", False):
        if state.get("run_frontend", False):
            logger.debug("route_after_openapi → vitest_test")
            return "vitest_test"
        logger.debug("route_after_openapi → commit")
        return "commit"
    target = _retry_or_fail(state, "on_layer_failure")
    logger.debug("route_after_openapi → %s", target)
    return target


def route_after_vitest(state: IssueState) -> str:
    """
    After node_vitest_test:
      - passed                  → "playwright_test"
      - failed + retries remain → "on_layer_failure"
      - failed + no retries     → "failure"
    """
    if state.get("vitest_passed", False):
        logger.debug("route_after_vitest → playwright_test")
        return "playwright_test"
    target = _retry_or_fail(state, "on_layer_failure")
    logger.debug("route_after_vitest → %s", target)
    return target


def route_after_playwright(state: IssueState) -> str:
    """
    After node_playwright_test:
      - passed                  → "commit"
      - failed + retries remain → "on_layer_failure"
      - failed + no retries     → "failure"
    """
    if state.get("playwright_passed", False):
        logger.debug("route_after_playwright → commit")
        return "commit"
    target = _retry_or_fail(state, "on_layer_failure")
    logger.debug("route_after_playwright → %s", target)
    return target
