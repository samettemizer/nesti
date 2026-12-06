# Issue Writing Guideline

How to write GitLab or GitHub issues that Nesti can turn into a working MR/PR.

## Table of Contents

1. [Language Rule](#language-rule)
2. [Labels](#labels)
3. [Issue Structure](#issue-structure)
4. [What to Name in Requirements](#what-to-name-in-requirements)
5. [API Work and the OpenAPI Gate](#api-work-and-the-openapi-gate)
6. [Frontend Work (PrimeVue 5)](#frontend-work-primevue-5)
7. [Acceptance Criteria per Layer](#acceptance-criteria-per-layer)
8. [Skill URLs](#skill-urls)
9. [New Repo vs. Existing Repo](#new-repo-vs-existing-repo)
10. [Example Issues](#example-issues)
11. [Common Mistakes](#common-mistakes)

---

## Language Rule

**Write issue titles and descriptions in English.** Nesti still runs
otherwise, but output quality drops significantly.

---

## Labels

- **Opt in:** add the label set by `GITLAB_ISSUE_LABEL` (GitHub:
  `NESTI_GITHUB_ISSUE_LABEL`; default `nesti`). Unlabelled issues are never touched.
- **Lock:** Nesti adds `<label>::in-progress` while it works; do not add or
  remove it by hand. The issue text is read at pickup, so later edits are
  ignored by the running job.
- **Pause:** add `<label>::pause` to hold an issue.
- **Success:** the lock is removed, the MR/PR link is posted (`Closes #<iid>`)
  and the issue is closed.
- **Failure:** the lock is removed and the last test output is posted. A failed
  issue is retried only after its title, description or target branch changes,
  so fix the issue text first.

One issue produces at most one MR/PR; file unrelated features separately.
Issue numbers are project-scoped (`#7`).

### On GitHub

- Only issues authored by repository `OWNER`, `MEMBER` or `COLLABORATOR`
  accounts are picked up; a maintainer re-files outside requests. Private
  organization members may appear as `CONTRIBUTOR` or `NONE`: make the
  membership public or add them as collaborators.
- Labels are plain, not scoped: an issue with both `in-progress` and `pause`
  is treated as paused.
- Nesti closes the issue when the Pull Request opens.

---

## Issue Structure

### Title

One sentence starting with an action verb (Add, Fix, Implement, Refactor,
Remove). It becomes the branch slug (`feature/issue-<iid>-<slug>`) and the MR
title.

- Good: `Add a paginated /api/tasks endpoint backed by a tasks table`,
  `Fix pagination bug on the products listing page`,
  `Show the task list with a PrimeVue DataTable component`
- Bad: `notification` *(too vague)*, `bug fix` *(which bug?)*,
  `improve the site` *(not actionable)*

### Description

A short, unambiguous request is enough. For larger tasks, use **Context**,
**Requirements** and **Acceptance Criteria** headings. Scope is detected
automatically unless you write `Scope: backend`, `Scope: frontend` or
`Scope: fullstack`.

---

## What to Name in Requirements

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

Database changes always get a NEW migration with `up()` and `down()`, written
with the Schema builder (no raw DDL: tests run on SQLite). Existing migrations
are never edited.

---

## API Work and the OpenAPI Gate

State which `/api` routes are added or changed. The gate fails when any `/api`
route is missing from the generated OpenAPI document, so make the shapes
inferable by Scramble:

- **Typed FormRequest rules** for the request body/query parameters.
- **A JsonResource** for the response shape.
- **A one-line PHPDoc summary** above each controller method.

Do not ask for a PHPUnit test of the OpenAPI document; Nesti already covers it.

---

## Frontend Work (PrimeVue 5)

Name PrimeVue 5 components instead of describing raw HTML:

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

Old names (`Dropdown`, `Calendar`, `OrgChart`) still resolve, but prefer the
v5 names (`Select`, `DatePicker`, `OrganizationChart`).

Test layers follow the files the change touches: backend → PHPUnit (+ OpenAPI
on API changes), SPA → Vitest + Playwright, both → backend and SPA gates,
neither → PHPUnit.
Frontend-only issues are fully supported; do not pad them with backend work.

`README.md`, `CHANGELOG.md` and `docs/` change only when the issue names the
file; adding an endpoint is not such a request.

---

## Acceptance Criteria per Layer

| Layer | What to assert | Example |
|-------|---------------|---------|
| **PHPUnit** | Feature/Unit: HTTP status, JSON shape, database state, validation errors | `GET /api/tasks` returns 200 with `data` and `meta.per_page = 10` |
| **OpenAPI** | Routes present in the generated document | Both routes appear in the generated OpenAPI document |
| **Vitest** | Props, emitted events, computed values, rendered text | The component accepts a `tasks` prop and emits `refresh` |
| **Playwright** | Observable user behaviour in the browser | Clicking "New task" opens the dialog |

- Omit layers the task does not touch: backend-only issues need no Vitest or
  Playwright criteria, frontend-only issues no PHPUnit criteria.
- **E2E runs without the API or a database.** Specs sign in and stub every
  request through `e2e/support/session.(js|ts)` (`signIn`, `stubApi`), so name
  the rows a page should show.
- **Wire into the SPA:** a new page goes into the existing router (and layout
  menu) and calls the API through the existing HTTP client.
- **Assert rendered text, props and events,** not PrimeVue's internal DOM: an
  empty `DataTable` still renders an empty-message row, so assert the message.

Precise criteria produce precise test failures, which give retries useful context.

---

## Skill URLs

PrimeVue, Laravel and practice docs are bundled and picked automatically from
the issue wording; mentioning "DataTable" or "migration" is enough. Paste a URL
only for docs outside that corpus (a third-party package, an internal spec).
URLs must be public and text-based; prefer `llms.txt` or `/llms/` pages. A
failed fetch is skipped and the run continues.

---

## New Repo vs. Existing Repo

- **Empty repository:** Nesti asks on the issue which API skeleton to use and
  pauses it. Reply with exactly one option, by name or number:
  `Laravel - default blank project` or `Laravel - domain focused blank project`.
  Nesti then scaffolds an API-only Laravel 13 + Scramble backend in
  `webservice/` (plus the Sakai PrimeVue SPA in `frontend/` in `spa` mode); the
  first MR/PR contains the skeleton plus the requested feature.
- **Existing Laravel API + SPA:** only missing test files and configs are added.
- **Domain-split backend:** name the domain or a route in the issue. Otherwise
  Nesti may comment "Which domain is this request for?" and pause the issue
  until a reply names one or more domains, by name or number.
- **`NESTI_APP_MODE=api`:** only the backend part is built; frontend-only issues
  are commented on and paused.
- **Refused:** a Laravel app that renders its own frontend (Vite framework
  plugin, Inertia, Livewire, Blade pages) gets a comment and is paused; a
  `composer.json` without `artisan` is refused.

---

## Example Issues

Use the structured format for detailed requests; a short description is enough
for simple ones.

### 1. Backend + Database + API (PHPUnit + OpenAPI layers)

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

### 2. Frontend Listing (Vitest + Playwright layers)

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

### 3. Frontend Form (Vitest + Playwright layers)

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

### 4. Bug Fix (backend only)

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

---

## Common Mistakes

| Mistake | Fix |
|---------|-----|
| Generic title (`"bug fix"`, `"feature"`) or ambiguous request | Verb + object title; state the exact change |
| Missing the opt-in label | Add it; Nesti never sees unlabelled issues |
| Editing the issue or the lock label during a run | Wait for the result, then fix the issue text |
| Skill URL behind a login or VPN | Link only public pages |
| Several unrelated features in one issue | One issue per feature |
| Expecting README/CHANGELOG updates without asking | Name the file: "Update README.md with …" |
| Frontend criteria that assume database rows exist | Name the rows the page should show; E2E stubs them |
| Frontend criteria written as implementation details | Describe observable user behaviour |
| Changing an existing migration or requiring raw DDL | Ask for a NEW migration; describe the schema |
| Filing against a non-Laravel PHP repository | Set up Laravel first |

---

*Nesti assumes a Laravel 13 + PrimeVue 5 stack; its skill corpus, sandbox
images and test pipeline are coupled to it.*
