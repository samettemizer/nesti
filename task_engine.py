"""
task_engine.py – thin wrapper around the LangGraph pipeline.

All flow control now lives in graph/builder.py:

    setup → detect_domain → bootstrap → load_skills → plan → code → detect_stack ⇄ phpunit /
                                              ↑                    openapi /
                                              │                    vitest /
                                              │                    playwright
                                              └── retry loop via
                                                  on_layer_failure
                                  ↓ all layers pass    ↓ retries exhausted
                                commit               failure
                                    └──→ cleanup ←──────┘

bootstrap guarantees the clone is a Laravel application; plan decides the
issue's scope (backend / frontend / fullstack) that narrows the prompts and logs
it as one ``SCOPE:`` line; detect_stack selects the layers from the files the
change touched, so a backend change never starts a Node container, a
frontend-only change never runs PHPUnit, and a change that did not touch the
API surface never pays for a Scramble export.

TaskEngine only:
  1. Polls the forge's issues for the next pending issue (via graph.tools – no
     direct issue client / repository client / DockerRunner imports here).
  2. Seeds the initial IssueState and invokes the compiled graph.
  3. Acts as the crash net: if the graph itself raises, the issue is
     reopened and a Telegram alert is sent (a paused issue refuses that
     reopen, so a crash never undoes a hold).
  4. Holds the project's orchestrator lease (run_claims) before every poll: while
     another instance holds it, loop mode stands by and a single run is refused.
     In loop mode it then swaps the project's poll heartbeat (a GitLab CI/CD or GitHub
     Actions variable) and alerts when another instance polls the same project.
  5. In loop mode, once per process, on the first poll that holds the lease:
     returns every issue an earlier orchestrator locked and never finished (its
     run claim outlived it) to the pending pool.

main.py constructs TaskEngine(poll_interval=…), calls run_once() and close() on exit.
"""

import html
import json
import logging
import os
import secrets
import socket
import threading
import time

from graph.builder import graph
from graph.state import IssueState
from graph.tools import (
    tool_issue_list_pending,
    tool_issue_set_status,
    tool_issue_reconcile_questions,
    tool_issue_recover_claims,
    tool_issue_release_claim,
    tool_issue_swap_poll_heartbeat,
)
import backend_preset
import forge
import run_claims
import stats
from telegram_notifier import notify as telegram_notify

logger = logging.getLogger(__name__)

# One foreign heartbeat can be a restarted predecessor; two in a row are a live second poller.
_FOREIGN_POLLS_TO_WARN = 2


def _cleaned(cleaned: dict) -> str:
    """'workspace + 2 sandbox(es)', '1 sandbox(es)', 'workspace' or '' for a dead run's removed leftovers."""
    parts = (["workspace"] if cleaned.get("workspace") else []) + (
        [f"{cleaned['sandboxes']} sandbox(es)"] if cleaned.get("sandboxes") else [])
    return " + ".join(parts)


class TaskEngine:
    def __init__(self, poll_interval: int = 0) -> None:
        self.poll_interval = poll_interval  # 0 = single run, no duplicate-poller check
        self._instance = f"{socket.gethostname()}-{secrets.token_hex(3)}"
        self._foreign_polls = 0
        self._heartbeat_failing = False
        self._self_replies_seen: set[tuple[int, int]] = set()
        self._claims_recovered = False
        self._lease_held = False
        self._lease_unavailable = False
        self._renew_failing = False
        self._standby = False
        self._closing = threading.Event()
        self._renewer: threading.Thread | None = None

    def _hold_lease(self) -> str | None:
        """Take or keep this project's orchestrator lease; the holder's id, None without Redis."""
        if self._lease_held:
            return self._instance
        holder = run_claims.lease_acquire(self._instance)
        if holder != self._instance:
            return holder
        self._lease_held = True
        logger.info("Orchestrator lease for %s acquired by %s.", forge.identity(), self._instance)
        if self._renewer is None:
            self._renewer = threading.Thread(target=self._renew_loop, name="nesti-lease", daemon=True)
            self._renewer.start()
        return holder

    def _renew_loop(self) -> None:
        """Renew the lease every third of its TTL for the process's whole life, also while an issue runs."""
        while not self._closing.wait(run_claims.LEASE_TTL_SECONDS / 3):
            self._renew_lease()

    def _renew_lease(self) -> None:
        """One renewal tick: extend our lease, or give it up when it is no longer ours."""
        if not self._lease_held:
            return
        renewed = run_claims.lease_renew(self._instance)
        if renewed is None:
            if not self._renew_failing:
                logger.warning("Orchestrator lease renewal failed (Redis unavailable); it expires within "
                               "%ds unless Redis recovers.", run_claims.LEASE_TTL_SECONDS)
            self._renew_failing = True
            return
        self._renew_failing = False
        if not renewed:
            # shortcut: a lease that lapsed during a run lets its new holder recover this run's claim.
            self._lease_held = False
            logger.warning("Orchestrator lease for %s lost (expired or taken over); the issue in progress "
                           "finishes, then this instance stands by.", forge.identity())

    def close(self) -> None:
        """Stop renewing and release the lease when it is still ours; called once on process exit."""
        self._closing.set()
        if self._lease_held and run_claims.lease_release(self._instance):
            logger.info("Orchestrator lease for %s released.", forge.identity())
        self._lease_held = False

    def _lease_refused(self) -> bool:
        """True when another instance holds the lease: the caller must not poll, claim or recover."""
        holder = self._hold_lease()
        if holder is None:
            if not self._lease_unavailable:
                logger.warning("Orchestrator lease unavailable (Redis); polling continues without the "
                               "single-orchestrator guard or stale-lock recovery.")
            self._lease_unavailable = True
            return False
        self._lease_unavailable = False
        if holder == self._instance:
            self._standby = False
            return False
        if not self.poll_interval:
            logger.error("Single run refused: Nesti instance %s holds the orchestrator lease for project %s.",
                         holder, forge.identity())
        elif not self._standby:
            message = (
                f"Another Nesti instance holds the orchestrator lease for project {forge.identity()}: "
                f"holder {holder}, this instance {self._instance}. Standing by until its lease is "
                f"released or expires."
            )
            logger.warning(message)
            telegram_notify(f"⚠️ {html.escape(message)}")
        self._standby = True
        return True

    def _check_other_pollers(self) -> None:
        """Swap the project's poll heartbeat; warn once per streak of another live poller."""
        now = time.time()
        swapped = tool_issue_swap_poll_heartbeat(json.dumps({"instance": self._instance, "t": now}))
        if not swapped["success"]:
            if not self._heartbeat_failing:
                logger.warning(
                    "Poll heartbeat unavailable; a second Nesti on this project cannot be "
                    "detected: %s", swapped["error"],
                )
            self._heartbeat_failing = True
            return
        self._heartbeat_failing = False
        try:
            previous = json.loads(swapped["result"]["previous"] or "null")
            other, seen = previous["instance"], float(previous["t"])
        except (TypeError, ValueError, KeyError):
            other, seen = self._instance, 0.0
        live = other != self._instance and now - seen < self.poll_interval
        self._foreign_polls = self._foreign_polls + 1 if live else 0
        if self._foreign_polls == _FOREIGN_POLLS_TO_WARN:
            message = (
                f"Multiple Nesti instances are running for the same project "
                f"{forge.identity()}: this instance {self._instance}, "
                f"other instance {other}."
            )
            logger.warning(message)
            telegram_notify(f"⚠️ {html.escape(message)}")

    def _recover_claims(self) -> None:
        """Release the locks an earlier orchestrator took and never finished; once per process."""
        self._claims_recovered = True
        recovered = tool_issue_recover_claims(instance=self._instance)
        if not recovered["success"]:
            logger.warning("Stale-lock recovery skipped: %s", recovered["error"])
            return
        result = recovered["result"]
        now = time.time()
        for entry in result["released"]:
            try:
                age = f"{(now - float(entry['t'])) / 60:.0f} min ago"
            except (TypeError, ValueError):
                age = "at an unknown time"
            cleaned = _cleaned(entry.get("cleaned") or {})
            logger.info("RECOVERED: %s issue #%s · lock released, back in the queue · claimed by %s %s · %s",
                        forge.term("forge"), entry["issue_id"], entry["instance"], age,
                        f"cleaned {cleaned}" if cleaned else "nothing to clean")
        for entry in result["dropped"]:
            if cleaned := _cleaned(entry.get("cleaned") or {}):
                logger.info("Stale run of issue #%s cleaned: %s", entry["issue_id"], cleaned)
        for error in result["errors"]:
            logger.warning("Stale-lock recovery: %s", error)

    def run_once(self) -> bool:
        """
        Pick up one pending issue and process it end-to-end via the graph.

        Returns True if a Merge Request was successfully opened, False otherwise.
        """
        if self._lease_refused():
            return False
        if self.poll_interval:
            self._check_other_pollers()
            # Holding the lease, every other claim belongs to a dead orchestrator.
            if self._lease_held and not self._claims_recovered:
                self._recover_claims()
        questions = tool_issue_reconcile_questions()
        if not questions["success"]:
            logger.error("Issue question reconciliation failed: %s", questions["error"])
        elif any(questions["result"].values()):
            r = questions["result"]
            logger.info("Issue questions: resumed %s, asked again %s, waiting %s, errors %s",
                        r["resumed"], r["asked"], r["waiting"], r["errors"])
            for reply in r["self_replies"]:
                if (reply["issue_id"], reply["note_id"]) in self._self_replies_seen:
                    continue
                self._self_replies_seen.add((reply["issue_id"], reply["note_id"]))
                message = (
                    f"Issue #{reply['issue_id']}: the reply by {reply['author']} was ignored because it "
                    f"comes from the {forge.term('forge')} token's own account; Nesti needs a dedicated "
                    f"bot account."
                )
                logger.warning(message)
                telegram_notify(f"⚠️ {html.escape(message)}")

        # ── 2. Fetch next pending issue ───────────────────────────────────
        listing = tool_issue_list_pending()
        if not listing["success"]:
            logger.error(f"Failed to query {forge.term('forge')} for pending issues: %s", listing["error"])
            return False

        issues = listing["result"]
        if not issues:
            logger.info("No work to do. Exiting.")
            return False

        issue = issues[0]  # oldest first (sort id:asc)
        issue_id: int = issue["id"]
        subject: str = issue.get("subject", f"issue-{issue_id}")
        logger.info("Fetched issue #%s: %s", issue_id, subject)

        max_attempts = int(os.environ.get("MAX_CODE_RETRIES", "2")) + 1

        # ── 3. Seed initial state ─────────────────────────────────────────
        initial_state: IssueState = {
            "issue":          issue,
            "issue_id":       issue_id,
            "subject":        subject,
            "skills":         [],
            "plugin_skills":  [],
            "plan":           "",
            "scope":          "fullstack",
            "code_response":  "",
            "repo_path":      "",
            "base_sha":       "",
            "branch_name":    "",
            "workspace":      "",
            "domain":         None,
            "app_facts":      "",
            "auth_profile":   {},
            "messages":       [],
            "attempt":        0,
            "max_attempts":   max_attempts,
            "files_written":  False,
            "written_files":  [],
            "has_vue_files":  False,
            "stack":          backend_preset.current().stack,
            "run_phpunit":    True,
            "run_frontend":   False,
            "is_laravel":        False,
            "bootstrapped":      False,
            "bootstrap_files":   [],
            "frontend_note":     "",
            "has_api_routes":    False,
            "run_openapi":       False,
            "test_output":    "",
            "test_passed":    False,
            "openapi_passed":    False,
            "openapi_output":    "",
            "openapi_paths":     [],
            "openapi_baseline_routes": None,
            "vitest_passed":     False,
            "vitest_output":     "",
            "playwright_passed": False,
            "playwright_output": "",
            "retrieved_chunks":  0,
            "past_solutions":    0,
            "recalled_failures": 0,
            "run_id":            secrets.token_hex(6),
            "instance":          self._instance,
            "mr_url":         "",
            "failure_reason": "",
            "error":          "",
        }

        # ── 4. Run the graph ──────────────────────────────────────────────
        stats.begin(issue_id, subject)
        run_claims.set_current(initial_state["run_id"])  # labels this run's sandboxes
        try:
            # A fullstack retry cycle traverses up to 7 nodes (on_layer_failure →
            # code → detect_stack → phpunit_test → openapi_test → vitest_test →
            # playwright_test), and setup → detect_domain →
            # bootstrap → load_skills → plan adds a fixed prologue; size the recursion limit
            # so large MAX_CODE_RETRIES values never trip LangGraph's default of 25.
            final_state = graph.invoke(
                initial_state,
                config={"recursion_limit": max(25, 17 + 9 * max_attempts)},
            )
            if final_state.get("mr_url"):
                logger.info(f"Issue #%s done – {forge.term('mr')}: %s", issue_id, final_state["mr_url"])
                return True
            logger.info(
                f"Issue #%s finished without {forge.term('mr')}: %s",
                issue_id,
                final_state.get("failure_reason") or final_state.get("error") or "unknown",
            )
            return False
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Graph execution failed for issue #%s: %s", issue_id, exc)
            telegram_notify(
                f"💥 Graph crashed on issue <b>#{issue_id}</b> – <i>{subject}</i>\n"
                f"<code>{type(exc).__name__}: {exc}</code>"
            )
            tool_issue_set_status(issue_id, "new", note=f"Nesti developer crashed: {exc}")
            tool_issue_release_claim(issue_id)  # node_cleanup never ran
            return False
        finally:
            run_claims.set_current("")
            stats.end()
