# Issue Writing Guideline

This document explains how to write GitLab or GitHub issues for Nesti and how
the orchestrator interprets them.

---

## Table of Contents

1. [Language Rule](#language-rule)
2. [The Label Workflow](#the-label-workflow)
3. [Issue Structure](#issue-structure)
4. [What to Name in Requirements](#what-to-name-in-requirements)
5. [API Work and the OpenAPI Gate](#api-work-and-the-openapi-gate)
6. [Frontend Work (PrimeVue 5)](#frontend-work-primevue-5)
7. [Acceptance Criteria per Layer](#acceptance-criteria-per-layer)
8. [Skill URLs and the Vendored Corpus](#skill-urls-and-the-vendored-corpus)
9. [Context Budgets](#context-budgets)
10. [New Repo vs. Existing Repo](#new-repo-vs-existing-repo)
11. [Example Issues](#example-issues)
12. [Common Mistakes](#common-mistakes)
13. [How Retries Work](#how-retries-work)

---

## Language Rule

**All issue titles and descriptions must be written in English.** The system
will still function otherwise, but output quality drops significantly.

The LLM providers behind the orchestrator produce far more consistent and
higher-quality results with English prompts. Code identifiers, file paths, and
API terminology are already English — keeping the issue in the same language
removes an unnecessary translation layer.

---

## The Label Workflow

Nesti uses GitLab Issues or GitHub Issues (`NESTI_FORGE`) for task intake.
Intake is **opt-in by label** — an unlabelled issue is treated as human
discussion and never touched.

### How it works

1. **Opt in.** Add the label configured by `GITLAB_ISSUE_LABEL` (GitHub:
   `NESTI_GITHUB_ISSUE_LABEL`; default: `nesti`) to your issue. Without this
   label Nesti will never see the issue.
2. **Pickup.** The orchestrator polls the project and processes **one issue at
   a time, oldest `iid` first**, among issues that are open, carry the opt-in
   label, and do **not** carry the lock label. The issue text is captured at
   pickup; edits made after this point are invisible to the running job.
3. **Lock.** Nesti adds the scoped label `nesti::in-progress`. This is Nesti's
   lock — do not add or remove it by hand while a run is active. On GitLab,
   scoped labels (the `::` form) are mutually exclusive within their scope, so
   the lock is always single-valued.
4. **Success.** Nesti removes the lock label, posts a comment containing the
   Merge Request URL, and closes the issue. The MR body starts with the GitLab
   closing keyword `Closes #<iid>`, so the issue and MR are cross-linked
   automatically. On GitHub Nesti opens a Pull Request instead; its
   `Closes #<number>` links and auto-closes the issue only when the PR targets
   the repository's default branch, and Nesti closes the issue itself when the
   PR opens either way.
5. **Failure.** After all retries are exhausted (or after an unexpected crash),
   Nesti removes the lock label and posts a failure comment with the last test
   output. The issue returns to the pending pool. After failed coding
   attempts it is picked up again only once its title, its description or the
   target branch (a new commit) changes, so fix the issue text (or the
   acceptance criteria) first. A planning failure, exhausted coder providers
   or a crash are retried on the next poll.

### Issue numbers

Issue numbers throughout this guide and in Nesti's logs are the project-scoped
`iid` — the number you see in the GitLab UI (e.g. `#7`), not the global `id`.

### Summary table

| State | GitLab condition |
|-------|------------------|
| Pending | Open + has `nesti` label + does NOT have `nesti::in-progress` |
| In progress | Open + has `nesti::in-progress` |
| Done | Closed |

One issue produces at most one Merge Request. Unrelated features belong in
separate issues.

### On GitHub

- **Author trust.** Only issues whose author is an `OWNER`, `MEMBER` or
  `COLLABORATOR` of the repository are picked up; an opted-in issue from
  anyone else is skipped. To run an outside request, a maintainer re-opens it
  as a new issue under their own name. Organization members with private
  membership can appear to the bot as `CONTRIBUTOR` or `NONE`: make the
  membership public or add them as collaborators.
- **No scoped labels.** `nesti::in-progress` and `nesti::pause` are plain
  labels, not mutually exclusive. An issue carrying both is treated as
  paused.

---

## Issue Structure

### Title

The title must summarise the task in one sentence. Start with an action verb
(Add, Fix, Implement, Refactor, Remove).

The title becomes the branch slug (`feature/issue-<iid>-<slug>`) and the MR
title, so keep it concise and descriptive.

**Good examples:**
- `Add a paginated /api/tasks endpoint backed by a tasks table`
- `Fix pagination bug on the products listing page`
- `Show the task list with a PrimeVue DataTable component`

**Bad examples:**
- `notification` *(too vague)*
- `bug fix` *(which bug?)*
- `improve the site` *(not actionable)*

### Description

A short, unambiguous request is enough; no section headings are required.
For larger tasks, use **Context**, **Requirements** and **Acceptance Criteria**
to explain the current situation, the changes and the expected result.
Reference URLs are optional and may appear anywhere.

Scope is detected automatically unless you specify `Scope: backend`,
`Scope: frontend` or `Scope: fullstack` (case-insensitive).

---

## What to Name in Requirements

The pipeline is a **Laravel 13 + PrimeVue 5** architect. Name the Laravel
artefacts explicitly so the planner knows what to create or modify:

| Artefact | What to specify |
|----------|----------------|
| Migration | Table name, columns, types, indexes, defaults |
| Model | `$fillable`, `$casts`, relationships |
| Factory | Which model; Faker conventions if specific |
| Seeder | How many rows, any constraints |
| FormRequest | Validation rules (field, rule list) |
| Controller | Action methods, which routes they serve |
| API Resource | Fields exposed in the JSON response |
| Route entry | HTTP verb, URI, controller method |
| Vue page/component | Path under the SPA's `src/` (e.g. `frontend/src/components/`), and the router path of a new page |

**Database changes are normal work.** Migrations, model factories, and seeders
are expected. Nesti will **never** edit an existing migration — always ask for
a NEW one. Both `up()` and `down()` are required, and only the Schema
builder / Blueprint API may be used (no raw DDL — the test suite runs on
SQLite).

---

## API Work and the OpenAPI Gate

When your issue adds or changes `/api` routes, state which routes are
added/changed and what the OpenAPI document must contain afterwards.

The pipeline exports `openapi.json` via `php artisan scramble:export` and
compares it against `php artisan route:list --json`. **The attempt fails when
any `/api` route is missing from the document.** This means your requirements
should make the API shapes inferable by Scramble:

- **Typed FormRequest rules** for the request body/query parameters.
- **A JsonResource** for the response shape.
- **A one-line PHPDoc summary** above each controller method.

Scramble derives the OpenAPI spec from these three sources. Explicit
annotations are rarely needed.

**Do not** ask for a PHPUnit test that inspects the generated OpenAPI document.
The pipeline owns that check — `tests/Feature/OpenApiDocumentationTest.php`
already covers the wiring.

---

## Frontend Work (PrimeVue 5)

When your issue produces Vue.js code, name the **PrimeVue 5 component names**
instead of describing raw HTML:

| Purpose | PrimeVue 5 component |
|---------|---------------------|
| Tables | `DataTable` + `Column` |
| Text input | `InputText` |
| Dropdowns | `Select` |
| Date fields | `DatePicker` |
| Buttons | `Button` |
| Modals | `Dialog` / `ConfirmDialog` |
| Feedback | `Toast` / `Message` |
| File uploads | `FileUpload` |
| Navigation | `Menubar` / `Breadcrumb` / `Tabs` |
| Checkboxes | `Checkbox` |
| Numbers | `InputNumber` |
| Org charts | `OrganizationChart` |

### Renamed components from PrimeVue 3/4

The vendored skill catalog carries an alias map, so **old names still resolve
to the correct v5 documentation** — but prefer the v5 name in new issues:

| PrimeVue 3/4 name | PrimeVue 5 name | Notes |
|--------------------|-----------------|-------|
| `Dropdown` | `Select` | Both resolve to the Select doc |
| `Calendar` | `DatePicker` | Both resolve to the DatePicker doc |
| `OrgChart` | `OrganizationChart` | Import path: `primevue/organizationchart` |

### Test layers

Test layers follow the files the change touched, not the declared scope:

| The change touches | Layers that run |
|--------------------|-----------------|
| Backend folder only | PHPUnit → OpenAPI (if `/api` routes, controllers, resources or requests touched) |
| SPA folder only | Vitest → Playwright — PHPUnit skipped |
| Both folders | PHPUnit → OpenAPI (if API touched) → Vitest → Playwright |
| Neither folder (e.g. README only) | PHPUnit |

**Frontend-only issues are fully supported.** Not every website change has a
backend part. Do **not** add backend requirements to a purely visual or
client-side issue just to give PHPUnit something to run — that only widens the
change and makes failures harder to read.

### Documentation files

If `README.md`, `CHANGELOG.md` or anything under `docs/` should change, the
issue must say so and name the file. Otherwise Nesti leaves them untouched —
adding an endpoint is not such a request; the `/api` contract is documented by
Scramble from the code itself.

---

## Acceptance Criteria per Layer

Write acceptance criteria that map to the test layers the issue touches:

| Layer | What to assert | Example |
|-------|---------------|---------|
| **PHPUnit** | Feature/Unit: HTTP status, JSON shape, database state, validation errors | `GET /api/tasks` returns 200 with `data` and `meta.per_page = 10` |
| **OpenAPI** | Routes present in the generated document | Both routes appear in the generated OpenAPI document |
| **Vitest** | Props, emitted events, computed values, rendered text | The component accepts a `tasks` prop and emits `refresh` |
| **Playwright** | Observable user behaviour in the browser | Clicking "New task" opens the dialog |

### Layer-specific rules

- A **backend-only issue** needs no Vue file, no Vitest criteria, and no
  Playwright criteria.
- A **frontend-only issue** needs no PHPUnit criteria and must not be padded
  with invented backend requirements.
- Omit layers the task does not touch — the pipeline skips them automatically.

### Practical warnings

**E2E runs without the API.** Playwright builds the SPA and serves it with
`vite preview`; the Laravel API is not running and there is no database.
Specs sign in and answer every API request through the SPA's
`e2e/support/session.(js|ts)` helper (`signIn`, then `stubApi`, then
`page.goto`); Nesti creates that helper in the first change that needs it.
Name the rows a page should show so the spec can stub them; stub bodies
follow the backend's API Resources.

**Wire into the SPA.** Register a new page in the SPA's existing router (and
its layout menu when it has one) and call the API through its existing HTTP
client. A passing isolated component test does not prove the route renders it.

**Component-test DOM.** Component-test criteria should be about rendered text,
props, and events rather than PrimeVue's internal DOM structure. For example,
a `DataTable` with no rows still renders an empty-message row, so expecting
`findAll('tr')` to be empty fails — assert the empty message is shown instead.

---

## Skill URLs and the Vendored Corpus

### Vendored corpus (automatic)

Nesti ships a **vendored, offline skill corpus** containing 92 PrimeVue
component docs, 2 PrimeVue guide pages, and 24 Laravel topic docs (~3.2 MB,
committed). The correct documents are selected **automatically** from the
issue title and description text via alias and trigger matching — you do not
need to paste a URL for any component or topic in the corpus.

For example, mentioning "DataTable" in your issue automatically injects the
PrimeVue DataTable documentation. Mentioning "migration" injects the Laravel
migrations topic. This is deterministic and offline: no network request is
made for vendored content.

### When to paste a URL

Paste a URL only for documentation **outside** the vendored corpus — a
third-party package, an internal spec, or a project-specific convention
document. Any `http://` or `https://` URL found anywhere in the title or
description is fetched and injected.

**Tip:** Many modern libraries expose LLM-friendly documentation endpoints
under `/llms/` paths or as `llms.txt`. Prefer these over regular HTML pages —
they are cleaner, smaller, and parse better.

### Fetch constraints

- URLs must be publicly reachable — no logins, no VPN-only hosts.
- Only text-based responses are accepted (`text/*`, JSON, XML). Binary
  content such as PDFs, images, or archives is rejected with an
  "unsupported content type" warning.
- Each URL is capped at **12,000 characters**; content beyond that is
  truncated.
- Request timeout: 15 seconds per URL.

### Failed fetches

If a URL is unreachable, returns empty content, or produces an unexpected
error, the system sends a Telegram notification and continues without that
skill document. The orchestrator never halts because of a skill failure.

---

## Context Budgets

The orchestrator enforces fixed **character** budgets for skill documentation.
These budgets are hardcoded and apply regardless of which LLM provider ends up
serving the call:

### Vendored corpus (always injected)

| Phase | Budget |
|-------|--------|
| Planning | 20,000 chars |
| Coding | 14,000 chars |

Each vendored document is capped at 7,000 characters before the phase budget
is applied. The vendored corpus is always injected — it requires no
configuration.

### Issue-URL skills

| Phase | Budget |
|-------|--------|
| Planning | 15,000 chars |
| Coding (default) | 0 — skills excluded |
| Coding with `INCLUDE_SKILLS_IN_CODE_PROMPT=1` | 8,000 chars |

The coding-phase default of 0 exists to protect small-context local models
(e.g. an 8,192-token Qwen3) on installations that enable them. If your cascade
effectively runs on large-context providers (DeepSeek / Claude), set
`INCLUDE_SKILLS_IN_CODE_PROMPT=1` in `.env` to inject issue-URL skills into
the coding prompt as well.

Regardless of the flag, the coding prompt always contains the system prompt,
the issue description, the approved plan, and — on retries — the previous
attempt together with its failure output.

Existing-file quotes are limited to 24,000 characters per file and 48,000 total;
oversized bodies are omitted, not cut. `DEFAULT_MAX_TOKENS` limits provider
output to 16,000 tokens by default; the ChatGPT subscription backend does not
use this setting. Tokens and characters are different units.

---

## New Repo vs. Existing Repo

### Empty repository (greenfield)

An empty GitLab repository is scaffolded on the first issue into an API-only
**Laravel 13 + Scramble** backend in `webservice/`, plus the **PrimeVue** Sakai
starter SPA in `frontend/` when Nesti is installed for API + SPA
(`NESTI_APP_MODE=spa`, the default). The first Merge Request contains the
skeleton plus the requested feature. This means the very first issue can ask
for database tables, API endpoints, and Vue components — everything will be
created from scratch. With `NESTI_APP_MODE=api` Nesti builds only the API:
an issue that also asks for UI gets its backend part, and a frontend-only
issue is commented on and paused.

### Existing Laravel API + SPA

An existing project is only **topped up** with the files needed for the
testing pipeline when they are absent: `tests/Feature/OpenApiDocumentationTest.php`
in the backend, `vitest.config.js`, `vitest.setup.js` and `playwright.config.js`
in the SPA. The existing application structure, routes, and configuration are
preserved.

### Laravel app that serves its own frontend

Nesti works only on a separate SPA plus an API-only Laravel backend. A Laravel
app whose Vite build uses Vue, React or Svelte, that requires Inertia or
Livewire, or whose routes or controllers return Blade pages (other than the
skeleton's `welcome` page) is not developed: each issue Nesti picks up gets a
comment saying why and is paused.

### Non-Laravel PHP repository

A `composer.json` **without** `artisan` is refused outright. Nesti will not
scaffold over a foreign PHP application — doing so would destroy it. Resolve
the project setup before filing issues.

---

## Example Issues

### 1. Backend + Database + API (PHPUnit + OpenAPI layers)

> New migration, model, factory, seeder, API resource, two routes, Feature
> tests, and OpenAPI coverage.

**Title:**
```
Add task storage and API
```

**Description:**
```
Add task storage with a new migration: `id`, `title` string, nullable
`description` text, `is_done` boolean default false, nullable `due_date` date,
and timestamps. Include `Task` with `$fillable`/`$casts`, `TaskFactory`,
and `TaskSeeder` creating 15 tasks via Faker.

- GET /api/tasks: `TaskResource` collection, 10 per page.
- POST /api/tasks: `StoreTaskRequest` validates title (required, string, max
  255), description (nullable string), and due_date (nullable date).
- PHPUnit: GET returns 200 with data and meta.per_page = 10; POST saves a
  valid task and returns 422 for an empty title.
- OpenAPI: both routes are documented.
```

---

### 2. Frontend Listing (Vitest + Playwright layers)

> PrimeVue DataTable consuming an existing API. No backend changes.

**Title:**
```
Add a searchable task table
```

**Description:**
```
Show the existing GET /api/tasks on a new `/tasks` page in
`frontend/src/components/TaskTable.vue`. Use PrimeVue DataTable + Column
for title, due_date, and is_done, with sorting and client-side search.
Register the page in the SPA router. No backend changes.

- Vitest: verify columns, the `tasks` prop, and the `refresh` event.
- Playwright: stub GET /api/tasks with three tasks, then verify visible
  rows, title sorting, and search without a reload.
```

---

### 3. Frontend Form (Vitest + Playwright layers)

> PrimeVue Dialog posting to an existing API. A frontend-scoped issue: the
> change runs Vitest → Playwright with every API request stubbed; OpenAPI
> does not run when the `/api` surface is unchanged.

**Title:**
```
Add a task creation dialog
```

**Description:**
```
Add `frontend/src/components/TaskCreateDialog.vue` to the existing task page
using PrimeVue Dialog, InputText, DatePicker, Button, and Message.
Submit to the existing POST /api/tasks; no backend changes.

- "New task" opens the dialog; show 422 validation messages inline.
- On success, emit `created`, close the dialog, and refresh the table.
- Vitest: verify validation messages and the `created` event.
- Playwright: verify an empty-title error and a new row after valid submission.
```

---

### 4. Bug Fix (backend only)

> Sufficient context to reproduce and fix an existing bug in a Laravel app.

**Title:**
```
Fix coupon discount rounding
```

**Description:**
```
Applying SAVE10 (10%) to a $19.99 item gives $18.00 instead of $17.99.
Fix `app/Services/CartService.php` → `applyDiscount()` using cents or bcmath;
do not change the database schema.

PHPUnit: verify applyDiscount(19.99, 10) = 17.99, (0.00, 10) = 0.00,
and (5.00, 100) = 0.00.
```

---

### 5. Bulk Task Completion (all four test layers)

**Title:**
```
Add bulk task completion
```

**Description:**
```
Context:
Users can create and list their own tasks, but must complete them one at a
time. The authenticated task API and TaskTable.vue already exist.

Requirements:
- Add POST /api/tasks/complete → TaskController::complete using existing auth.
  CompleteTasksRequest validates task_ids as a required, nonempty array of
  distinct integer IDs that exist. Return updated tasks through TaskResource.
- Only allow the current user's tasks. Reject the entire request with 403
  if any task belongs to another user; otherwise update all tasks atomically.
  Already-completed tasks remain unchanged. No schema changes.
- In frontend/src/components/TaskTable.vue, add PrimeVue DataTable row
  selection and a "Complete selected" Button, disabled when nothing is
  selected. Show failures with Message; preserve selection on failure.
  On success, refresh the table and clear selection.

Acceptance Criteria:
- PHPUnit: selected tasks become done; unselected tasks stay unchanged.
  Invalid IDs return 422, unauthenticated requests return 401, and mixed
  ownership returns 403 without changing any task. Repeating a valid request
  succeeds without further changes.
- OpenAPI: document the new route, task_ids, and response shape.
- Vitest: verify button state, selection reset, and visible error messages.
- Playwright: stub the task list and POST /api/tasks/complete, select two
  rows, complete them, and verify their status changes while an unselected
  task remains open.
```

We recommend this structured format when a request has detailed requirements
or interacting constraints. For simple tasks, a short, clear description is
enough; these headings are optional.

---

## Common Mistakes

| Mistake | Why it fails | How to fix |
|---------|-------------|------------|
| Title too generic (`"bug fix"`, `"feature"`) | The model cannot determine what to do | Use verb + object format |
| Ambiguous requested change | The model must guess the intended behaviour | State the exact change; headings are optional |
| Missing the `nesti` label | Nesti will never see the issue | Add the opt-in label before or after creating the issue |
| Editing an issue after `nesti::in-progress` appears | The run captured the text at pickup; later edits are invisible to it | Wait for the result, then fix the issue text; the edit makes a failed issue eligible again |
| Adding/removing `nesti::in-progress` by hand | Breaks the lock protocol | Let Nesti manage the lock label |
| Skill URL unreachable or behind auth | Fetch fails, Telegram warning fires | Verify the URL is publicly accessible before submitting |
| Skill document too large (>12,000 chars) | Content is truncated at 12,000 chars | Link only the relevant component page |
| Multiple unrelated features in one issue | Planning and code quality degrade | Open a separate issue per feature |
| Expecting the README to describe the new feature without asking | Documentation files are out of scope unless the issue requests them | Name the file: "Update README.md with …" |
| Frontend criteria that assume database rows exist | The E2E sandbox runs no API or database; every request is stubbed | Name the rows the page should show; the spec stubs them |
| Frontend criteria written as implementation details | Cannot be converted into Playwright assertions | Describe observable user behaviour instead |
| Asking for changes to an existing migration | Nesti refuses to edit existing migrations | Ask for a NEW migration that alters the table |
| Requiring raw DDL (`CREATE TABLE`, `ALTER TABLE`) | The test suite runs on SQLite; vendor-specific SQL breaks it | Describe the schema; the model uses the Blueprint API |
| Filing against a non-Laravel PHP repo | A `composer.json` without `artisan` is refused | Set up Laravel first, then file the issue |

---

## How Retries Work

Understanding the retry loop helps you write better issues:

1. Code is generated, the stack is detected, and the applicable test layers run
   in order: **PHPUnit → OpenAPI → Vitest → Playwright**. Layers that do not
   apply to the issue are skipped, and each layer is a gate — a red layer
   stops the next from starting.
2. If any layer fails, the failure output is **appended to the conversation
   history** — the model sees exactly what it produced and why it failed.
3. The provider tier escalates (local → DeepSeek → Claude Sonnet; disabled
   tiers are skipped) and code is regenerated with that failure context.
4. The retry budget is `MAX_CODE_RETRIES + 1` total attempts (default: 3),
   **shared across all four layers** — not per layer. All layers funnel into
   one escalation step. `attempt` increments once per code-generation run.
5. After all retries are exhausted, the lock label is removed and a failure
   comment is posted. The issue returns to the pending pool but is retried
   only after its title, its description or the target-branch HEAD changes.

**Stale files are pruned on retry.** Each retry must re-emit the complete set
of files. A file the previous attempt wrote and the new attempt does not
re-emit is **deleted** from the workspace, so a renamed migration cannot leave
two `create_<table>_table` migrations behind.

**Practical implication:** precise acceptance criteria produce precise test
failures, which produce precise retry context. Vague criteria produce vague
failures the model cannot learn from.

---

*The orchestrator assumes a Laravel 13 + PrimeVue 5 architect role. The
vendored skill corpus, sandbox images, and testing pipeline are coupled to
this stack.*
