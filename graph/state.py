"""
graph/state.py – the state object that flows through every LangGraph node.

Design notes
────────────
• ``total=False`` makes every key optional, which is how a TypedDict expresses
  "every field has a default": nodes can be unit-tested with a partial state
  and must read optional fields via ``state.get(...)``.  TaskEngine always
  supplies the full initial state at runtime.

• ``messages`` deliberately does NOT use LangGraph's ``add_messages`` reducer.
  ConversationStore is the source of truth for the per-issue
  history: every node that touches the conversation calls the store and
  returns the *complete* updated list.  Plain last-write-wins replacement is
  therefore the correct merge semantic — an append-reducer would duplicate
  every turn on each node update.

• ``files_written`` records whether node_code accepted any FILE or DELETE
  operations. Without it an untouched clone could pass its baseline tests
  and produce an empty "successful" Merge Request. ``route_after_code``
  sends unapplied responses directly to generation feedback or exhaustion,
  before stack detection and without a fabricated test-layer verdict.

• ``run_phpunit`` is stored next to the descriptive ``stack`` label
  because the two answer different questions.  ``stack`` says what the
  repository *is*; ``run_phpunit`` says whether the backend layer runs for
  this change.  A frontend-only repository has no composer.json, so forcing
  the PHP layer on it would fail every attempt and end in permanent failure —
  keeping the flag explicit is what makes frontend-only issues reachable.
  ``run_frontend`` is its counterpart for Vitest → Playwright: it follows
  the files the change touched, not the mere presence of SPA component files,
  so a backend change in a repository with an SPA never pays for two Node containers.

• flags follow the same "descriptive label vs. routing gate"
  split.  ``is_laravel`` says what the repository *is*; ``run_openapi`` says
  whether the OpenAPI layer applies to *this attempt* — it needs a Laravel
  app, a routes/api.php, and a code change that actually touched the API
  surface.  ``written_files`` exists to answer that last question (and the
  two gates above): without the repo-relative paths from the previous
  node_code run, every attempt would re-export the document even for a pure
  CSS change.

• ``scope`` (backend | frontend | fullstack) shapes the PROMPTS only: which
  rules, standards, plan sections, reference docs and retrieved chunks the
  planner and coder receive.  It never gates a test layer — the files do —
  so a misjudged scope cannot skip a test.  node_plan sets it (issue text,
  then the planner's ``SCOPE:`` line); node_on_layer_failure widens it when
  a layer outside it fails.

• ``plugin_skills`` is node_plan's snapshot of the enabled plugin skill
  bindings, text included (graph.tools.tool_plugin_skills).  Every code
  attempt reuses it, so updating, disabling or removing a plugin mid-run never
  changes the standard an issue is being worked to; the next issue reads the
  runtime again.
"""

from typing import TypedDict


class IssueState(TypedDict, total=False):
    # ── Input ──────────────────────────────────────────────────────────────
    issue: dict                        # normalised GitLab issue (id/subject/description)
    issue_id: int
    subject: str

    # ── Derived in nodes ───────────────────────────────────────────────────
    skills: list                       # Skill objects from skill_loader
    plugin_skills: list[dict]          # enabled plugin skills at plan time: package/skill/revision/ref/arguments/phases/text
    plan: str                          # planner output
    scope: str                         # "backend" | "frontend" | "fullstack" — prompts only
    code_response: str                 # latest coder output
    repo_path: str                     # local clone path
    base_sha: str                      # target-branch commit the clone started from
    layout: dict                       # {"backend": str|None, "frontend": str|None}; "." = clone root
    domain: dict | None  # domain-split backend: issue_domain.selection(); "selected" [] = not chosen; None = no domain architecture
    app_facts: str                     # Laravel Boost app info + schema summary at HEAD; prompts only, never a gate
    auth_profile: dict                 # node_bootstrap: auth_profile.resolve() of the backend; starter kit + prompts only, never a gate
    branch_name: str                   # git branch
    open_mr_url: str                   # node_setup: the open MR/PR the branch is under (a revision run); "" otherwise
    followups: list[str]               # node_setup: trusted comments after Nesti's last MR/PR (else first failed-run) note
    workspace: str                     # tempdir path

    # ── Conversation ───────────────────────────────────────────────────────
    messages: list[dict]               # growing per-issue history (from ConversationStore)

    # ── Stack detection ──────────────────────────────────────────
    has_vue_files: bool                # True if the workspace contains the preset's component files
    stack: str                         # the backend's ("php" | "rust") | the preset's stack ("vue" | "react") | "fullstack" | "unknown"
    run_phpunit: bool                  # PHPUnit / cargo test applies to this change (never for a frontend-only stack)
    run_frontend: bool                 # Vitest + Playwright apply to this change

    # ── Laravel detection / bootstrap ────────────────────────────
    is_laravel: bool                   # the backend folder holds an app of the NESTI_BACKEND kind
    scaffold: str                      # greenfield API skeleton answered on the issue: "default" | "domain"
    bootstrapped: bool                 # True when this run scaffolded the skeleton
    bootstrap_files: list[str]         # committed paths of a scaffold/starter-kit bootstrap (gate the layers); [] for a top-up
    frontend_note: str                 # node_bootstrap: "only the backend part" sentence for the MR body + closing note; "" otherwise
    has_api_routes: bool               # routes/api.php (Rust: src/routes/api.rs) exists
    run_openapi: bool                  # OpenAPI layer applies to this attempt

    # ── Test / retry state ─────────────────────────────────────────────────
    attempt: int                       # current attempt index (incremented by node_code)
    max_attempts: int                  # from MAX_CODE_RETRIES + 1
    files_written: bool                # True if the last code response yielded FILE blocks
    written_files: list[str]           # repo-relative paths written by the last node_code
    test_output: str                   # last PHPUnit output
    test_passed: bool

    # ── Provider attribution ─────────────────────────────────────
    # Who produced the code that is being tested / merged. Recorded by
    # node_code from the coder that actually answered, because the chain head
    # moves during a run (escalation, API cascade) and would misattribute the
    # work if it were read again at commit time.
    coder_provider: str                # e.g. "Claude Pro/Max (consumer)"
    coder_model: str                   # e.g. "claude-sonnet-4-6"
    coder_billing: str                 # "consumer subscription" | "platform API" | "local model"

    # ── OpenAPI layer results ────────────────────────────────────
    openapi_passed: bool
    openapi_output: str
    openapi_paths: list[str]           # paths present in the exported document
    openapi_baseline_routes: list[str] | None  # HEAD "METHOD uri" list, exported at most once per run

    # ── Frontend test results ────────────────────────────────────
    vitest_passed: bool
    vitest_output: str
    playwright_passed: bool
    playwright_output: str

    # ── Hierarchical vector memory ───────────────────────────────
    # How much memory reached the prompts — reported in the MR body so a
    # reviewer sees it without reading logs.  All zero when memory is off.
    retrieved_chunks: int              # doc chunks injected into the last prompt
    past_solutions: int                # similar merged issues injected at plan time
    recalled_failures: int             # older failed attempts injected at code time
    run_id: str                        # random per graph run; scopes episodic memory to this run
    instance: str                      # TaskEngine instance id, recorded with the run claim (run_claims)

    # ── Terminal flags ─────────────────────────────────────────────────────
    mr_url: str                        # set when MR is opened
    failure_reason: str                # set when all attempts exhausted
    error: str                         # set on unexpected exception
