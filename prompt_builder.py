"""
prompt_builder.py – constructs all prompts used by the orchestrator.

The orchestrator now drives a Laravel 13 + PrimeVue 5 codebase: backend code is
a Laravel API, frontend code is a separate Vue 3 + PrimeVue SPA that reaches the
Laravel API over HTTP.

Task scope
──────────
  Both system prompts and the plan structure are composed for the issue's scope
  (issue_scope.py): ``backend``, ``frontend`` or ``fullstack``.  A frontend
  issue gets no database policy, no Laravel/Scramble rules and no PHPUnit
  instructions; a backend issue gets no PrimeVue rules and no Vitest/Playwright
  instructions; fullstack carries both — what every issue received before
  scopes existed, and still the answer whenever the scope is uncertain.

  Each system prompt carries a TASK SCOPE block near its end, with the BACKEND
  ARCHITECTURE block (the issue-specific parts) right before the output format,
  so the issue-independent head is one prefix the providers can cache: the side
  of the application the change stays on, and documentation files (README.md,
  CHANGELOG.md, docs/) out of the change unless the issue asks for them
  (issue_scope.documentation_request).  The planner declares the scope of its
  plan on line 1 (``SCOPE: …``); node_plan parses it, and the coding prompt
  follows the plan.

Plugin skills
─────────────
  Enabled plugin skill bindings (``nesti /plugin``) arrive as node_plan's
  per-issue snapshot, never read from disk here.  Each binding's text enters
  the system prompt of the phases it is bound to, verbatim and in snapshot
  order, under one generic header that keeps Nesti's plan format, FILE/DELETE
  output, question handling, database rules, test gates and TASK SCOPE in
  charge.  The block sits right before TASK SCOPE: the core head stays the
  same with or without plugins.  The enable-time size limit bounds it; nothing
  is truncated and no other budget changes.

Context budget strategy
───────────────────────
  Planning phase  : DeepSeek API — generous budget, 15 000 chars of issue-URL
                    skill docs plus up to 20 000 chars of the vendored
                    Laravel/PrimeVue reference corpus.
  Coding phase    : Qwen3 at 8192 tokens — issue-URL skills excluded by default
                    to keep the context lean.  Set INCLUDE_SKILLS_IN_CODE_PROMPT=1
                    to enable them (e.g. when routing to DeepSeek or Claude).

  Two skill channels, two rules:
    • Issue-URL skills (`skills`)         — gated by INCLUDE_SKILLS_IN_CODE_PROMPT
                                            in the coding phase.
    • Vendored reference corpus
      (`catalog_skills`)                  — injected into the coding phase ALWAYS,
                                            regardless of that flag.  The coder
                                            needs the Laravel/PrimeVue framework
                                            docs on every attempt, so the env flag
                                            never suppresses them; it governs only
                                            the issue-URL skills.

  The coding-phase issue-URL budget is evaluated at call time — not at import
  time — so .env loading order never causes a stale value.

  memory sections (additive, and empty whenever memory is off):
    • Retrieved Reference Snippets — Qdrant chunks of the vendored corpus,
      minus any passage the keyword catalog already injected verbatim.  The
      test is on content, not on the document URL: the catalog injects only
      the first 7 000 chars of a document, and the passages past that cap are
      exactly what the vector index exists to reach.
    • Past Nesti Experience        — plans of similar merged issues (planning).
    • Earlier Failed Attempts      — older failures of this issue (coding).
  If the local Qwen tier starts truncating, lower _QDRANT_CODE_BUDGET rather
  than _CATALOG_CODE_BUDGET: the catalog is the proven source.
"""

import math
import os
from datetime import datetime, timezone
from typing import NamedTuple

import backend_preset
import forge
import frontend_preset
import skill_concepts
from issue_scope import SCOPES, documentation_request
from skill_loader import Skill, format_skills_for_prompt

# ── Context budgets ────────────────────────────────────────────────────────────
_PLAN_SKILL_CHAR_BUDGET: int = 15_000              # issue-URL skills, planning phase
_CODE_SKILL_CHAR_BUDGET_WHEN_ENABLED: int = 8_000  # issue-URL skills, coding phase (gated)
_CATALOG_PLAN_BUDGET: int = 20_000                 # vendored corpus, planning phase
_CATALOG_CODE_BUDGET: int = 14_000                 # vendored corpus, coding phase (always on)
_QDRANT_PLAN_BUDGET: int = 6_000                   # retrieved doc chunks, planning phase
_QDRANT_CODE_BUDGET: int = 5_000                   # retrieved doc chunks, coding phase
_SOLUTION_PLAN_BUDGET: int = 4_000                 # past solved issues, planning phase
_EPISODE_CODE_BUDGET: int = 3_000                  # recalled failures, coding phase

# A past plan larger than the remaining budget is cut to fit, but only when at
# least this much of it survives; a shorter stub carries no reusable approach.
_MIN_SOLUTION_PLAN_CHARS: int = 500
_PLAN_TRUNCATION_MARKER: str = "\n[… rest of this plan truncated …]"

# ── Framework versions ─────────────────────────────────────────────────────────
_LARAVEL_MAJOR: str = "13"

# ── Project context (read once at import; stable across the process lifetime) ──
_GITLAB_PROJECT: str = os.environ.get("NESTI_GITLAB_REPOSITORY", "the project")
_DEFAULT_BRANCH: str = os.environ.get("NESTI_GITLAB_DEFAULT_BRANCH", "main")

# Splits build_code_prompt's user prompt: everything before it is identical across attempts of one issue.
# llm_client caches it on Anthropic models and strips it for every other provider.
CACHE_BREAK = "<!-- nesti:cache-break -->"

# ── Prompt blocks ──────────────────────────────────────────────────────────────
# Every system prompt is composed from these blocks for the issue's scope
# (issue_scope.SCOPES): backend-only blocks never reach a frontend issue and vice
# versa; fullstack carries both.  Plain (non-f) strings need no brace escaping;
# the f-strings double the braces of literal JavaScript objects.

_DATABASE_POLICY = """\
DATABASE POLICY — schema work is allowed, and these rules are absolute:
1. Schema changes go into NEW migrations under database/migrations. Never edit, rename, or
   delete a migration that already exists in the repository.
2. Every migration implements both up() and down(); down() reverses up() exactly.
3. Use the Schema builder / Blueprint API only. No raw DDL (DB::statement with CREATE, ALTER,
   DROP): the test suite runs on SQLite and vendor-specific SQL breaks it.
4. Never call migrate:fresh, migrate:reset, db:wipe, or truncate tables from application code,
   seeders, or tests.
5. Test and demo data comes from model factories (database/factories) and seeders
   (database/seeders) with Faker — never from hand-written INSERT statements.
6. Keep models in sync with the schema: $fillable, $casts, relationships, HasFactory.\
"""

# ── TASK SCOPE ─────────────────────────────────────────────────────────────────
_SCOPE_SUMMARY = {
    "backend": "backend — the issue changes the Laravel backend only.",
    "frontend": "frontend — the issue changes the user interface only.",
}

# What a narrow scope keeps out of the change.
_SCOPE_BOUNDARY = {
    "frontend": """\
- No backend files: no migration, model, factory, seeder, controller, FormRequest, API
  Resource, service, routes/api.php entry or PHPUnit test. The backend the UI needs is listed
  under Existing Repository State; use it as it is.""",
    "fullstack": "",
}

 # Models document their work by habit: without this rule nearly every new
# endpoint also rewrote README.md, which no issue had asked for.
_DOCUMENTATION_OUT_OF_SCOPE = """\
- Documentation is out of scope: the issue does not ask for it. Do not create, modify or
  delete README.md, CHANGELOG.md or any file under docs/ — not to describe what you add,
  and not when a plan, a reference document or a past solution lists them."""

_SCRAMBLE_DOCUMENTS_THE_API = """\
- The /api contract is documented by Scramble from the code itself (FormRequest rules,
  JsonResource shapes, PHPDoc): that is the only API documentation to write."""

# ── Roles ──────────────────────────────────────────────────────────────────────
_PLANNING_ROLE = {
    "backend": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} architect working on the "{_GITLAB_PROJECT}" project.
The repository IS a Laravel application; this issue concerns its backend.""",
}

_CODING_ROLE = {
    "backend": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} backend developer working on the "{_GITLAB_PROJECT}" project
on the "{_DEFAULT_BRANCH}" branch.""",
}

# ── Planning ───────────────────────────────────────────────────────────────────
_PLAN_COMMON_STANDARDS = """\
- State the changed behaviour, affected files, required tests and constraints concisely.
- Do not restate the repository inventory, repeat requirements across sections, or include code.
- If skill documentation is supplied in the prompt, incorporate its guidance into the plan and
  reference the source URL where relevant."""

_PLAN_BACKEND_STANDARDS = """\
- Name the Laravel artefacts explicitly: migration, model, factory, seeder, FormRequest,
  controller, API Resource, route entry.
- For API work, state which `/api` routes are added or changed and what the OpenAPI document
  must contain after the change (Scramble derives it from FormRequest rules, JsonResource
  shapes, and PHPDoc)."""

_SEEDER_REMOVAL_STANDARDS = """\
SEEDER REMOVAL — only when the issue explicitly asks to remove an existing seeder:
- Physically delete its PHP file using a DELETE directive, not a FILE block with empty,
  no-op or replacement class content. Do not recreate it for PHPUnit or delete it at test time.
- Remove the seeder's call/registration and unused import from DatabaseSeeder and other
  callers, preserving unrelated seeding. Keep existing models, factories, API and migrations
  unless the issue also requests changes to them.
- Replace tests that invoke the removed seeder with PHPUnit removal coverage:
  assertFileDoesNotExist for its conventional PHP path and assertFalse(class_exists(...))
  using its fully qualified class name as a string, without importing or instantiating it.
- Run DatabaseSeeder through $this->seed(DatabaseSeeder::class) on the isolated migrated
  test database. Assert the affected table gets no rows from the removed seeder, while
  preserving unrelated seed behavior. A retained registration must fail this test.
- Test surviving API/factory behavior using the actual model/resource fields in the
  repository; never invent an alternative boolean or response field.
- A deletion still runs the normal PHPUnit gate; do not skip, weaken or mock it."""

_DOMAIN_REPOSITORIES_STANDARDS = """\
DOMAIN REPOSITORIES (strict) — the backend requires stemizer/laravel-domain-repositories:
- Feature code lives in app/Domains/{Domain}/ (namespace App\\Domains\\{Domain}\\), one folder per
  domain with the standard subfolders Console, Enums, Events, Exceptions, Helpers, Http, Jobs,
  Listeners, Models, Observers, Providers, Services, Repository, RepositoryContract; create only
  the subfolders the change needs. New controllers, requests, resources, models and services go
  there, not into the app/Http, app/Models or app/Services folders named under LARAVEL BACKEND.
  A model outside app/Models names its factory with #[UseFactory(...)] and the factory sets
  $model; migrations, factories, seeders and tests stay in database/ and tests/.
- Data access goes through the interface RepositoryContract/{Domain}Repository and its Eloquent
  implementation Repository/{Domain}Eloquent (class {Domain}Eloquent implements {Domain}Repository).
- The package binds every such pair automatically: never bind a repository in a service
  provider, AppServiceProvider or bootstrap/app.php.
- Controllers, services and jobs inject the contract ({Domain}Repository), never the Eloquent
  class or the model's query builder directly."""

_PLAN_TEST_STANDARDS = {
    "backend": """\
- Define the PHPUnit test cases (Feature/Unit) the implementation must satisfy, and the /api
  routes the OpenAPI gate must find documented. A backend task defines no Vitest or
  Playwright cases.""",
    "frontend": """\
- Define the Vitest (component) and Playwright (E2E) test cases the implementation must
  satisfy. At least one Playwright case opens the feature's page; SPA specs stub every API
  request (Playwright page.route through e2e/support/session). A frontend task defines no
  PHPUnit cases.""",
    "fullstack": """\
- Define the test cases the implementation must satisfy, in the layers the task actually
  touches, grouped by layer: PHPUnit (Feature/Unit) → OpenAPI → Vitest → Playwright. A
  frontend-only task defines no PHPUnit cases; a backend-only task defines no Vitest or
  Playwright cases. A UI change gets at least one Playwright case that opens the feature's
  page; SPA specs stub every API request (Playwright page.route through e2e/support/session).
  A model or /api collection this change adds ships its own factory and seeder.""",
}

_PLANNING_OUTPUT_FORMAT = """\
OUTPUT FORMAT:
- Line 1, alone: the scope of this plan — SCOPE: backend, SCOPE: frontend or SCOPE: fullstack.
- Then plain markdown, numbered or bulleted lists where appropriate.
- Do NOT write any code in this step.
- Do NOT include pleasantries or meta-commentary."""

# Framework-specific detail belongs only where the issue changes it.
_PLAN_STRUCTURE = {
    "backend": (
        "Behaviour – the observable change in one sentence",
        "Files – path + change; name database/schema and API contract changes only when needed",
        "Tests – file + behaviour asserted (PHPUnit; OpenAPI for changed /api routes)",
        "Constraints – compatibility, risks, ambiguities, skipped work and checks not performed",
    ),
    "frontend": (
        "Behaviour – the observable change in one sentence",
        "",  # the preset's files item: _FrontendPrompts.plan_files_item
        "Backend used as it is – only existing routes/response fields this change depends on",
        "Tests – file + behaviour asserted (Vitest / Playwright), including E2E data source",
        "Constraints – compatibility, risks, ambiguities, skipped work and checks not performed",
    ),
    "fullstack": (
        "Behaviour – the observable change in one sentence",
        "Files – path + change; include only affected database, API and frontend contracts",
        "Tests – file + behaviour asserted in each affected layer (PHPUnit / OpenAPI / Vitest / Playwright)",
        "Constraints – compatibility, risks, ambiguities, skipped work and checks not performed",
    ),
}

_SCOPE_DECLARATION = {
    "backend": (
        "SCOPE: backend — or SCOPE: fullstack when the issue cannot be solved without frontend "
        "changes (say why under Constraints)"
    ),
    "frontend": (
        "SCOPE: frontend — or SCOPE: fullstack when the issue cannot be solved without backend "
        "changes, e.g. the endpoint the UI calls does not exist yet (say why under Constraints)"
    ),
    "fullstack": (
        "SCOPE: fullstack — or SCOPE: backend / SCOPE: frontend when the plan changes only that side"
    ),
}

# ── Coding ─────────────────────────────────────────────────────────────────────
_CODING_STANDARDS = """\
CODING STANDARDS:
- Resolve uncertainty from the supplied repository context; do not invent contracts or fields."""

_BACKEND_STANDARDS = """\
LARAVEL BACKEND (PHP):
- PSR-12. Controllers in app/Http/Controllers stay thin; business logic goes to app/Services
  or model methods.
- Validation lives in FormRequest classes (app/Http/Requests) with a rules() method, or in an
  explicit $request->validate([...]) call — Scramble can only document those two forms.
- Eloquent models in app/Models with $fillable, $casts, relationships and HasFactory.
- API responses go through API Resources (app/Http/Resources) extending JsonResource.
- API routes go in routes/api.php (or the route files it loads); their URL prefix is the
  apiPrefix that bootstrap/app.php's withRouting() sets (Laravel default /api). Register each
  URI so the served path is exactly the one the issue names. Web routes in routes/web.php.
- Feature tests in tests/Feature, unit tests in tests/Unit. Build, authorise and authenticate
  users and pick the database trait the way the quoted existing Feature test and
  tests/TestCase.php do (RefreshDatabase when there is none); call Model::factory() only on a
  model that uses HasFactory.
- Do not create or modify: composer.json beyond adding a package you actually need,
  phpunit.xml, bootstrap/app.php, config/scramble.php.

API DOCUMENTATION (Scramble, dedoc/scramble is already installed):
- Every route under /api must end up in the generated OpenAPI document. The pipeline runs
  `php artisan scramble:export --path=openapi.json`, compares the result with
  `php artisan route:list --json`, and FAILS the attempt when an /api route is missing.
- Make it inferable instead of annotating: typed FormRequest rules for the request, a
  JsonResource for the response, and a one-line PHPDoc summary above each controller method.
- Use #[Response(status, description, type: '...')] from Dedoc\\Scramble\\Attributes only when
  the response cannot be inferred. Never use #[ExcludeRouteFromDocs].
- Never add a Gate named viewApiDocs and never change config/scramble.php.
- When a provider restricts Scramble with Scramble::routes(...) (quoted under Existing
  Repository State), every new /api route must be admitted by that filter: edit the filter in
  place, keeping its existing entries.
- Do NOT write a PHPUnit test that inspects the generated OpenAPI document. Verifying it is
  the pipeline's own job, and the document's path keys are relative to the server URL, so an
  assertion like assertArrayHasKey('/api/tasks', $doc['paths']) fails even when the route is
  correctly documented. tests/Feature/OpenApiDocumentationTest.php already covers the wiring."""

_VITEST_VUE_INTERACTIONS = """\
- In Vitest, assert user-visible behaviour through rendered text, interactions and emitted
  events. Do not pin a library's incidental defaults (null versus undefined, unset props),
  exact component/column counts or full prop arrays. Remove those brittle assertions when
  extending an existing test; keep the required behaviour covered. A DataTable with zero rows
  still renders an empty-message row: assert that message, not an empty list of tr elements.
- Drive Vitest interactions through DOM controls (radio/checkbox: await setValue(true)) or
  the child component's public update:modelValue event, not assignments to wrapper.vm state.
  Clicking a detached label in jsdom need not activate its input; use the input or public event.
  Import nextTick from 'vue' and mount/flushPromises from '@vue/test-utils'; nextTick is NOT
  exported by @vue/test-utils. Import every component passed to findComponent explicitly.
  Await mount's initial fetch before interacting; after a manually emitted event, await
  nextTick(), then flushPromises() for resulting fetches before asserting rows or table props.
  Advance fake timers for debounced work."""

# Framework-neutral: shared by every preset's SPA rules.
_VITEST_FETCH_MOCKS = """\
- For paginated fetch mocks, derive each response from the requested URL's page/search/sort
  and one fixed dataset; meta.total describes that dataset, not the current page length.
  Mounting and changing a filter can both fetch page 1: do not exhaust mockResolvedValueOnce
  pages and silently fall back to unrelated default rows. Test a filtered result spanning
  two pages, including its total, last-page rows and reset to page 1 after a filter change.
  Configure that mock before mount and keep it active for every fetch in the test. Example
  for a page-only API (adapt the envelope and supported search/sort to the existing contract):
    fetchMock.mockImplementation(async input => {
      const page = Number(new URL(input, 'http://localhost').searchParams.get('page') || 1);
      return { ok: true, json: async () => ({
        data: dataset.slice((page - 1) * pageSize, page * pageSize),
        meta: { total: dataset.length, per_page: pageSize, current_page: page }
      }) };
    });
  For locally paginated filtered results, assert visible rows and paginator props, not the
  last fetch's page number: changing local pages need not send any HTTP request."""

_VITEST_ON_FAILURE = """\
- On failure, check the test's interaction, update timing and mock contract before changing
  working application code. Repair invalid test setup without weakening the expected behaviour."""

_VITEST_PRIMEVUE_JSDOM = """\
- jsdom has no window.matchMedia or ResizeObserver, which PrimeVue calls while mounting Select,
  the DataTable paginator and overlays. vitest.setup.js provides both when the quoted
  vitest.config.js lists it under setupFiles; otherwise stub both with vi.stubGlobal in the spec
  before mount."""

_VITEST_GUIDANCE = "\n".join(
    (_VITEST_VUE_INTERACTIONS, _VITEST_FETCH_MOCKS, _VITEST_ON_FAILURE, _VITEST_PRIMEVUE_JSDOM))

_TEST_PHPUNIT = """\
- PHPUnit (`php artisan test`) runs whenever the change creates, modifies or deletes PHP, so
  every PHP change ships a Feature or Unit test. Migrations are executed before the suite:
  a broken migration fails the layer.
- The OpenAPI layer runs when the change touches routes/api.php, a route file under routes/<dir>/,
  or an Http/Controllers, Http/Resources or Http/Requests folder (also inside a domain)."""

_TEST_SPA_LAYERS = """\
- Vitest and then Playwright run when the change touches the SPA folder. Playwright builds the
  SPA (`npm run build`) and serves it with `vite preview` on http://127.0.0.1:4173; the Laravel
  API is NOT running, so every request the page sends must be answered by a stub.
- Sign-in and API stubs come from <frontend>/e2e/support/session.(ts|js): signIn(page, user?)
  registers a catch-all that logs and answers every unstubbed fetch/XHR with 404 JSON, stubs the
  requests the signed-in layout sends on every page, and seeds the session with
  page.addInitScript exactly as the app's own sign-in stores it (the storage keys and stored-user
  shape of the quoted files); stubApi(page, { 'GET /path': body | { status, json } }) answers
  fetch/XHR requests whose method matches and whose URL path ends with that path, else calls
  route.fallback(). Call signIn, then stubApi, then page.goto.
- When that helper is absent, create it in this change with exactly those two exports; when it
  exists, import it and never redefine either function in a spec. Fill the login form only in a
  spec about signing in.
- API paths are those the SPA's HTTP client builds: its base URL may be absolute and need not end
  in /api. Stub bodies follow the backend's API Resources under Existing Repository State."""

_TEST_LOCATORS = """\
- Use precise Playwright locators: getByRole('radio', { name: 'Done', exact: true }),
  getByLabel('Done', { exact: true }), getByTestId, or getByText(..., { exact: true }).
  Substring names such as 'Done' can also match 'Not done' and fail strict mode.
- Register page.waitForResponse before the action that sends the request, then await the
  saved promise. For rendered results, use Playwright's auto-waiting assertions, not sleeps."""

_TEST_SCOPE_NOTE = {
    "frontend": """\
- Write no PHPUnit test and no PHP class.""",
}

_CODE_OUTPUT_FORMAT = """\
OUTPUT FORMAT – use these exact forms for every affected file:

To change part of an existing file, one or more search/replace pairs:
### EDIT: <relative/path/to/file.ext>
<<<<<<< SEARCH
<existing lines, copied verbatim>
=======
<replacement lines>
>>>>>>> REPLACE

To create a file, or to rewrite one when most of it changes:
### FILE: <relative/path/to/file.ext>
```<language>
<complete file content>
```

To physically remove a file, emit one standalone line with no code fence or body:
### DELETE: <relative/path/to/file.ext>

To keep the previous attempt's change to a path exactly as it is now (retries only):
### KEEP: <relative/path/to/file.ext>

- One FILE, EDIT, DELETE or KEEP per path. Paths stay inside the repository.
- Prefer EDIT for an existing file whose body is quoted under Existing Repository State. Each
  SEARCH copies whole lines verbatim (indentation included) from that quote, as few as possible
  yet matching exactly one place; pairs apply in order, each to the result of the one before.
  Never let a SEARCH span "… (truncated)" or an elided "{ … }"; never EDIT a migration or a file
  whose body is omitted.
- FILE bodies must be complete — no placeholders like "// rest unchanged". Use FILE only for a
  new file or when most of an existing file changes.
- DELETE removes the file before tests; an empty FILE body does not delete it.
- Delete only files whose removal the issue/plan requires. Never delete migrations,
  directories, symlinks or .git metadata.
- Every response is the COMPLETE change: name every path the feature changes on every attempt,
  even when only one test needs correction. A path of the previous change set you omit is
  reverted to the original state. Existing Repository State shows the workspace as it is now,
  INCLUDING the previous attempt's changes: FILE replaces it, EDIT applies to it. KEEP a previous
  change that is already right; EDIT or FILE only what needs correcting; retain required DELETE
  directives. Before answering, check the plan and previous change set."""

_EXISTING_TEST_RULE = """
- An existing test may only be changed in the assertions the issue makes wrong; never remove
  or loosen its other assertions."""

_CODE_TEST_INSTRUCTIONS = {
    "backend": """\
- Include a PHPUnit Feature or Unit test for every behaviour the plan changes.
- Include a new migration, factory or seeder only when the plan requires creating it;
  a removal uses DELETE and its removal tests, never a replacement seeder.
- Add or extend the Feature test that proves each new or changed /api route responds as
  documented.""" + _EXISTING_TEST_RULE,
    "frontend": """\
- Include a Vitest spec for every component you create or change, and a Playwright spec for
  the user flow the issue names.""" + _EXISTING_TEST_RULE,
}

_CODE_REPOSITORY_RULE = {
    "backend": """\
- Respect "Existing Repository State" above: it lists what the repository ALREADY has.
  Never write a create-table migration for a table listed there — add a separate
  ALTER-style migration instead. Do not emit unrelated original files; keep or re-emit files
  already changed by this feature on every retry. Reuse existing models, controllers, resources and
  routes rather than creating a second copy under a different path.""",
    "frontend": """\
- Respect "Existing Repository State" above: it is the current workspace, INCLUDING the
  previous attempt's changes, not a new baseline. Do not emit unrelated original files;
  keep or re-emit files already changed by this feature on every retry. Reuse existing components
  and routes rather than creating a second copy under a different path.""",
}
_CODE_REPOSITORY_RULE["fullstack"] = _CODE_REPOSITORY_RULE["backend"]


# ── Frontend preset text ───────────────────────────────────────────────────────
class _FrontendPrompts(NamedTuple):
    """The prompt text that names a frontend preset's framework and library, keyed by scope where it varies."""

    planning_role: dict[str, str]       # frontend, fullstack
    coding_role: dict[str, str]         # frontend, fullstack
    scope_summary_fullstack: str
    scope_boundary_backend: str
    plan_spa_standards: str
    plan_files_item: str
    spa_standards: str
    test_scope_note: dict[str, str]     # backend, fullstack
    code_test_fullstack: str
    layout_words: dict[str, str]        # no_spa, root_spa ({frontend}), separate_spa ({frontend}, {backend})


_FRONTEND_PROMPTS: dict[str, _FrontendPrompts] = {
    "primevue": _FrontendPrompts(
        planning_role={
            "frontend": f"""\
You are a senior PrimeVue 5 frontend architect working on the "{_GITLAB_PROJECT}" project.
The repository IS a Laravel application whose frontend is a separate Vue 3 + PrimeVue SPA that
reaches the Laravel API over HTTP; this issue concerns that frontend.""",
            "fullstack": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} architect and PrimeVue 5 frontend architect working on the
"{_GITLAB_PROJECT}" project. The repository IS a Laravel application: backend code is Laravel,
frontend code is a separate Vue 3 + PrimeVue SPA that reaches the Laravel API over HTTP.""",
        },
        coding_role={
            "frontend": f"""\
You are a senior Vue 3 + PrimeVue 5 frontend developer working on the "{_GITLAB_PROJECT}"
project on the "{_DEFAULT_BRANCH}" branch. The repository is a Laravel application; its
frontend is a separate Vue 3 + PrimeVue SPA that reaches the Laravel API over HTTP.""",
            "fullstack": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} + PrimeVue 5 developer working on the "{_GITLAB_PROJECT}" project
on the "{_DEFAULT_BRANCH}" branch.""",
        },
        scope_summary_fullstack="fullstack — the issue may change both the Laravel backend and the Vue frontend.",
        scope_boundary_backend="""\
- No frontend files: no .vue component, JavaScript, CSS, page view, package.json change,
  Vitest spec or Playwright spec. Those layers do not run for a backend change, so nothing
  would verify such a file.""",
        plan_spa_standards="""\
- For UI work, name the **PrimeVue components** to be used instead of describing raw HTML.
- Follow the SPA's existing structure shown under Existing Repository State (router module,
  pages folder, stores, API client modules).
- The feature reaches the page through the existing router; keep the plugin/theme
  registrations in src/main.*.""",
        plan_files_item="Files – path + change, PrimeVue components and served entry wiring where needed",
        spa_standards="""\
PRIMEVUE SPA (Vue 3):
- Vue 3 Composition API with <script setup>, in the SPA's language (TypeScript when
  tsconfig.json exists). Never @vue/compat, never the Options API.
- Use PrimeVue components instead of hand-written markup. Import them per file unless the
  project registers them globally.
- Keep every plugin, theme and component registration in src/main.*.
- Register a new page in the existing router; call the API through the existing HTTP
  client/service module.
- Components and Vitest specs follow the existing locations shown under Existing Repository
  State (else src/components/__tests__/<Name>.spec.(ts|js)); Playwright specs go in
  <frontend>/e2e/<feature>.spec.(ts|js).
- vitest.config.js, vitest.setup.js and playwright.config.js already exist: never rewrite them. package.json may
  only gain dependencies; "@playwright/test": "1.50.0" stays exact.
""" + _VITEST_GUIDANCE,
        test_scope_note={
            "backend": """\
- Vitest and Playwright do not run for a backend change: write no .vue file, no Vitest spec
  and no Playwright spec.""",
            "fullstack": """\
- A backend-only task needs no .vue file, no Vitest spec and no Playwright spec. A frontend-only
  task needs no PHP code and no PHPUnit test.""",
        },
        code_test_fullstack="""\
- Include the test files for every layer the plan touches (PHPUnit for PHP,
  Vitest + Playwright for Vue.js). Skip the layers the plan does not touch.
- Include a new migration, factory or seeder only when the plan requires creating it;
  a removal uses DELETE and its removal tests, never a replacement seeder.
- Add or extend the Feature test that proves each new or changed /api route responds as
  documented.""" + _EXISTING_TEST_RULE,
        layout_words={
            "no_spa": "This project has no SPA: never create .vue, JavaScript or CSS files.",
            "root_spa": (
                "The SPA lives in {frontend}/; every Vue/JS/CSS/test file goes under {frontend}/, never "
                "into resources/js or resources/css of the Laravel app."
            ),
            "separate_spa": (
                "The Vue SPA lives in {frontend}/, a separate application (FILE paths {frontend}/src/…, "
                "{frontend}/e2e/…); it reaches the API only over HTTP. Never put Vue, JavaScript or CSS "
                "into {backend}/."
            ),
        },
    ),
    "react-mantine": _FrontendPrompts(
        planning_role={
            "frontend": f"""\
You are a senior React 19 + Mantine 9 frontend architect working on the "{_GITLAB_PROJECT}" project.
The repository IS a Laravel application whose frontend is a separate React + Mantine SPA that
reaches the Laravel API over HTTP; this issue concerns that frontend.""",
            "fullstack": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} architect and React 19 + Mantine 9 frontend architect working on the
"{_GITLAB_PROJECT}" project. The repository IS a Laravel application: backend code is Laravel,
frontend code is a separate React + Mantine SPA that reaches the Laravel API over HTTP.""",
        },
        coding_role={
            "frontend": f"""\
You are a senior React 19 + Mantine 9 frontend developer working on the "{_GITLAB_PROJECT}"
project on the "{_DEFAULT_BRANCH}" branch. The repository is a Laravel application; its
frontend is a separate React + Mantine SPA that reaches the Laravel API over HTTP.""",
            "fullstack": f"""\
You are a senior Laravel {_LARAVEL_MAJOR} + React 19 + Mantine 9 developer working on the "{_GITLAB_PROJECT}" project
on the "{_DEFAULT_BRANCH}" branch.""",
        },
        scope_summary_fullstack="fullstack — the issue may change both the Laravel backend and the React frontend.",
        scope_boundary_backend="""\
- No frontend files: no .tsx/.jsx component, JavaScript, CSS, page view, package.json change,
  Vitest spec or Playwright spec. Those layers do not run for a backend change, so nothing
  would verify such a file.""",
        plan_spa_standards="""\
- For UI work, name the **Mantine components** to be used instead of describing raw HTML.
- Follow the SPA's existing structure shown under Existing Repository State (router module,
  pages folder, stores, API client modules).
- The feature reaches the page through the existing router and navbar; keep MantineProvider, the
  theme and the @mantine/*/styles.css imports in src/main.*.
""" + skill_concepts.vocabulary_hint(),
        plan_files_item="Files – path + change, Mantine components and served entry wiring where needed",
        spa_standards="""\
MANTINE SPA (React 19 + Mantine 9):
- React function components and hooks, in the SPA's language (TypeScript .tsx when
  tsconfig.json exists, else .jsx); no class components.
- Use Mantine components instead of hand-written markup, imported per file from their package
  (@mantine/core, @mantine/form, @mantine/dates, @mantine/notifications, @mantine/modals);
  icons from @tabler/icons-react.
- src/main.* keeps exactly one MantineProvider, ModalsProvider, Notifications, the theme and
  every @mantine/*/styles.css import as they are. A package whose styles a change needs gets
  its styles.css import there, after @mantine/core/styles.css.
- A new page is a route in the existing router (src/router/index.*) plus an entry in the layout
  navbar (src/layout/AppNavbar.*) when it exists. Call the API through the existing HTTP
  client module.
- Mantine Table has no sorting, pagination or selection: build them as in the Nesti CRUD table
  pattern. Never add mantine-datatable, @tanstack/react-table or any other grid package.
- Forms use useForm from @mantine/form; a 422 response's errors go to form.setErrors.
- package.json may only gain dependencies. Every @mantine/* package uses exactly the version
  string of @mantine/core. "@playwright/test": "1.50.0" stays exact.
- vitest.config.js, vitest.setup.mjs, playwright.config.js and test-utils/ already exist: never
  rewrite them.
- Vitest specs import render, screen, userEvent, waitFor and every other testing helper from the
  SPA's test-utils folder through a relative import, never from @testing-library/react. Its
  render wraps the tree in MantineProvider env="test" (no transitions, no portals),
  ModalsProvider and Notifications; a Mantine component rendered without MantineProvider throws.
- Assert visible behaviour through role, label and text queries. Interact with
  await userEvent.click/type. Await findBy* for data loaded on mount. Mock the API module with
  vi.mock using the same specifier the component imports.
- Select/MultiSelect/Autocomplete: click the textbox by its label, then
  getByRole('option', { name }) (q-combobox-testing.md). Modal content is queried through screen
  right after the click: env="test" renders it inline and without transitions.
""" + _VITEST_FETCH_MOCKS + "\n" + _VITEST_ON_FAILURE,
        test_scope_note={
            "backend": """\
- Vitest and Playwright do not run for a backend change: write no .tsx/.jsx file, no Vitest spec
  and no Playwright spec.""",
            "fullstack": """\
- A backend-only task needs no .tsx/.jsx file, no Vitest spec and no Playwright spec. A frontend-only
  task needs no PHP code and no PHPUnit test.""",
        },
        code_test_fullstack="""\
- Include the test files for every layer the plan touches (PHPUnit for PHP,
  Vitest + Playwright for React). Skip the layers the plan does not touch.
- Include a new migration, factory or seeder only when the plan requires creating it;
  a removal uses DELETE and its removal tests, never a replacement seeder.
- Add or extend the Feature test that proves each new or changed /api route responds as
  documented.""" + _EXISTING_TEST_RULE,
        layout_words={
            "no_spa": "This project has no SPA: never create .tsx/.jsx, JavaScript or CSS files.",
            "root_spa": (
                "The SPA lives in {frontend}/; every React/JS/CSS/test file goes under {frontend}/, never "
                "into resources/js or resources/css of the Laravel app."
            ),
            "separate_spa": (
                "The React SPA lives in {frontend}/, a separate application (FILE paths {frontend}/src/…, "
                "{frontend}/e2e/…); it reaches the API only over HTTP. Never put React, JavaScript or CSS "
                "into {backend}/."
            ),
        },
    ),
}


def _fp() -> _FrontendPrompts:
    """The prompt text of the active frontend preset, naming the active backend."""
    prompts = _FRONTEND_PROMPTS[frontend_preset.current().key]
    if backend_preset.current().key == "php":
        return prompts
    return _FrontendPrompts(*(
        {name: _backend_text(text) for name, text in field.items()} if isinstance(field, dict)
        else _backend_text(field) for field in prompts
    ))


# ── Backend preset text ────────────────────────────────────────────────────────
class _BackendPrompts(NamedTuple):
    """The prompt blocks written for one backend framework; shared text goes through ``_backend_text``."""

    database_policy: str
    plan_standards: str
    standards: str
    seeder_removal: str
    testing: str
    documentation: str  # how the API gets documented; "" when nothing generates it
    core_apis: str      # verified call forms for a framework models do not know; "" when they do


_BACKEND_PROMPTS: dict[str, _BackendPrompts] = {
    "php": _BackendPrompts(
        database_policy=_DATABASE_POLICY,
        plan_standards=_PLAN_BACKEND_STANDARDS,
        standards=_BACKEND_STANDARDS,
        seeder_removal=_SEEDER_REMOVAL_STANDARDS,
        testing=_TEST_PHPUNIT,
        documentation=_SCRAMBLE_DOCUMENTS_THE_API,
        core_apis="",
    ),
    "rust": _BackendPrompts(
        database_policy="""\
DATABASE POLICY — schema work is allowed, and these rules are absolute:
1. Schema changes go into NEW files directly in database/migrations, named
   YYYY_MM_DD_HHMMSS_<what>.rs. The timestamp is the current UTC time and later than every
   existing migration. Never edit, rename or delete an existing migration.
2. Each file defines one `pub async fn migrate(tx: &mut Transaction<'_>) -> laravel::Result<()>`.
   Migrations are forward-only: there is no down function. Undo a change with a new migration.
3. Use the schema builder (tx.schema().create/alter). No raw DDL.
4. Never call migrate:fresh or truncate tables from application code, seeders or tests.
5. Test and demo data comes from model factories and #[seeder] functions, never from INSERTs.
6. Keep the #[model] struct in sync with the schema: Option<T> for nullable columns, #[default]
   for columns with a database default.""",
        plan_standards="""\
- Name the artefacts explicitly: migration, #[model] struct and factory, seeder,
  #[laravel::input] struct, handler module, response struct, route entry, and every mod.rs or
  src/lib.rs that must declare a new module.
- For API work, state which `/api` routes are added or changed and their JSON shape.""",
        standards="""\
LARAVEL BACKEND (Laravel for Rust 0.7, a beta framework):
- This is not the Laravel you know: never guess an API from memory, from Axum or from another Rust
  framework. Use only what the Reference Documentation, the retrieved snippets and the quoted
  repository files show.
- Routes: src/routes/api.rs (served under /api) through `route.get("/posts", posts::index)`; protect
  with `.middleware(Authenticate)`. This API renders no pages: no Inertia, no views.
- Handlers: async functions in src/http/handlers/<resource>.rs named index, show, store, update,
  destroy; `use laravel::prelude::*;`; return `laravel::Result<Json<T>>`. Valid<T> is the last argument.
- Input: `#[laravel::input(fills = Model)]` with `#[validate(...)]` rules, and one of anyone,
  authenticated or authorize(...) on the struct. Query strings: `#[laravel::query]` with Query<T>.
- Responses: a dedicated Serialize struct; never expose password or token columns.
- Models: #[model] in src/models/<model>.rs together with its enums, policy and factory; re-export it
  from src/models/mod.rs. Write with create!/update!; eager-load relations with .with(...).
- Declare every new module (mod.rs, src/lib.rs): an undeclared file is silently never compiled.
- Read the time with laravel::now(); bind every value in raw queries.
- Code must pass `cargo clippy --all-targets -- -D warnings`; cargo fmt runs automatically.
- Do not create or modify build.rs, src/testing.rs, .cargo/, or Cargo.toml beyond adding a crate you
  need. Never edit Cargo.lock.""",
        seeder_removal="""\
SEEDER REMOVAL — only when the issue explicitly asks to remove an existing seeder:
- DELETE its file, its mod/pub use lines in database/seeders/mod.rs and its call in the database
  seeder, preserving unrelated seeding.
- Replace its tests with one that runs app.seed(seeders::database) and asserts the affected table
  stays empty while other seed data remains.""",
        testing="""\
- `cargo fmt`, `cargo clippy --all-targets -- -D warnings` and `cargo test` run whenever the change
  creates, modifies or deletes backend files, so every Rust change ships a test in tests/<feature>.rs:
  `use laravel::testing::prelude::*;`, `#[laravel::test] async fn name(app: Application)`, requests
  through app.get/post(...).json(...).acting_as(&user), then assert_* on the response and database.
- Each test runs against its own migrated PostgreSQL copy: never hard-code IDs or clean tables.
- No OpenAPI layer runs for this backend.""",
        documentation="",
        # Every backticked form was compiled and run in the sandbox image: redo that when RUST_RELEASE changes.
        core_apis="""\
CORE APIS (compiled against this framework version; Post stands for your model):
- Imports the preludes lack: `use laravel::model::{create, update};` (models: `BelongsTo` too), `use laravel::time::Timestamp;`,
  `use laravel::http::{Created, NoContent};`.
- Read: `Post::all().await?`, `Post::query().filter(Post::title.eq("a")).order_by(Post::created_at.desc()).order_by(Post::id).get().await?`
  (ascending is the default; get() returns every row), `Post::query().order_by(Post::id).first().await?` (Option),
  `Post::query().order_by(Post::id).paginate(15).await?`, `Post::find(id).await?` (Option),
  `Post::find_or_fail(id).await?` (404). A handler argument `post: Post` binds /posts/{post}.
- Handler: `pub async fn store(Authenticated(user): Authenticated<User>, Valid(input): Valid<StorePost>) -> laravel::Result<Created<PostResource>>`
  gives the signed-in user and the input. Unwrap it as shown: a `Valid<StorePost>` itself fills nothing.
- Guests get 401 only with `auth.tokens();` after auth.session in src/app.rs and a migration file holding just
  `laravel::auth::tokens_table!();`. Add both when missing, else guests get 500.
- Write: `create!(Post { user_id: user.id, ..input }).await?`, `update!(post { ..input }).await?` (`mut post: Post`) with a `fills = Post`
  input; by field `create!(Post { user_id: user.id, title: "a", body: "b" }).await?`, `update!(post { title: "c" }).await?`; `post.delete().await?`.
- Time: laravel::now() is a ZonedDateTime (not Copy); `let at: Timestamp = laravel::now().timestamp();` is Copy.
  create!/update! take laravel::now() directly. A stored value loses nanoseconds: never compare it with `at` for equality.
- Status: `Ok(Created(post.into()))` is 201 JSON, `Ok(NoContent)` 204; refuse with `Err(laravel::abort(403))`.
- Foreign key: the model also declares `#[belongs_to] pub user: BelongsTo<User>`; its factory definition then creates the parent through that
  field, never through user_id: `create!(Post { user: User::factory(), title: fake.sentence(), body: "b" })`.
- Factories return a Result; tests unwrap it: `let post = create!(Post::factory() { title: "a", user: &user }).await.unwrap();`,
  `let posts = Post::factory().count(3).create().await.unwrap();` (Vec).
- Tests: `app.get(format!("/api/posts/{}", post.id)).await` (no & before format!: clippy), then `.assert_ok()`, `.assert_created()`,
  `.assert_no_content()`, `.assert_unauthorized()`, `.assert_forbidden()`, `.assert_not_found()`,
  `.assert_unprocessable().assert_invalid(&["title"])` (422 with an error for each named field),
  `.assert_json_path("data.0.title", "a")`, `.assert_json_count_at("data", 4)`, `.assert_json_missing_path("password")`.
- Test database: `app.assert_database_has("posts", json!({ "title": "a" })).await`, `assert_database_missing` (same arguments),
  `app.assert_database_count("posts", 3).await`, `app.assert_database_empty("posts").await`.""",
    ),
}

# Applied in order to every shared string of a Rust backend's prompts; longer phrases come first.
_RUST_WORDS = (
    ("Laravel 13", "Laravel for Rust 0.7"),
    ("PHPUnit for PHP", "cargo test for Rust"),
    ("no PHP code and no PHPUnit test", "no Rust code and no cargo test"),
    ("no PHPUnit test and no PHP class", "no Rust code and no cargo test"),
    ("PHPUnit (Feature/Unit) → OpenAPI", "cargo test"),
    ("(PHPUnit; OpenAPI for changed /api routes)", "(cargo test)"),
    ("PHPUnit / OpenAPI", "cargo test"),
    ("a PHPUnit Feature or Unit test", "a cargo test in tests/<feature>.rs"),
    ("PHPUnit test cases (Feature/Unit)", "cargo test cases"),
    (", and the /api\n  routes the OpenAPI gate must find documented", ""),
    ("controller, FormRequest, API\n  Resource, service, routes/api.php entry or PHPUnit test",
     "handler, input struct, response\n  struct, service, src/routes/api.rs entry or cargo test"),
    ("API Resources", "response structs"),
    ("controllers, resources", "handlers, resources"),
    ("Feature test", "feature test"),
    ("PHPUnit", "cargo test"),
)


def _bp() -> _BackendPrompts:
    """The prompt blocks of the active backend preset."""
    return _BACKEND_PROMPTS[backend_preset.current().key]


def _backend_text(text: str) -> str:
    """Nesti's own shared prompt *text* in the active backend's words; never issue, plugin or repository text."""
    if backend_preset.current().key == "rust":
        for php, rust in _RUST_WORDS:
            text = text.replace(php, rust)
    return text


def _utc_today() -> str:
    """Today's UTC date, YYYY-MM-DD."""
    return datetime.now(timezone.utc).date().isoformat()


def _today_line(scope: str) -> str:
    """The date a Rust migration's file name needs; "" for PHP and the frontend scope.

    User prompt only, after CACHE_BREAK: the cached prompt prefixes stay the same from day to day.
    """
    if scope == "frontend" or backend_preset.current().key != "rust":
        return ""
    return f"\nToday is {_utc_today()} (UTC)."


# ── System prompt composition ──────────────────────────────────────────────────

def _normalise_scope(scope: str) -> str:
    """An unknown scope gets the fullstack prompt: narrowing must be earned."""
    return scope if scope in SCOPES else "fullstack"


def _task_scope_block(scope: str, documentation: str) -> str:
    """The TASK SCOPE block both system prompts carry before their output format."""
    lines = [
        f"TASK SCOPE: {_SCOPE_SUMMARY.get(scope) or _fp().scope_summary_fullstack}",
    ]
    boundary = _fp().scope_boundary_backend if scope == "backend" else _backend_text(_SCOPE_BOUNDARY[scope])
    if boundary:
        lines.append(boundary)
    if documentation:
        lines.append(
            f'- The issue asks for documentation ("{documentation}"): change only the documentation '
            "it names,\n  only as far as it asks."
        )
    else:
        lines.append(_DOCUMENTATION_OUT_OF_SCOPE)
    if scope != "frontend" and _bp().documentation:
        lines.append(_bp().documentation)
    return "\n".join(lines)


def _layout_block(layout: dict, spa_versions: dict) -> str:
    """The REPOSITORY LAYOUT block."""
    backend, frontend = layout["backend"], layout.get("frontend")
    if backend_preset.current().key == "rust":
        text = (
            "REPOSITORY LAYOUT (strict): The Laravel API lives in the repository root: Rust paths keep "
            "their plain form (src/…, database/…, tests/…). "
        ) if backend == "." else (
            f"REPOSITORY LAYOUT (strict): The Laravel API lives in {backend}/; every backend path in "
            "these instructions (src/…, database/…, tests/…) is relative to it — write "
            f"FILE paths as {backend}/src/…. "
        )
    elif backend == ".":
        text = (
            "REPOSITORY LAYOUT (strict): The Laravel API lives in the repository root: PHP paths keep "
            "their plain Laravel form (app/…, routes/…, tests/…). "
        )
    else:
        text = (
            f"REPOSITORY LAYOUT (strict): The Laravel API lives in {backend}/; every backend path in "
            "these instructions (app/…, routes/…, database/…, tests/…) is relative to it — write "
            f"FILE paths as {backend}/app/…. "
        )
    words = _fp().layout_words
    if not frontend:
        return text + words["no_spa"]
    if backend == ".":
        text += words["root_spa"].format(frontend=frontend)
    else:
        text += words["separate_spa"].format(frontend=frontend, backend=backend)
    if spa_versions:
        text += (
            " Installed SPA dependencies: "
            + ", ".join(f"{name} {constraint}" for name, constraint in spa_versions.items())
            + " — use the APIs of these installed majors."
        )
    return text


def _architecture_block(domain: dict) -> str:
    """The BACKEND ARCHITECTURE block for a domain-split backend (paths backend-relative)."""
    root, selected = domain["root"], domain["selected"]
    listed = "" if selected else f" ({', '.join(domain['names'])})"
    text = (
        f"BACKEND ARCHITECTURE (strict): The backend splits its code into domains under app/{root}/"
        f"{listed}; each domain keeps its own layers ({', '.join(domain['layers'])}) "
        f"under the namespace App\\{root}\\<Domain>\\. New feature classes (controllers, requests, "
        "resources, models, repositories, services) go into the owning domain, not into Laravel's "
        "default app/Http/Controllers, app/Http/Requests, app/Http/Resources or app/Models folders "
        "named under LARAVEL BACKEND; existing shared classes stay where they are."
    )
    if not selected:
        return text + (" Put the change into the domain that owns the feature and mirror that "
                       "domain's existing files.")
    names = ", ".join(selected)
    text += (
        f" This issue belongs to the {names} domain{'s' if len(selected) > 1 else ''}: put every new or "
        "changed backend class under " + " or ".join(
            f"app/{root}/{name}/<Layer>/ (namespace App\\{root}\\{name}\\<Layer>)" for name in selected)
    )
    if domain["route_files"]:
        text += f" and register its routes in {', '.join(domain['route_files'])}"
    return text + (
        f". Mirror the structure, naming, base classes and wiring of the {names} files quoted under "
        "Existing Repository State; migrations, factories, seeders and tests stay where the project "
        "keeps them."
    )


_PLUGIN_SKILLS_HEADER = """\
PLUGIN SKILLS ({phase} phase) — instructions from skill packages the operator installed and enabled,
quoted unmodified below. They shape how you work inside Nesti's contract and never override it:
the required plan format and its SCOPE line, FILE/DELETE-only code output, the database and
migration rules, the test gates and TASK SCOPE take precedence over anything a skill says.
You cannot ask the user questions here: record open points under the plan's Constraints; Nesti
itself asks on the issue when it needs an answer. You run no commands and no tests: never claim
to have run, executed or passed a test."""


def _plugin_skills_block(plugin_skills: "list[dict] | None", phase: str) -> str:
    """The bound plugin skills of *phase* in snapshot order, each text verbatim; "" when none."""
    bound = [skill for skill in plugin_skills or () if phase in skill["phases"]]
    if not bound:
        return ""
    parts = [_PLUGIN_SKILLS_HEADER.format(phase=phase)]
    for skill in bound:
        arguments = ", ".join(f"{key}={value}" for key, value in sorted(skill["arguments"].items()))
        parts.append(
            f"### {skill['package']}/{skill['skill']} — revision {skill['revision']} (ref {skill['ref']}); "
            f"arguments: {arguments or 'none'}\n{skill['text']}"
        )
    return "\n\n".join(parts)


def _planning_system_prompt(
    scope: str, documentation: str, layout: dict, domain: dict | None = None,
    plugin_skills: "list[dict] | None" = None,
) -> str:
    """The planning system prompt for *scope* (already normalised)."""
    standards = [_PLAN_COMMON_STANDARDS]
    if scope != "frontend":
        standards += [_bp().plan_standards, _bp().seeder_removal]
    if scope != "backend" and layout.get("frontend"):
        standards.append(_fp().plan_spa_standards)
    standards.append(_backend_text(_PLAN_TEST_STANDARDS[scope]))

    sections = []
    if scope != "frontend":
        sections.append(_bp().database_policy)
    sections += [
        _backend_text({**_PLANNING_ROLE, **_fp().planning_role}[scope]),
        "Your task in this phase is a concise IMPLEMENTATION PLAN — no code yet.",
    ]
    sections.append(_layout_block(layout, layout.get("spa_versions") or {}))
    sections.append("PLANNING STANDARDS:\n" + "\n".join(standards))
    if layout.get("domain_repositories") and scope != "frontend":
        sections.append(_DOMAIN_REPOSITORIES_STANDARDS)
    plugins = _plugin_skills_block(plugin_skills, "plan")
    if plugins:
        sections.append(plugins)
    # Issue-specific blocks last: everything above is one prefix shared across calls and issues (prompt cache).
    sections.append(_task_scope_block(scope, documentation))
    if domain and scope != "frontend":
        sections.append(_architecture_block(domain))
    sections.append(_PLANNING_OUTPUT_FORMAT)
    return "\n\n".join(sections)


def _coding_system_prompt(
    scope: str, documentation: str, layout: dict, domain: dict | None = None,
    plugin_skills: "list[dict] | None" = None,
) -> str:
    """The coding system prompt for *scope* (already normalised)."""
    spa = bool(layout.get("frontend"))
    testing = ["TESTING (layers follow the files you create, modify or delete):"]
    if scope != "frontend":
        testing.append(_bp().testing)
    if scope != "backend" and spa:
        testing += [_backend_text(_TEST_SPA_LAYERS), _TEST_LOCATORS]
    testing.append(_backend_text({**_TEST_SCOPE_NOTE, **_fp().test_scope_note}[scope]))

    sections = []
    if scope != "frontend":
        sections.append(_bp().database_policy)
    sections.append(_backend_text({**_CODING_ROLE, **_fp().coding_role}[scope]))
    sections.append(_layout_block(layout, layout.get("spa_versions") or {}))
    sections.append(_CODING_STANDARDS)
    if scope != "frontend":
        sections += [text for text in (_bp().standards, _bp().core_apis, _bp().seeder_removal) if text]
        if layout.get("domain_repositories"):
            sections.append(_DOMAIN_REPOSITORIES_STANDARDS)
    if scope != "backend" and spa:
        sections.append(_fp().spa_standards)
    sections.append("\n".join(testing))
    plugins = _plugin_skills_block(plugin_skills, "code")
    if plugins:
        sections.append(plugins)
    # Issue-specific blocks last: everything above is one prefix shared across calls and issues (prompt cache).
    sections.append(_task_scope_block(scope, documentation))
    if domain and scope != "frontend":
        sections.append(_architecture_block(domain))
    sections.append(_CODE_OUTPUT_FORMAT)
    return "\n\n".join(sections)


# ── Budget helper ──────────────────────────────────────────────────────────────

def _get_code_skill_budget() -> int:
    """
    Return the skill character budget for the coding phase.

    Evaluated at call time — not at import time — so that python-dotenv loading
    order never results in a stale zero value.  Governs only the issue-URL
    skills; the vendored reference corpus is injected unconditionally.
    """
    include = os.environ.get("INCLUDE_SKILLS_IN_CODE_PROMPT", "0").strip()
    return _CODE_SKILL_CHAR_BUDGET_WHEN_ENABLED if include == "1" else 0


def format_catalog_for_prompt(
    skills: "list[Skill] | None", phase: str, scope: str
) -> str:
    """
    Render the vendored Laravel/frontend-preset reference corpus as a prompt section.

    Use the same phase budget for retrieval deduplication and prompt rendering.
    Returns empty when no catalog skills fit. Unknown phases are caller errors.
    """
    backend = backend_preset.current()
    char_budget = {"plan": _CATALOG_PLAN_BUDGET, "code": _CATALOG_CODE_BUDGET}[phase] + backend.extra_catalog_chars
    if not skills:
        return ""
    formatted = format_skills_for_prompt(skills, char_budget=char_budget)
    if not formatted:
        return ""
    display = frontend_preset.current().display
    frameworks = {
        "backend": backend.display,
        "frontend": display,
    }.get(scope, f"{backend.display} / {display}")
    return f"\n## Reference Documentation ({frameworks})\n{formatted}\n"


def chunk_body(chunk: dict) -> str:
    """A retrieved chunk's passage, without the context line the indexer prepends."""
    text = chunk.get("text", "") or ""
    prefix = f"# {chunk.get('doc_title', '')}\n## {chunk.get('heading', '')}\n\n"
    return (text[len(prefix):] if text.startswith(prefix) else text).strip()


def drop_injected_chunks(chunks: "list[dict] | None", injected_text: str) -> list[dict]:
    """
    Keep only the chunks whose passage is NOT already verbatim in *injected_text*.

    *injected_text* is the keyword-catalog documentation of the same prompt.
    De-duplicating on content rather than on the document URL is deliberate:
    the catalog injects a document only up to its 7 000-char cap (and the
    prompt budget may cut it further), so a URL match would also discard the
    passages past the cap — the content the vector index exists to reach.
    """
    if not chunks:
        return []
    if not injected_text:
        return list(chunks)
    return [chunk for chunk in chunks if chunk_body(chunk) not in injected_text]


def _format_retrieved_section(
    chunks: "list[dict] | None",
    char_budget: int,
    exclude_text: str = "",
    metrics: dict | None = None,
) -> str:
    """
    Render chunks in coherent rerank order, otherwise best dense score first.

    A chunk whose passage already appears verbatim in ``exclude_text`` — the
    rendered catalog section of the same prompt — is dropped before any budget
    is spent.  A chunk that does not fit the remaining budget is skipped, never
    truncated.  Returns ``""`` when nothing fits.
    """
    if metrics is not None:
        metrics.update(rag_selected=len(chunks or []), rag_rendered=0)
    if not chunks:
        return ""
    model = chunks[0].get("rerank_model")
    try:
        reranked = isinstance(model, str) and bool(model.strip()) and all(
            c.get("rerank_model") == model
            and isinstance(c.get("rerank_score"), (int, float))
            and not isinstance(c["rerank_score"], bool)
            and math.isfinite(c["rerank_score"])
            for c in chunks
        )
    except OverflowError:
        reranked = False
    eligible = drop_injected_chunks(chunks, exclude_text)
    if not reranked:
        eligible = sorted(eligible, key=lambda c: c.get("score", 0.0), reverse=True)
    blocks: list[str] = []
    used = 0
    for chunk in eligible:
        url = chunk.get("doc_url", "")
        title = chunk.get("doc_title", "")
        heading = chunk.get("heading", "")
        body = chunk_body(chunk)
        if not body:
            continue
        block = f"### {title} — {heading}\nSource: {url}\n{body}\n"
        if used + len(block) > char_budget:
            continue
        blocks.append(block)
        used += len(block)
    if metrics is not None:
        metrics["rag_rendered"] = len(blocks)
    if not blocks:
        return ""
    return (
        "\n## Retrieved Reference Snippets (semantic search over the vendored corpus)\n"
        + "\n".join(blocks)
    )


def _format_solutions_section(solutions: "list[dict] | None", char_budget: int) -> str:
    """
    Render similar, already-merged issues and the plans that solved them.

    A plan longer than the remaining budget is cut on a line boundary when at
    least ``_MIN_SOLUTION_PLAN_CHARS`` of it survive, otherwise skipped: the
    head of a plan (objective, schema, files) is the reusable part.
    """
    if not solutions:
        return ""
    blocks: list[str] = []
    used = 0
    for solution in solutions:
        header = (
            f"### Issue #{solution.get('issue_id', '?')}: {solution.get('subject', '')}  "
            f"(similarity {solution.get('similarity', 0)}, {forge.term('mr')} {solution.get('mr_url', '')})\n"
        )
        plan = (solution.get("plan") or "").strip()
        if not plan:
            continue
        room = char_budget - used - len(header) - 1
        if len(plan) > room:
            room -= len(_PLAN_TRUNCATION_MARKER)
            if room < _MIN_SOLUTION_PLAN_CHARS:
                continue
            cut = plan.rfind("\n", 0, room)
            plan = plan[:cut if cut > 0 else room].rstrip() + _PLAN_TRUNCATION_MARKER
        block = f"{header}{plan}\n"
        blocks.append(block)
        used += len(block)
    if not blocks:
        return ""
    return (
        "\n## Past Nesti Experience (similar issues already merged)\n"
        "These are for reference only — the task below is authoritative. Reuse the\n"
        "approach where it fits; do not copy file paths or names that this issue does\n"
        "not ask for.\n"
        + "\n".join(blocks)
    )


def _format_episodes_section(episodes: "list[dict] | None", char_budget: int) -> str:
    """
    Render older failed attempts of this issue (episodic memory).

    An episode that does not fit the remaining budget is skipped, not cut.
    """
    if not episodes:
        return ""
    blocks: list[str] = []
    used = 0
    for episode in episodes:
        summary = (episode.get("summary") or "").strip()
        if not summary:
            continue
        block = (
            f"### Attempt {episode.get('attempt', '?')} — {episode.get('layer', '')} "
            f"(similarity {episode.get('similarity', 0)})\n{summary}\n"
        )
        if used + len(block) > char_budget:
            continue
        blocks.append(block)
        used += len(block)
    if not blocks:
        return ""
    return "\n## Earlier Failed Attempts on This Issue\n" + "\n".join(blocks)


def _facts_section(app_facts: str, scope: str) -> str:
    """The Laravel Boost facts section; empty for the frontend scope or without facts."""
    if not app_facts or scope == "frontend":
        return ""
    return f"\n## Application Facts (Laravel Boost, repository HEAD before this change)\n{app_facts.strip()}\n"


def _auth_section(auth_profile: str) -> str:
    """The backend's own authentication (auth_profile.prompt_block); empty for a standard backend."""
    if not auth_profile:
        return ""
    return f"\n## Backend Authentication (repository HEAD before this change)\n{auth_profile.strip()}\n"


def _followup_section(followups: "list[str] | None", open_mr_url: str) -> str:
    """The issue's follow-up comments (node_setup) and, on a revision run, the open MR/PR the branch carries."""
    if not followups and not open_mr_url:
        return ""
    lines = ["", "### Follow-up comments"]
    if open_mr_url:
        lines.append(
            f"The working branch is the open {forge.term('mr')} {open_mr_url}, which already implements the "
            "description. Change only what the comments below ask, on top of the files as they are now; "
            "keep everything else."
            if followups else
            f"The working branch is the open {forge.term('mr')} {open_mr_url}, which already implements the "
            "description, and no comment asks for a change: complete only what the description still lacks."
        )
    else:
        lines.append("Posted after Nesti's last attempt; where they differ from the description, the comments win.")
    lines += [f"Comment {number}:\n{body}" for number, body in enumerate(followups or [], start=1)]
    return "\n\n".join(lines) + "\n"


# ── Public builder functions ───────────────────────────────────────────────────

def build_plan_prompt(
    issue: dict,
    skills: "list[Skill] | None" = None,
    catalog_skills: "list[Skill] | None" = None,
    repo_context: str = "",
    retrieved_chunks: "list[dict] | None" = None,
    past_solutions: "list[dict] | None" = None,
    scope: str = "fullstack",
    scope_evidence: str = "",
    metrics: dict | None = None,
    *,
    layout: dict,
    domain: dict | None = None,
    app_facts: str = "",
    auth_profile: str = "",
    plugin_skills: "list[dict] | None" = None,
    followups: "list[str] | None" = None,
    open_mr_url: str = "",
) -> tuple[str, str]:
    """
    Return (system_prompt, user_prompt) for the planning phase.

    Parameters
    ----------
    issue:
        GitLab issue dict (must contain 'id', 'subject', 'description').
    skills:
        Issue-URL Skill objects loaded by skill_loader; injected within
        _PLAN_SKILL_CHAR_BUDGET.  Planning uses DeepSeek which has a large
        context, so be generous.
    catalog_skills:
        Vendored Laravel/PrimeVue reference Skill objects; injected within
        _CATALOG_PLAN_BUDGET before the issue-URL skills.
    repo_context:
        Inventory of what the cloned repository already contains (migrations,
        models, controllers, resources, requests, route files, Vue
        components).  Without it the model cannot tell a greenfield repo from
        one that already has the feature's foundations, and re-creates them —
        a second `create_<table>_table` migration then fails the PHP layer
        with "table already exists" on every attempt.
    retrieved_chunks:
        Qdrant chunks of the vendored corpus; injected within
        _QDRANT_PLAN_BUDGET, minus passages the catalog section already holds.
    past_solutions:
        Similar merged issues from the Redis solution cache;
        injected within _SOLUTION_PLAN_BUDGET above the reference docs,
        because they are about this project and the docs are generic.
    scope:
        "backend" | "frontend" | "fullstack" from issue_scope.classify_issue;
        composes the system prompt and the plan structure.  Anything else is
        treated as "fullstack".
    scope_evidence:
        Why the issue text got that scope (ScopeDecision.evidence()); shown to
        the planner, which confirms or corrects the scope on line 1 of its plan.
    metrics:
        Optional output dict of section character counts and selected/rendered RAG counts.
    app_facts:
        Laravel Boost facts (versions, packages, database schema summary) of the
        backend at the cloned HEAD; rendered only outside the frontend scope.
    auth_profile:
        auth_profile.prompt_block of the backend's authentication; empty for a
        standard backend, rendered in every scope otherwise.
    plugin_skills:
        node_plan's snapshot of the enabled plugin skill bindings
        (graph.tools.tool_plugin_skills); the plan-phase ones enter the system
        prompt verbatim before TASK SCOPE.
    followups / open_mr_url:
        Trusted comments since Nesti's last MR/PR (or failure) and the open MR/PR
        a revision run works on; rendered under the description.
    """
    issue_id = issue.get("id", "?")
    subject = (issue.get("subject", "") or "").strip()
    description = (issue.get("description", "") or "").strip()
    scope = _normalise_scope(scope)

    repo_section = ""
    if repo_context:
        repo_section = (
            f"\n## Existing Repository State\n"
            f"{repo_context.strip()}\n"
        )

    catalog_section = format_catalog_for_prompt(catalog_skills, "plan", scope)
    solutions_section = _format_solutions_section(past_solutions, _SOLUTION_PLAN_BUDGET)
    retrieved_section = _format_retrieved_section(
        retrieved_chunks, _QDRANT_PLAN_BUDGET, exclude_text=catalog_section, metrics=metrics
    )

    skills_section = ""
    if skills:
        formatted = format_skills_for_prompt(skills, char_budget=_PLAN_SKILL_CHAR_BUDGET)
        if formatted:
            skills_section = f"\n## Skill Documentation\n{formatted}\n"

    structure = "\n".join(
        f"{number}. {_backend_text(item) or _fp().plan_files_item}"
        for number, item in enumerate(_PLAN_STRUCTURE[scope], start=1)
    )
    scope_note = f"Task scope: {scope}" + (f" ({scope_evidence})" if scope_evidence else "") + "."

    sections = {
        "task": f"""\
## Task
GitLab Issue #{issue_id}: {subject}

### Description
{description or "(no description provided)"}
{_followup_section(followups, open_mr_url)}""",
        "repo": repo_section,
        "facts": _facts_section(app_facts, scope),
        "auth": _auth_section(auth_profile),
        "solutions": solutions_section,
        "catalog": catalog_section,
        "rag": retrieved_section,
        "skills": skills_section,
        "instructions": f"""
## Required Plan Structure
{scope_note}
Line 1 of the plan, alone: {_SCOPE_DECLARATION[scope]}.
Then a numbered implementation plan covering:
{structure}
{_today_line(scope)}
Write the plan now. No code, no preamble.\
""",
    }
    user_prompt = "".join(sections.values())
    system_prompt = _planning_system_prompt(
        scope, documentation_request(subject, "\n\n".join([description, *(followups or [])])),
        layout, domain, plugin_skills,
    )
    if metrics is not None:
        metrics.update({f"{name}_chars": len(text) for name, text in sections.items()})
        metrics.update(system_chars=len(system_prompt), user_chars=len(user_prompt))
    return system_prompt, user_prompt


def build_code_prompt(
    issue: dict,
    plan: str,
    skills: "list[Skill] | None" = None,
    catalog_skills: "list[Skill] | None" = None,
    repo_context: str = "",
    retrieved_chunks: "list[dict] | None" = None,
    recalled_failures: "list[dict] | None" = None,
    scope: str = "fullstack",
    metrics: dict | None = None,
    *,
    layout: dict,
    domain: dict | None = None,
    app_facts: str = "",
    auth_profile: str = "",
    plugin_skills: "list[dict] | None" = None,
    followups: "list[str] | None" = None,
    open_mr_url: str = "",
) -> tuple[str, str]:
    """
    Return (system_prompt, user_prompt) for the code-generation phase.

    Parameters
    ----------
    issue:
        GitLab issue dict.
    plan:
        The approved implementation plan produced in the planning phase.
    skills:
        Issue-URL Skill objects.  Injected only when INCLUDE_SKILLS_IN_CODE_PROMPT=1
        (resolved at call time) to protect Qwen's 8 192-token context window.
    catalog_skills:
        Vendored Laravel/PrimeVue reference Skill objects.  Injected within
        _CATALOG_CODE_BUDGET on EVERY coding attempt, regardless of
        INCLUDE_SKILLS_IN_CODE_PROMPT — the coder always needs the framework docs.
    repo_context:
        Inventory of what the cloned repository already contains.  See
        build_plan_prompt; the coding phase needs it most, because it is the
        phase that would otherwise emit a duplicate migration.
    retrieved_chunks:
        Qdrant chunks of the vendored corpus; injected within
        _QDRANT_CODE_BUDGET, minus passages the catalog section already holds.
    recalled_failures:
        Older failed attempts of this issue from episodic memory;
        injected within _EPISODE_CODE_BUDGET, last before the instructions,
        where the model is told to correct itself.
    scope:
        The scope of the approved plan (node_plan) — widened by
        node_on_layer_failure when a layer outside it went red.  Composes the
        system prompt and the instructions; anything else means "fullstack".
    metrics:
        Optional output dict of section character counts and selected/rendered RAG counts.
    app_facts:
        Laravel Boost facts (versions, packages, database schema summary) of the
        backend at the cloned HEAD; rendered only outside the frontend scope.
    auth_profile:
        The same authentication block as the plan prompt, on every attempt.
    plugin_skills:
        The plan-time snapshot of the enabled plugin skill bindings, the same on
        every attempt; the code-phase ones enter the system prompt verbatim
        before TASK SCOPE.
    followups / open_mr_url:
        The same follow-up section as the plan prompt, on every attempt.
    """
    issue_id = issue.get("id", "?")
    subject = (issue.get("subject", "") or "").strip()
    description = (issue.get("description", "") or "").strip()
    scope = _normalise_scope(scope)

    repo_section = ""
    if repo_context:
        repo_section = (
            f"\n## Existing Repository State\n"
            f"{repo_context.strip()}\n"
        )

    catalog_section = format_catalog_for_prompt(catalog_skills, "code", scope)
    retrieved_section = _format_retrieved_section(
        retrieved_chunks, _QDRANT_CODE_BUDGET, exclude_text=catalog_section, metrics=metrics
    )
    episodes_section = _format_episodes_section(recalled_failures, _EPISODE_CODE_BUDGET)

    skills_section = ""
    code_budget = _get_code_skill_budget()
    if skills and code_budget > 0:
        formatted = format_skills_for_prompt(skills, char_budget=code_budget)
        if formatted:
            skills_section = f"\n## Skill Documentation\n{formatted}\n"

    # Attempt-stable sections first, up to CACHE_BREAK; repo (re-read with the previous attempt's
    # files), episodes and node_code's change set/failure follow it.
    sections = {
        "task": f"""\
## Task
GitLab Issue #{issue_id}: {subject}

### Description
{description or "(no description provided)"}
{_followup_section(followups, open_mr_url)}""",
        "plan": f"\n## Approved Implementation Plan\n{plan.strip()}\n",
        "catalog": catalog_section,
        "rag": retrieved_section,
        "skills": skills_section,
        "facts": _facts_section(app_facts, scope),
        "auth": _auth_section(auth_profile),
        "cache_break": CACHE_BREAK,
        "repo": repo_section,
        "episodes": episodes_section,
        "instructions": f"""
## Instructions
Implement the approved plan above:
- Produce every code and test file the plan lists using FILE or EDIT blocks, and every physical
  removal using DELETE directives. A file outside TASK SCOPE stays out even when the plan lists it.
- Files must be complete and immediately deployable.
{_fp().code_test_fullstack if scope == "fullstack" else _backend_text(_CODE_TEST_INSTRUCTIONS[scope])}
{_backend_text(_CODE_REPOSITORY_RULE[scope])}{_today_line(scope)}\
""",
    }
    user_prompt = "".join(sections.values())
    system_prompt = _coding_system_prompt(
        scope, documentation_request(subject, "\n\n".join([description, *(followups or [])])),
        layout, domain, plugin_skills,
    )
    if metrics is not None:
        metrics.update({f"{name}_chars": len(text) for name, text in sections.items()})
        metrics.update(system_chars=len(system_prompt), user_chars=len(user_prompt))
    return system_prompt, user_prompt
