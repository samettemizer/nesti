# Nesti – Claude Project Rules

Nesti is an autonomous orchestrator: a developer opens an English GitLab issue
with the opt-in label (`NESTI_ISSUE_LABEL`, default `nesti`) and the LangGraph
pipeline drives it to a **Laravel 13 or Laravel for Rust + PrimeVue 5 or React + Mantine 9** Merge Request — planning and
coding through an operator-ordered LLM cascade, then gating on PHPUnit (`cargo test` for Rust) → OpenAPI →
Vitest → Playwright in ephemeral Docker sandboxes. `nesti-mcp` exposes the same
tool layer to MCP clients alongside the orchestrator and makes no LLM calls. An
issue may be backend, frontend or both; Nesti is not a PHP-only orchestrator.

Area references live in `.omp/rules/` (kept out of the repository) and are
listed in the rulebook: read `rule://<name>` before changing files its globs
name. User-facing overview: `README.md`; plugin authoring guide:
`docs/PLUGIN_GUIDELINE.md`. `docs/ISSUE_GUIDELINE.md` is the human
guide (natural-language examples); the agent-facing issue-writing contract
lives in the `issue_create` MCP tool description.

---

## Module Map

```
main.py, task_engine.py      entry point (--loop / single run) → graph.invoke(); main validates NESTI_APP_MODE, NESTI_FRONTEND + NESTI_BACKEND;
                             the engine holds the project's orchestrator lease before every poll (else standby / single run
                             exits 1), main closes it on exit (SIGTERM → SystemExit(143))
graph/state.py               IssueState, the data contract between nodes
graph/tools.py               tool_* functions returning {"success": bool, ...}
graph/nodes.py               nodes; each returns a partial IssueState; the repository inventory quotes the files an
                             issue names plus an offline code search for its inline code spans (prompts only)
graph/edges.py, builder.py   one router per test layer; compiled `graph`
mcp_server/                  FastMCP stdio server; tools/{issues,gitlab,docker,skills,memory,oauth,project,stats}.py
llm_client.py                provider cascade — the only module that calls LLMs
prompt_builder.py            plan + code prompts composed per task scope, FILE-block output format; enabled
                             plugin skills (node_plan's snapshot) verbatim per phase before TASK SCOPE
issue_scope.py               backend/frontend/fullstack task scope + documentation-request check
issue_domain.py              domain-split backend: owning domains from stated names/routes, LLM classify via the
                             passed client; the issue question protocol (domain + greenfield scaffold
                             questions, one `Question` spec per marker): ask/answer + reconcile; never imports graph.*
auth_profile.py              backend authentication profile: deterministic scan (auth model + schema, token driver,
                             apiPrefix, sign-in/current-user/logout/refresh routes, login FormRequest fields), ≤2
                             planner calls via the passed client for the SPA sign-in contract; non-standard profiles
                             → state/auth_profile.json; spa_config / prompt_block / summary
conversation_store.py        Redis per-issue history (ai-dev:issue:{id}:messages)
run_claims.py                the orchestrator's own issue locks (nesti:claim:{host/project}:{id}) + the per-project
                             orchestrator lease (nesti:lease:{host/project}, PX LEASE_TTL_SECONDS, compare-and-renew);
                             no in-memory fallback
docker_runner.py             PHP sandbox (+ postgres:15 sidecar when phpunit.xml declares pgsql),
                             OpenAPI export, bootstrap, Boost application facts, FILE-block writer
rust_runner.py               RustRunner(DockerRunner): cargo fmt + clippy + test (+ postgres:18-alpine sidecar), scaffold copy
frontend_runner.py           Vitest + Playwright sandboxes
gitlab_issues_client.py      issue intake + label lock; gitlab_client.py: repo + MR
github_issues_client.py      GitHub counterpart (NESTI_FORGE=github): labels only via POST/DELETE …/labels,
                             trusted = OWNER/MEMBER/COLLABORATOR authors, 65,536-char note fit keeping the marker;
                             github_client.py: repo + PR (422 "already exists" → the open PR gets the new body, fitted),
                             pull_request_event + deliver_event: signed GitHub pull_request webhook for plugins
forge.py                     forge client Protocols + factory (NESTI_FORGE, default gitlab), display words
                             (term), failed_run_marker, acted-on project: .env (orchestrator) or the MCP
                             client's git remote, whose host picks GitHub or GitLab; identity() scopes
                             every per-issue Redis key; pr_ready_event(): the forge's plugin PR event ("" on GitLab)
git_auth.py                  forge-neutral git auth: per-call http.extraHeader env (never in the remote
                             URL / .git/config) + credential redaction of git error text; GitRepoClient:
                             the clone/branch/verified-push flow both repo clients share, incl. the checkout
                             and leased fast-forward of an issue branch under an open MR/PR (revision run)
skill_catalog.py             offline corpus selection; skill_loader.py: issue URLs
skill_concepts.py            neutral UI concept map: PrimeVue/Mantine slugs, Mantine aliases + planner vocabulary
embedding.py, vector_store.py, semantic_cache.py   vector memory
reranker.py                  opt-in CPU rerank of retrieved docs (NESTI_RERANKER_ENABLED);
                             deps in requirements-reranker.txt (orchestrator image only)
layer_output.py              condenses sandbox output to its meaningful tail
code_skeleton.py             tree-sitter PHP skeleton of the unnamed example Feature test for the coding prompt (NESTI_TREE_SITTER_ENABLED)
telegram_notifier.py         fire-and-forget alerts
frontend_preset.py           NESTI_FRONTEND preset (primevue | react-mantine; empty = primevue): frontend literals
                             + template dirs, current() per call; an unknown value raises ValueError
backend_preset.py            NESTI_BACKEND preset (php | rust; empty = php): backend literals, current() per call; detect(folder)
                             names an app's kind; RUST_RELEASE
project_layout.py            NESTI_PROJECT_PATH backend/SPA layout → state/layout.json; clone_layout for the pipeline;
                             website refusal (Vite framework plugin, Inertia/Livewire, Blade or Rust pages) → UnsupportedProjectError;
                             a backend of the other NESTI_BACKEND kind → LayoutError naming the `nesti /project set` command;
                             app_mode(): NESTI_APP_MODE api|spa
project_boost.py             `nesti /boost`: Laravel Boost infer-conventions → <project>/.omp rules + skills
architecture_view.py         `nesti /arch`: offline Plotly page state/architecture.html
stats/                       usage events (LLM attempts + tool runs) → Redis nesti:stats:events; view.py: page render + `nesti /stats` (prints the URL);
                             server.py: `nesti-stats` live page on 127.0.0.1:8790; report.py: JSON summary behind the `stats_summary` MCP tool
scripts/                     oauth.py (`nesti` CLI), nesti (host launcher), fetch_skills.py, index_skills.py,
                             preflight.py, seed_live_issues.py,
                             prepare_reranker.py (build-time model artifact),
                             evaluate_reranker.py + reranker_evaluation.py (offline quality gate)
                             nesti_plugins.py: host-only `nesti /plugin` (Python 3.6+ stdlib, no Nesti imports) →
                             state/plugins/registry.json + runtime/active.json; sources in .private/plugins/
                             (mounted read-only into the orchestrator); graph/tools.py reuses its constants;
                             a service's optional `configure` step runs at enable with its .env, NESTI_PROJECT_PATH,
                             NESTI_FORGE, NESTI_REPOSITORY, NESTI_FORGE_LOGIN (Nesti's token owner, resolved on the host;
                             the token never reaches the plugin) and NESTI_PLUGIN_CONTEXT (other packages' skills);
                             Compose gets the same NESTI_* values; enable generates an empty event secret_key into the
                             plugin .env; enable recreates, list flags stale;
                             `nesti /<name> settings|<value>|<KEY> <value>` shows/switches a native plugin's settings
                             (declared, config.required, .env.example and .env keys, NESTI_* aside; one `args` for a
                             plain skill package); secret values never shown, set only via `-`; install on a TTY
                             opens `nesti_menu.py --plugin <name>` when .venv has Textual; a `model`
                             setting takes an ID from Nesti's OpenRouter catalog (checked through nesti-orchestrator);
                             records the installed version (manifest `version` X.Y.Z, else nearest ancestor vX.Y.Z
                             tag, else unknown); `outdated` (git ls-remote, non-interactive, timed): latest vX.Y.Z
                             tag, else default-branch HEAD → upgrade command, exit 3; never upgrades itself
                             nesti_menu.py: argument-less host `nesti` on a TTY → Textual menu
                             (./.venv only, Python 3.9+, requirements-host.txt); every action re-runs scripts/nesti;
                             a background update check flags outdated plugins, "Update to …" runs after confirmation;
                             a Projects section lists state/projects.json (CURRENT / NotFound badges)
                             nesti_projects.py: host `nesti /project [list|show|set|switch] [--json]` (Python 3.6+ stdlib,
                             nesti_plugins helpers) → state/projects.json keyed by forge identity, never a secret; the
                             orchestrator records each claim (node_setup); switch, or an edit of the current project,
                             rewrites .env keys in place and recreates orchestrator/mcp/stats, refused while a run
                             claim of the current project exists or the target's folder is missing
                             nesti_update.py: host `nesti update [--check]` (Python 3.6+ stdlib) → ff-only to the latest
                             GitHub Release tag, then rebuild/restart/.venv; launcher notice cached in state/update-check.json
skills/, templates/          vendored doc corpus (primevue/mantine/laravel/laravel-rust/practices),
                             bootstrap templates (laravel/, laravel-rust/{scaffold,starter}/,
                             frontend/<preset>/{starter,topup,auth-profile}/),
                             frontend/<preset>/boost/ SPA discovery skill
tests/test_graph_smoke.py    offline regression net (.venv/bin/python tests/test_graph_smoke.py)
promptfooconfig.yaml         manual prompt-injection suite (promptfoo, 10 real coder calls per run, never automatic);
                             tests/prompt_injection/: provider.py (build_code_prompt + LLMClient on
                             tests/fixtures/prompt_injection/, prompt env pinned), checks.py (deterministic assertion);
                             tests/test_prompt_injection.py is its offline test
test_live_laravel.py         opt-in real-container proof (Docker + network)
test_live_rust.py            the same for a Laravel for Rust backend
```

---

## Absolute Rules — Never Violate

1. **Schema changes go into NEW migrations** under `database/migrations`. Never
   edit, rename, or delete a migration that already exists in the repository.
2. **Every PHP migration implements both `up()` and `down()`**; `down()` reverses
   `up()` exactly. Rust migrations are forward-only (`migrate` only).
3. **Use the Schema builder / Blueprint API only.** No raw DDL (`DB::statement`
   with `CREATE`, `ALTER`, `DROP`): the test suite runs on SQLite and
   vendor-specific SQL breaks it.
4. **Never call `migrate:fresh`, `migrate:reset`, `db:wipe`, or truncate
   tables** from application code, seeders, or tests. Test and demo data comes
   from model factories (`database/factories`) and seeders
   (`database/seeders`) with Faker — never from hand-written `INSERT`
   statements. Keep models in sync with the schema: `$fillable`, `$casts`,
   relationships, `HasFactory`.
5. **Every code change must be accompanied by a test in its own layer** —
   PHPUnit for PHP, the OpenAPI gate for `/api` routes, Vitest + Playwright for
   the SPA. A frontend-only change needs no PHPUnit test; a backend-only change
   needs no Vitest or Playwright test; a change that touches none of
   `routes/api.php`, a route file under `routes/<dir>/`, or an
   `Http/Controllers`, `Http/Resources` or `Http/Requests` folder anywhere
   under `app/` (domains included) does not run the OpenAPI layer. No code
   change reaches `commit` without at least one layer having run green; a
   non-empty change of documentation files only (`.md`, `.markdown`, `.rst`,
   `.adoc` anywhere; a `.txt` at the repository, backend or SPA root or under a
   `docs` folder, never `requirements*.txt`) runs no layer and goes straight
   to `commit`. A Rust backend's layer is `cargo test` (after `cargo fmt` and
   a blocking clippy) in PHPUnit's place; OpenAPI never runs for it.
6. **Never add direct LLM API calls outside `llm_client.py`.**
7. **Never make `telegram_notifier.py` raise exceptions** — always fire-and-forget.
8. **Sandbox containers must never survive their run.** `docker_runner.py` and
   `frontend_runner.py` both detach, `wait(timeout=…)`, read logs, and remove
   the container in a `finally` block. Keep the `finally` removal and keep the
   timeout enforceable — do not "simplify" either runner to a blocking
   `containers.run(remove=True)`, which cannot take a run-duration timeout.
   A pgsql PHPUnit run's `nesti-pg-*` sidecar (with its volume) and
   `nesti-run-*` network are removed in the same way, on every path. Both
   frontend sandboxes install npm dependencies into an anonymous volume at
   `/app/node_modules` (never the host workspace — a `noexec` host mount
   breaks esbuild); `remove(force=True, v=True)` deletes it with the container.
   During an orchestrator run every sandbox container and the `nesti-run-*`
   network carry the Docker label `nesti.run=<run_id>`; stale-lock recovery
   removes a killed run's leftovers by that exact label only, never by name.
9. **Every function in `graph/tools.py` must return `{"success": bool, ...}`.**
10. **Never store secrets in code** — all credentials come from `.env`.
11. **`node_cleanup` must always run** — it is the final node in every path.
12. **Nodes return partial state dicts only** — never mutate state directly.
13. **MCP tool wrappers in `mcp_server/tools/` must remain thin** — delegation
    and JSON serialisation only; no business logic.
14. **Never move the tools import above `app = FastMCP("nesti")`** in
    `mcp_server/server.py`, and never remove the `__main__`
    canonical-delegation guard.
15. **MCP tools must return JSON-serialisable dicts only** — never dataclass
    instances or other rich objects across the transport boundary.
16. **Container and image names use the `nesti-` prefix** — `ai-developer`,
    `ai-dev-redis`, and `hello-world-sandbox` must never be reintroduced (the
    `ai-dev:issue:` Redis key prefix is the one deliberate exception).
17. **Never force PHPUnit on a stack that cannot run it.** `run_phpunit` is the
    single gate and is change-aware: `run_phpunit` is False for a change that
    touched only the SPA folder while the frontend layers run, and True
    whenever the frontend layers do not run, unless every written file is
    documentation (rule 5; an empty written list still runs PHPUnit).
    Hard-wiring `detect_stack → phpunit_test`
    sends every frontend-only issue to permanent failure. For a Rust backend
    the same `run_phpunit` gates `cargo test`.
18. **Never scan the workspace without pruning** `node_modules` and `vendor`
    (see `rule://frontend-testing`) — a bare `rglob("*.vue")` (or `*.tsx`) misdetects installed
    dependencies as project source from the second attempt onward.
19. **Sandbox installs must tolerate both a missing and a stale lockfile** —
    keep `npm ci || npm install` (and the no-lockfile branch) in both frontend
    Dockerfiles. The workspace is mounted read-write, so retries inherit the
    previous attempt's lockfile.
20. **Never let Vitest see `e2e/`** — keep the `--exclude 'e2e/**'` flag in the
    Node sandbox CMD *and* the `exclude` entry in the generated
    `vitest.config.js` of every preset. Vitest's default glob matches Playwright specs.
21. **`@playwright/test` is pinned exactly, never with a caret**, and its
    version and the E2E image's base tag change together.
22. **Sandbox base images are pinned and coupled.** `Dockerfile.sandbox` is
    `php:8.4-cli` with `pdo_pgsql bcmath gd intl pcntl` (managed projects may
    require `^8.4`; composer's platform check fails on 8.3), and its CMD
    stays byte-identical to `docker_runner._TEST_COMMAND`. The PHPUnit
    PostgreSQL sidecar is pinned to `postgres:15` (`docker_runner._POSTGRES_IMAGE`). `Dockerfile.sandbox.node` is
    `node:22-alpine` (`vitest@5` requires Node `^22.12`; `node:20-alpine` is
    too old), and `Dockerfile.sandbox.e2e` is
    `mcr.microsoft.com/playwright:v1.50.0-noble` **plus** an explicit Node 22
    install — the image itself ships Node 20, which `vite`/`vitest` refuse.
    Noble is the Playwright 1.50 base tag; the E2E image runs no PHP.
    `Dockerfile.sandbox.rust` is `rust:1.100.1-trixie`, its CMD stays
    byte-identical to `rust_runner._TEST_COMMAND`, and its sidecar is
    `postgres:18-alpine` (`RustRunner._postgres_image`). The image keeps only
    prebuilt dependencies: without its final `cargo clean -p webservice`, a
    project older than the image would pass on the skeleton's own binaries.
23. **The API surface must stay fully documented.** `tool_openapi_export`
    compares `php artisan scramble:export` output against
    `php artisan route:list --json`. A project with routes under `/api` fails
    the attempt when any `/api` route is missing. A project whose `apiPrefix`
    is not `api` fails when an `api`-group route the change *added* is missing:
    the clone's HEAD route list (a detached worktree, `run_route_list`) is the
    baseline, exported at most once per run and cached in
    `openapi_baseline_routes`; routes already registered at HEAD are not
    re-checked, and a failed HEAD export fails the attempt (never a silent
    pass). `scramble:analyze` is advisory only (`|| echo`) — it exits
    non-zero on any unresolved type anywhere in the application, so gating on
    it would strand every issue. Never loosen the comparison to make a run
    pass; tighten the coding prompt instead.
24. **`templates/laravel/**` is only applied wholesale to a repository Nesti
    scaffolded itself:** scaffold mode (no `artisan`, no `composer.json`) strips
    every frontend asset (`.blade.php`, CSS, JS, …) under `resources/` (keeping
    `resources/views/.gitkeep`; `package.json` and `vite.config.js` stay),
    writes `_SCAFFOLD_TEMPLATES` (a JSON `GET /` in `routes/web.php`, no welcome
    view), the spatie seed data and an absent README.md; the domain-focused
    variant adds `_DOMAIN_SCAFFOLD_TEMPLATES` and moves User to
    `app/Domains/User/Models` with every `App\Models\User` reference rewritten.
    Top-up writes only an absent `tests/Feature/OpenApiDocumentationTest.php` into the
    backend and the active preset's absent top-up files (`vitest.config.js`,
    its Vitest setup, `playwright.config.js`, …) into the SPA (an unmodified earlier Nesti
    PrimeVue `vitest.config.js` is upgraded in place), never `routes/**`. A
    `composer.json` without `artisan` is refused outright.
25. **`skills/primevue/`, `skills/mantine/`, `skills/laravel/`, `skills/laravel-rust/` and `skills/registry.json` are
    generated only by `scripts/fetch_skills.py`** and are committed. Never
    hand-edit a vendored document and never fetch documentation at run time:
    `skill_catalog.select_skills` is deterministic and offline.
    `skills/practices/` is the one hand-maintained tier: Nesti adaptations of
    upstream engineering skills (provenance and licence in each front matter,
    licence texts in `skills/practices/licenses/`) that shape the code Nesti
    writes — PHP/Laravel, Vue/PrimeVue, React/Mantine (`skills/practices/react-mantine/`)
    or the four test layers; nothing else
    earns a place there. After editing one, re-index it with
    `scripts/fetch_skills.py --only practices`. The only run-time fetch left
    is the issue's own URL skills via `skill_loader`.
26. **Never report a guessed `remaining`/`limit` from
    `ConsumerProvider.get_usage()`** — `None` is the correct answer when a
    provider has no quota API, and `node_on_layer_failure`'s quota check
    depends on that honesty to avoid firing (or missing) alerts off
    fabricated numbers.
27. **The provider order is the operator's, never Nesti's.** Both chains
    follow one provider priority: the order saved by `nesti /provider
    priority` (Redis `nesti:provider:priority`), else
    `NESTI_PROVIDER_PRIORITY`, with unlisted providers appended in
    `scripts/oauth.PRIORITY_PROVIDERS` order; enabled local Ollama tiers
    follow the list. Consumer subscriptions and Platform APIs are peers —
    never hard-code a subscriptions-first or API-first order. A provider switched
    off with `nesti /provider deactivate` (`nesti:provider:inactive`) is
    skipped without a logout or an `*_API_ENABLED` change. Never put
    OAuth-token handling back into `AnthropicLLMClient` — that made the
    API-key tier unreachable whenever a `claude` session existed.
28. **Provider availability is re-checked before every attempt.** Build the
    consumer clients unconditionally and let `available` decide; snapshotting
    login state at construction strands `nesti /provider login|logout` behind
    a container restart, because `graph/nodes.py` holds one module-level
    `LLMClient`. The priority is re-read at the start of every issue
    (`LLMClient.apply_provider_priority()` in `node_setup`); activation is
    re-checked before every attempt.
29. **The task scope shapes prompts only — never a test gate.** Layers follow
    the files the change touched (`run_phpunit` / `run_openapi` /
    `run_frontend`), not the repository and not the scope. An uncertain scope
    is `fullstack`; a narrow scope is widened to `fullstack` when a layer
    outside it fails. `node_plan` emits exactly one `SCOPE:` log line per run.
30. **README.md, CHANGELOG.md and `docs/` stay out of a change** unless
    `issue_scope.documentation_request` finds the issue asking for them.
    `_prune_stale_files` restores committed files (`git checkout HEAD --`),
    never deletes them, and the scaffold never copies the skeleton README.
31. **Nesti works only on a separated SPA and an API-only Laravel backend.** A
    Laravel app that serves its own frontend — a backend `vite.config.*` using
    `@vitejs/plugin-vue`, `@vitejs/plugin-react` or `@sveltejs/vite-plugin-svelte`,
    a backend `composer.json` requiring `inertiajs/inertia-laravel` or
    `livewire/livewire`, or Blade pages rendered by its routes (`Route::view(`,
    or a returned `view(` / `View::make(` / `response()->view(` in a non-API
    route file or under `app/**/Http/Controllers/`; the skeleton's own `welcome`
    view and views used elsewhere — mail, notifications, PDFs — do not count),
    or a Rust `src/app.rs`, `src/http/**` or `src/routes/**` that renders an
    Inertia page or a view (`src/mail` does not count) —
    is refused by `project_layout` (`UnsupportedProjectError`, a `LayoutError`),
    and the greenfield scaffold never produces one. Polling stays on: each
    claimed issue gets one note (`project_layout.UNSUPPORTED_NOTE`, read back)
    and `nesti::pause` (verified) in `node_setup`, which logs one `UNSUPPORTED:`
    line and goes to cleanup before the branch, bootstrap and any LLM call;
    reconcile never lifts that pause. An LLM-resolved refused layout is still
    saved so every clone is refused the same way.
    Never reintroduce integrated-layout paths: Blade/in-DOM prompt rules, SPA
    test wiring in the Laravel root, PHP in the E2E image.
32. **Application facts shape prompts only.** Before planning a
    backend/fullstack issue, `tool_app_facts` runs Laravel Boost's
    `DatabaseSchema` (summary) through `boost:execute-tool` in the PHP sandbox
    against a throwaway migrated database, only when the backend already
    requires `laravel/boost`; versions come from Boost 1.x's `ApplicationInfo`
    when it answers, else from Composer's installed versions in the same run
    (Boost 2.x registers no such tool). Never
    composer-require Boost into the clone, never spend an LLM call on it, never
    gate on it; a failed export leaves the section out. A frontend issue text
    scope defers the export until the planner's scope is known: it runs after
    planning, for the code prompts only, when the planner widens the scope to
    backend/fullstack, and never when it stays frontend. A documentation-only
    issue (`issue_scope.documentation_only`: a documentation request with no
    scope signal, follow-up comments included) never exports. `node_plan` logs
    exactly one `APP FACTS:` line per run.
33. **Wire a feature into the existing SPA.** Register a new page in the SPA's
    existing router (and its layout menu when it has one), call the API through
    its existing HTTP client, and keep every plugin, theme and component
    registration in its entry file (`src/main.*`).
34. **A rejected claim stops before clone/bootstrap/LLM.** Cleanup is the
    terminal path; never log an unapplied lock and continue.
35. **Usage recording never changes behaviour.** The `stats` hooks never
    raise into callers and never alter a tool's return value or an attempt's
    exception. They record only counters, model/provider names, durations and
    error text, never prompts or responses. New code for statistics goes into
    `stats/`; existing modules keep one-line hooks only.
36. **A domain-split backend gets its owning domains before planning.** When
    `project_layout._scan_backend` sets `domain_root`, `node_detect_domain`
    (setup → bootstrap) decides: earlier GitLab answer → every stated domain
    plus every domain owning a named route (a route path owned by no domain or
    by several domains asks, even when domains are stated) → planner
    classification, accepted only when exactly one domain is plausible.
    Otherwise it posts one `Which domain is this request for?`
    note (`NESTI_DOMAIN_QUESTION_V1` marker), adds `nesti::pause`, and the run
    goes to cleanup before bootstrap and coding. Reconcile lifts a pause only
    when Nesti's latest note is that question and a `trusted` human reply names one or
    more options (by name, or a bare list of numbers); each unmatched trusted reply gets
    the question again (one re-ask per reply; untrusted replies are ignored); manual pauses are never lifted.
    Greenfield backends, backends without a domain root (`domain_catalog()` is
    `None`), documentation-only issues (`DOMAIN: skipped`, no classification),
    frontend-scope issues, issues whose only targets are explicit
    file paths outside every domain (`file_targets()`: no stated domain, no
    route) and codebase-wide requests (`codebase_wide()`: a clause with a
    uniform-edit verb — rename, replace, … — and "across the entire codebase",
    "project-wide", "everywhere", …, no new-work verb — add, create, … —
    anywhere in the issue (quoted terms aside), no stated domain or route,
    no answer lookup or classification; or a planner classification marked
    `codebase_wide`) are never asked and get no domain filter. When the
    planner widens a frontend issue text scope to backend/fullstack,
    `node_plan` picks the domains for the code prompts without an answer
    lookup, question or pause: the stated/route-owned domains, else (no
    conflicting route, no file targets, not codebase-wide) one planner
    classification accepted only for exactly one plausible domain and not
    marked codebase-wide; it logs one `Widened domain:` line, never a second
    `DOMAIN:` line.
    The domains shape prompts only, never a gate: the architecture block names
    only the chosen domains, their files are quoted, and unchosen domains' files
    stay out of the inventory listings, API contracts and `routes/<dir>/` quotes
    (shared files outside every domain stay). `node_detect_domain` logs exactly
    one `DOMAIN:` line per run, domains comma-joined.
37. **Forge-specific code lives only in `*_client.py` and `forge.py`** (and the
    per-forge checks in `scripts/preflight.py`). Every
    other module builds its clients through `forge.issue_client()` /
    `forge.repo_client()` and names the forge in log lines, notes and prompts
    through `forge.term()` ("GitLab", "MR", "Merge Request").
38. **An empty target repository is asked before it is scaffolded.** A clone
    whose layout has neither backend nor frontend never gets a silent scaffold:
    a frontend-only issue under `NESTI_APP_MODE=api` gets rule 39's frontend-only
    note + pause instead and is never asked; otherwise,
    without an earlier answer, `node_detect_domain` posts one note through the
    forge client (`NESTI_SCAFFOLD_QUESTION_V1` marker, options
    `Laravel - default blank project` / `Laravel - domain focused blank project`),
    adds `nesti::pause` (verified) and the run goes to cleanup before bootstrap,
    any composer/Docker work and any LLM call. Reconcile lifts the pause only when
    Nesti's latest note is that question and a `trusted` reply names exactly one
    option (name or number); a reply naming none or both is asked again once.
    The answer reaches `tool_laravel_bootstrap` / `DockerRunner.run_bootstrap` as
    the boolean `domain_focused` only — never as text. `node_detect_domain` logs
    exactly one `SCAFFOLD:` line per greenfield run. A backend requiring
    `stemizer/laravel-domain-repositories` gets its convention in the plan and
    code prompts — prompts only, never a gate. A Rust backend has one skeleton:
    it is scaffolded without the question.
39. **The SPA follows the install-time `NESTI_APP_MODE`, never the issue
    text.** `install.sh` asks it (`api` | `spa`; empty = `spa`; any other value
    stops `main.py` at startup with a configuration error) and, in `spa` mode,
    `NESTI_FRONTEND` (same startup check). `node_bootstrap`
    decides with exactly one `STARTER:` line whose basis names the mode: `spa`
    keeps an existing SPA of the active preset, adds that preset's starter kit to an absent
    `spa_dir_for` folder (greenfield and backend-only issues included) and never
    touches a conventional folder that is not such an SPA (the run is
    backend-only); `api` adds no starter kit and drops an existing SPA from the
    run's layout (no SPA prompts, top-up, Vitest or Playwright). Without a
    usable frontend, an issue asking for a user interface gets
    `frontend_note` in the MR/PR body and the closing note, and a frontend-only
    issue (`classify_issue` scope `frontend`) gets one note + `nesti::pause`
    (one `FRONTEND:` line) and goes to cleanup before bootstrap and any LLM
    call — on an empty repository already in `node_detect_domain`, before the
    scaffold question (`_frontend_plan` + `_pause_frontend_only`, shared with
    `node_bootstrap`). A planner's `SCOPE: frontend` without an SPA becomes `backend`.
40. **`@mantine/*` is pinned exactly, never with a caret**, and its version
    changes together in the React starter `package.json`, the
    `frontend_preset.py` defaults and `skills/registry.json` `mantine.version`.
41. **A backend's own authentication is recorded and followed, never overwritten.**
    `node_bootstrap` resolves `auth_profile` once per run after the Laravel
    bootstrap and logs exactly one `AUTH: <deterministic|llm|cached|unresolved>`
    line. Only a *standard* backend (User at `app/Models/User.php` or
    `app/Domains/User/Models/User.php` with Laravel's default schema, Sanctum or
    session tokens, no sign-in route other than the starter's own) gets the
    starter kit's backend overlay; any other backend gets no backend file, only
    the preset's SPA without the user administration page, wired through
    `auth-profile/` to the resolved sign-in contract (Nesti's defaults plus
    `frontend_note` when unresolved; STARTER verdict `added <dir>/ (SPA only)`).
    The sign-in contract costs at most two planner calls, only when the starter
    SPA is added, and a resolved record is reused while its fingerprint matches.
    The profile shapes the starter kit and the prompts only (a "Backend
    Authentication" section for a non-standard backend), never a gate. A failed
    bootstrap or starter kit pauses the issue with one note (one `BOOTSTRAP:`
    line) and goes to cleanup; it never returns to the pending pool. A Rust
    backend is standard only while every file the starter kit replaces is
    byte-equal to `templates/laravel-rust/scaffold/`; with the installed starter's
    sign-in provably unchanged (`_rust_starter_routes`) it is resolved but not
    standard (the kit would overwrite merged routes). No Rust source is ever text-edited, no LLM
    is asked, and its prompt section stays empty.
42. **A reopened issue under an open MR/PR revises that MR/PR, never opens a
    second one.** `node_setup` checks out the issue's `feature/issue-<id>-*`
    branch that has an open MR/PR before reading the layout (one `REVISION:`
    line); the trusted comments after Nesti's latest "opened/updated MR|PR" note
    (else after its first failed-run note) reach the plan and code prompts as
    follow-up comments, never the failed-run marker. `node_commit` pushes a
    fast-forward leased to the observed head (a head the run did not start from
    raises `OpenMergeRequestError`; never a force push over an open MR/PR),
    gives the MR/PR the new description through the forge API (no LLM call),
    re-sends the plugin event and closes the issue with an "updated" note. A
    reopen with no such follow-up comment does no work: `node_setup` closes the
    issue again with a note pointing at the open MR/PR (one `REVISION: skipped`
    line) and goes to cleanup before any branch, bootstrap or LLM call. A
    trusted comment newer than the latest failed-run marker makes the issue
    pending again.
43. **Every issue is written in English** — title, body and comments, on
    `samettemizer/nesti` and through Nesti's tools (`issue_create`,
    `scripts/seed_live_issues.py`), whatever language the conversation is in.
44. **No target-project vocabulary in Nesti's codebase.** Words and phrases
    that belong only to the repository Nesti works on (`NESTI_PROJECT_PATH`)
    and mean nothing to Nesti itself — its specific module or domain names,
    specialised variable, method or class names, brand, person or sample-data
    names — never enter Nesti's code, tests, fixtures, prompts, docs or commit
    messages. Tests and examples use neutral placeholders (`Foo`/`Bar`,
    `OldBrand`/`NewBrand`). Generic words almost every project has — Auth,
    Authentication, Authorization, User(s), Member(s), Role(s), Permission(s),
    Domain, Session and the like — are not covered.
45. **`NESTI_BACKEND` (`php` | `rust`; empty = `php`) selects the backend at
    install time**, never the issue text; any other value stops `main.py` at
    startup. `backend_preset.RUST_RELEASE`, the `LARAVEL_RUST` ARG of
    `Dockerfile.sandbox.rust` and the `laravel-rust` branch in
    `skills/registry.json` change together. PHP behaviour and PHP prompt text
    stay byte-identical (`tests/test_primevue_golden.py`).

---

## Key Module Contracts

| Caller | Callee | Contract |
|--------|--------|----------|
| `task_engine.py` | `graph.builder.graph` | `graph.invoke(initial_state)` → final `IssueState` dict |
| `graph/nodes.py` | `graph/tools.py` | Returns `{"success": bool, ...}` — always |
| `graph/nodes.py` | `llm_client.py` | `generate_plan/code(system, user, messages=None)` → `str` |
| `graph/nodes.py` | `issue_scope.py` | `classify_issue()` / `declared_scope()` never raise; scope ∈ `backend`\|`frontend`\|`fullstack` |
| `graph/nodes.py` | `issue_domain.py` | `domain_catalog()` → `dict`, `None` without a domain architecture; `detect()` → `DomainDecision(domains: tuple, ask, basis)`; `file_targets()` → `list[str]` of explicit file targets outside every domain, `[]` when a domain, route or domain-owned/ambiguous PHP path is named; `codebase_wide()` → `bool`, False when a domain or route is named; `classify(..., llm)` → `(list[str], str, bool)` (domains, reason, planner-marked codebase-wide), never raises; `selection(catalog, names)` → `{root, layers, names, selected, route_files, foreign_route_files}` |
| `graph/nodes.py` | `prompt_builder.py` | `build_plan_prompt(..., scope, scope_evidence, auth_profile, plugin_skills, followups, open_mr_url)` / `build_code_prompt(..., scope, auth_profile, plugin_skills, followups, open_mr_url)` → `(system, user)`; `auth_profile` is `auth_profile.prompt_block()` text, `""` for a standard backend |
| `graph/nodes.py` | `graph/tools.py` | `tool_gitlab_open_branch(repo_path, issue_id)` → `{"success", "result": {branch_name, mr_url}}`, both `""` when no issue branch has an open MR/PR; `tool_issue_followups(issue_id)` → `{"success", "result": list[str]}` (rule 42); `tool_gitlab_open_mr(...)` gives an MR/PR already open for the branch the new description and returns it |
| `graph/nodes.py` | `auth_profile.py` | `resolve(backend, backend_dir, llm=None)` → profile dict `{standard, status: deterministic\|llm\|cached\|unresolved, reason, model, driver, api_prefix, routes, login_fields, spa, sources, fingerprint}`, never raises, ≤2 `llm.generate_plan` calls (only with `llm`, non-standard, a sign-in route and no matching resolved record); every non-standard profile written to `state/auth_profile.json`; `prompt_block(profile)` / `summary(profile)` → `str` |
| `graph/nodes.py` | `graph/tools.py` | `tool_starter_kit(repo_path, backend_dir, spa_dir, auth_profile=None)` → `{"success", "result": {variant, backend: bool, files, reason}}`; `backend` False = SPA-only starter (non-standard profile), no backend file touched |
| `graph/nodes.py` | `conversation_store.py` | `append()` → updated `list[dict]` |
| `graph/nodes.py` | `docker_runner.py` | `write_files()` → `(bool, list[str])` |
| `graph/nodes.py` | `docker_runner.py` | `run_tests()` → `(bool, str)` |
| `graph/nodes.py` | `graph/tools.py` | `tool_app_facts(backend_path)` → `{"success", "result": {"facts": str, "tables": int, "reason": str}}`; empty facts when skipped |
| `graph/nodes.py` | `graph/tools.py` → `scripts/nesti_projects.py` | `tool_project_record()` → `{"success", "result": entry}`: the `.env` project's last-orchestrated time in `state/projects.json`, called by `node_setup` after the verified lock; a failure is logged and never changes the run |
| `graph/nodes.py` | `graph/tools.py` | `tool_plugin_skills()` → `{"success", "result": [{package, skill, revision, ref, arguments, phases, text}]}` in runtime order; `[]` without `active.json` or bindings; a malformed runtime or unusable enabled binding → `success=False`, which `node_plan` turns into a failed issue; called once per run, `node_code` reuses `plugin_skills` |
| `graph/nodes.py` | `graph/tools.py` → `github_client.py` | `tool_plugin_pr_ready(pr_number)` → `{"success", "result": [{package, revision, url, reply \| error}]}`, one per enabled subscription to `forge.pr_ready_event()`, read from `active.json` at call time; `[]` (nothing called) on GitLab or without a subscription; the PR is read once from the API (missing identity field → error), each POST is plain `requests`, HMAC-signed with its own `secret_file`, no redirects, no GitHub token, 10 s timeout; `node_commit` calls it after the close attempt and only logs/alerts (html-escaped) per failure — never changes `mr_url`, the issue or cleanup; no retry |
| `graph/tools.py` | `rust_runner.py` | `RustRunner().run_tests(path)` / `run_bootstrap(path)` → `(bool, str)`; `run_tests` is chosen by `backend_preset.detect(folder)`, else `NESTI_BACKEND`; `run_bootstrap` follows `NESTI_BACKEND` |
| `graph/tools.py` | `docker_runner.py` | `run_app_facts()` → `(bool, str)` |
| `graph/tools.py` | `docker_runner.py` | `run_openapi_export()` / `run_bootstrap(repo_path, *, domain_focused=False)` / `run_scramble_install()` → `(bool, str)` |
| `graph/tools.py` | `frontend_runner.py` | `run_vitest()` / `run_playwright()` → `(bool, str)` |
| `graph/tools.py`, scripts | `forge.py` | `issue_client()` / `repo_client()` → a fresh client per call; an unsupported `NESTI_FORGE` raises `ValueError`; notes carry `trusted` (always `True` on GitLab; GitHub: OWNER/MEMBER/COLLABORATOR); a GitHub issue by any other author is never pending |
| `mcp_server/server.py` | `forge.py` | `bind_client(NESTI_CLIENT_REMOTE)`: the remote's host picks the forge — `NESTI_GITHUB_URL`'s (default github.com, only when `NESTI_GITHUB_TOKEN` is set) → GitHub, `NESTI_GITLAB_URL`'s (only when `NESTI_GITLAB_TOKEN` is set and not a `your_*` placeholder) → GitLab, neither → every project tool refused; a bound process's `kind()` is that forge (`NESTI_FORGE` is the orchestrator setting), `default_branch()` the forge's repository default |
| `graph/tools.py` | `gitlab_issues_client.py`, `github_issues_client.py` | `lock/close/reopen/pause/resume_issue()` → `bool`, verified by independent GET; `post_note()` (via `issue_domain`) → note id, read back by GET, raises on failure |
| `graph/tools.py` | `issue_domain.py` | `answer(..., question=DOMAIN_QUESTION)` → `list[str]` (`[]` = no answer; a single-choice question needs exactly one option); `ask(..., question)` posts the question + pauses, raises `RuntimeError` when the pause is unverified; `reconcile()` → `{resumed, asked, waiting, errors, self_replies}` over every `QUESTIONS` marker; `self_replies` = `{issue_id, note_id, author}` of answers posted with Nesti's own token (never accepted) |
| `graph/nodes.py` | `graph/tools.py` | `tool_issue_scaffold_answer(issue_id)` → `{"success", "result": "default" \| "domain" \| ""}` (`""` = no answer); `tool_issue_ask_scaffold(issue_id)` → `{"success", "result": {issue_id, options}}`, pause verified; `tool_laravel_bootstrap(repo_path, spa_path="", domain_focused=False)` → `{"success", "result": {created, mode, reason, output}}` |
| `graph/nodes.py` | `graph/tools.py` | `tool_issue_pause_with_note(issue_id, note)` → `{"success", "result": {issue_id, status: "paused"}}`: `post_note` read back, then `pause_issue` verified; for refusals that are not questions (unsupported project, frontend-only issue without a usable SPA) |
| `main.py`, `graph/nodes.py` | `project_layout.py` | `app_mode()` → `"api"` \| `"spa"` (`"spa"` when unset/empty), raises `ValueError` otherwise; `clone_layout()` / `ensure_layout()` raise `UnsupportedProjectError(reason, layout)` for a Laravel app that renders its own frontend, other `LayoutError`s unchanged |
| `task_engine.py` | `graph/tools.py` | `tool_issue_reconcile_questions()` (domain and scaffold questions) before `tool_issue_list_pending()`; failure logged, never aborts the poll |
| `task_engine.py` | `run_claims.py` | `lease_acquire(instance)` → holder id (ours = held), `None` without Redis; `lease_renew(instance)` → `True` extended, `False` no longer ours, `None` without Redis; `lease_release(instance)` → `bool`; never raise. A foreign holder: loop mode skips the whole poll (heartbeat, reconcile, recovery, listing) with one warning + Telegram alert per standby streak, a single run returns False with one error line; without Redis polling continues with one warning, no recovery. A daemon thread renews every `LEASE_TTL_SECONDS / 3`; a lost lease stands by after the in-flight issue |
| `task_engine.py` | `graph/tools.py` | loop mode, once per process, on the first poll that holds the orchestrator lease: `tool_issue_recover_claims(instance)` (claims recorded by `instance` are never touched) → `{"success", "result": {released: [{issue_id, instance, t, cleaned}], dropped: [{issue_id, cleaned}], errors}}` with `cleaned` = `{workspace: bool, sandboxes: int}` (each dead claim's `nesti.run=<run_id>` containers + networks and its workspace, only when it is `<tmp>/ai-dev-<issue_id>-*` itself; cleanup failures go to `errors`, never block the release), one `RECOVERED:` line per released issue; `success=False` without Redis (warning, polling continues); single runs never recover |
| `graph/nodes.py` | `graph/tools.py` | `tool_issue_record_claim(issue_id, instance, run_id, workspace)` after node_setup's verified lock and mkdtemp (failure = warning); `tool_issue_release_claim(issue_id)` in node_cleanup and the crash handler deletes the claim only once the issue no longer carries the lock (no claim → no forge call); `tool_issue_drop_claim(issue_id)` deletes it unconditionally in node_commit on an MR failure and right after an opened MR, before the close (a lock left there is a hold for a human, never recovered); MCP locks never get a claim and are never released |
| `graph/tools.py` | `skill_catalog.py` | `select_skills()` never raises, returns `list[Skill]` |
| `mcp_server/tools/*.py` | `graph/tools.py` | pass-through `{"success": bool, ...}` — no reshaping |
| `mcp_server/tools/skills.py` | `skill_loader.py` / `skill_catalog.py` | returns JSON-serialisable dicts (never `Skill` dataclasses) |
| MCP clients (stdio) | `mcp_server/server.py` | tools registered at import; served via `app.run_stdio_async()` |
| `skill_loader.py` | callers | `load_skills(issue)` never raises, returns `list[Skill]` |
| `telegram_notifier.py` | callers | `notify(msg)` never raises |
| `llm_client.py` | `scripts/oauth.py` | `provider_priority(saved)` → every `PRIORITY_PROVIDERS` name, saved/env order first; `TokenStore.get_inactive()` → `set[str]` |
| `graph/tools.py` | `scripts/oauth.py` | `TokenStore` — degrades to in-memory on a Redis outage, never raises; `fetch_usage(store, name, token_data)` renews + persists credentials before `get_usage()` |
| `graph/nodes.py` | `graph/tools.py` | `tool_quota_check()` → `{"success": bool, "result": {<provider>: {"remaining": int\|None, ...}}}` |
| `llm_client.py` | `scripts/oauth.py` | `PROVIDERS[key].fresh_credentials(token_data)` → usable `token_data`; caller persists it when it differs |
| `llm_client.py` | callers | `BaseLLMClient.available` → `bool`, cheap and side-effect free; consulted before every attempt |
| `graph/tools.py` | `vector_store.py` / `semantic_cache.py` | memory tools degrade gracefully (`success=True`, empty list or `stored=False`) when memory unavailable; `success=False` only on genuine exception |
| `llm_client.py` | `stats` | `with stats.llm_request(role, provider)` per cascade attempt; `_log_usage` → `stats.usage(raw)` |
| `graph/tools.py` | `stats` | `stats.instrument(globals())`; result unchanged; recorded only inside a run |
| `task_engine.py` | `stats` | `begin(issue_id, subject)` before `graph.invoke`, `end()` in `finally` |
| `scripts/oauth.py` | `stats.view` | `cli_stats(args)` → probes the `nesti-stats` server, prints `http://127.0.0.1:8790/`; exit code 0, 1 when the server is down |
| `mcp_server/tools/stats.py` | `stats.report` | `summary(since_hours, project)` → `{"success": bool, "result"\|"error"}`; never raises; `cost_usd` `None` when nothing is priced |

---

## Code Style

- Python 3.12+, type hints on all public functions
- `str | None` union syntax (not `Optional[str]`)
- `logger = logging.getLogger(__name__)` in every module
- Constants at module level in `UPPER_SNAKE_CASE`
- Private helpers prefixed with `_`
- Docstrings on all public classes and functions
- No bare `except:` — always `except Exception as exc:`
- PSR-12 for all generated PHP code
- Vue 3 Composition API with `<script setup>` for all generated Vue code —
  never `@vue/compat`, never the Options API unless the project already uses it
