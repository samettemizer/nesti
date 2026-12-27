# Issue Writing Guideline

Write the issue the way you would brief a teammate. This is a complete issue:

**Title:**
```
Add a /api/ping endpoint for uptime checks
```

**Description:**
```
It should return 200 with {"status": "ok"} and not require login.
```

Add the opt-in label and Nesti plans, codes, tests and opens the MR/PR. You do
not need to write tests or follow a template: Nesti writes and runs the tests
itself.

## Contents

1. [Language Rule](#language-rule)
2. [Labels](#labels)
3. [Optional Tips](#optional-tips)
4. [New Repo vs. Existing Repo](#new-repo-vs-existing-repo)
5. [Example Issues](#example-issues)

---

## Language Rule

**Write issue titles and descriptions in English.** Nesti still runs
otherwise, but output quality drops significantly.

---

## Labels

- **Opt in:** add the label set by `NESTI_ISSUE_LABEL`
  (default `nesti`). Unlabelled issues are never touched.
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

## Optional Tips

These help; none are required.

- Start the title with a verb; it becomes the branch name and the MR/PR title.
- Name files, routes, pages or domains when you know them.
- Mention an edge case that matters in a sentence (a 403, an empty title).
- Say which side stays unchanged ("No backend changes.") or add a `Scope: backend`
  line (or `frontend` / `fullstack`); otherwise the scope comes from the wording.
- Use the component names of the installed UI library: PrimeVue 5 (`DataTable`, `Select`,
  `DatePicker`, `Dialog`…; the old names `Dropdown`, `Calendar` and `OrgChart` still resolve)
  or Mantine 9 (`Table`, `Select`, `Modal`…).
- Schema changes always get a new migration; existing migrations are never edited.
- `README.md`, `CHANGELOG.md` and `docs/` change only when the issue names the file.
- Bundled UI library and Laravel docs are picked automatically. Paste a public,
  text-based URL (prefer `llms.txt`) only for other docs.
- One feature per issue.

---

## New Repo vs. Existing Repo

- **Empty repository:** Nesti asks on the issue which API skeleton to use and
  pauses it. Reply with exactly one option, by name or number:
  `Laravel - default blank project` or `Laravel - domain focused blank project`.
  Nesti then scaffolds an API-only Laravel 13 + Scramble backend in
  `webservice/` (plus the chosen preset's starter SPA in `frontend/` in `spa` mode); the
  first MR/PR contains the skeleton plus the requested feature. A Rust backend is
  scaffolded without a question.
- **Existing Laravel API + SPA:** only missing test files and configs are added.
- **Domain-split backend:** name the owning domain to avoid the question.
  Otherwise Nesti may comment "Which domain is this request for?" and pause the
  issue until a reply names one or more domains, by name or number.
- **`NESTI_APP_MODE=api`:** only the backend part is built; frontend-only issues
  are commented on and paused.
- **Refused:** a Laravel app that renders its own frontend (Vite framework
  plugin, Inertia, Livewire, Blade pages) gets a comment and is paused; a
  `composer.json` without `artisan` is refused.

---

## Example Issues

Written the way you would brief a teammate. They use PrimeVue names and `.vue` files;
for a react-mantine project use Mantine names and `.tsx` files.

### 1. Backend: storage and API

**Title:**
```
Add task storage and API
```

**Description:**
```
We need to store tasks. Please add a `tasks` table (title, optional
description, a done flag that defaults to false, optional due date) with a
model, factory and a seeder that creates a handful of sample tasks.

Expose them at `GET /api/tasks`, 10 per page, and let clients create one with
`POST /api/tasks`. The title is required and at most 255 characters; an empty
title should get a 422 with a validation error. No frontend changes.
```

### 2. Frontend: listing page

**Title:**
```
Add a searchable task table
```

**Description:**
```
The tasks from `GET /api/tasks` aren't shown anywhere yet. Add a `/tasks` page
(`frontend/src/components/TaskTable.vue`) that lists them in a PrimeVue
DataTable with title, due date and done columns. Users should be able to sort
by title and search without reloading the page. No backend changes.
```

### 3. Frontend: form dialog

**Title:**
```
Add a task creation dialog
```

**Description:**
```
On the tasks page, a "New task" button should open a dialog
(`frontend/src/components/TaskCreateDialog.vue`) with title, description and
due date fields that posts to the existing `POST /api/tasks`. Show validation
errors, such as an empty title, next to the field. After a successful save,
close the dialog and refresh the table so the new task shows up.
No backend changes.
```

### 4. Backend bug fix

**Title:**
```
Fix coupon discount rounding
```

**Description:**
```
Applying SAVE10 (10% off) to a $19.99 item gives $18.00; it should be $17.99.
The rounding happens in `applyDiscount()` in `app/Services/CartService.php`.
A $0.00 item and a 100% coupon should still come out at $0.00. Please don't
change the database schema.
```

### 5. Full stack

**Title:**
```
Add bulk task completion
```

**Description:**
```
Users can only complete tasks one at a time, which is tedious with a long list.

Add `POST /api/tasks/complete`, which takes a list of task IDs and marks them
done in one go. Users may only complete their own tasks: if any ID belongs to
someone else, reject the whole request with 403 and change nothing. Tasks that
are already done stay as they are.

In `frontend/src/components/TaskTable.vue`, let users select rows and click a
"Complete selected" button, disabled while nothing is selected. On success,
refresh the table and clear the selection; on failure, show the error and keep
the selection.
```

---

*Nesti assumes a Laravel 13 or Laravel for Rust + PrimeVue 5 or React + Mantine 9 stack; its skill corpus, sandbox
images and test pipeline are coupled to it.*
