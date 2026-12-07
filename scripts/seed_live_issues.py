#!/usr/bin/env python3
"""
scripts/seed_live_issues.py – create the three live-run issues.

The issues drive one full pass of the Laravel + SPA pipeline for the chosen
frontend preset (``--preset``, default primevue):

    1. backend + database + /api  → PHPUnit + OpenAPI layers
    2. task data table            → Vitest + Playwright layers
    3. task dialog form           → Vitest + Playwright layers, posting to issue 1's API

Idempotent: an issue whose title already exists as an OPEN issue carrying the
opt-in label is skipped, so re-running after a partial seed never duplicates
work. GitLab titles are not unique, so the match is on exact title.

Creation goes through the forge issue client's create_issue, the verified
single-POST path.

Usage:
    python scripts/seed_live_issues.py --dry-run
    python scripts/seed_live_issues.py
    python scripts/seed_live_issues.py --preset react-mantine
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv

load_dotenv()

# Imported after load_dotenv, like the orchestrator does: the client resolves
# its forge configuration from the environment.
import forge  # noqa: E402
import frontend_preset  # noqa: E402


_BACKEND_ISSUE: dict[str, str] = {
    "subject": "Add a paginated /api/tasks endpoint backed by a tasks table",
    "description": """Context: the application has no task storage yet.

Requirements:
- New migration creating a `tasks` table: `id`, `title` string, `description`
  text nullable, `is_done` boolean default false, `due_date` date nullable,
  timestamps.
- `Task` model with `$fillable` and `$casts`.
- `TaskFactory`.
- `TaskSeeder` seeding 15 tasks via Faker.
- `GET /api/tasks` paginated 10 per page, returning a `TaskResource` collection.
- `POST /api/tasks` validated by `StoreTaskRequest`: `title` required string
  max 255, `description` nullable string, `due_date` nullable date.
- Feature tests for both routes.

Acceptance Criteria:
- `GET /api/tasks` returns 200 with `data` and `meta.per_page = 10`.
- `POST /api/tasks` with an empty title returns 422.
- The created task appears in the database.
- Both routes appear in the generated OpenAPI document.
""",
}

_PRIMEVUE_ISSUES: tuple[dict[str, str], ...] = (
    {
        "subject": "Show the task list with a PrimeVue DataTable component",
        "description": """Context: the task API exists but nothing renders it.

Requirements:
- `frontend/src/components/TaskTable.vue` fetching `GET /api/tasks`.
- PrimeVue `DataTable` + `Column` for `title`, `due_date` and `is_done`.
- Sortable columns.
- A search input filtering rows client-side.
- Shown on a `/tasks` page registered in the SPA router.

https://primevue.dev/llms/components/datatable.md

Acceptance Criteria:
- The table renders the three columns.
- Clicking the `title` header sorts the rows.
- Typing in the search box filters rows without a reload.
- The component accepts a `tasks` prop and emits `refresh`.
""",
    },
    {
        "subject": "Add a PrimeVue Dialog form that creates a task",
        "description": """Context: tasks can be listed but not created from the UI.

Requirements:
- `frontend/src/components/TaskCreateDialog.vue` using PrimeVue `Dialog`,
  `InputText`, `DatePicker` and `Button`.
- Posts to `POST /api/tasks`.
- Shows the 422 validation messages inline with PrimeVue `Message`.
- Emits `created` and refreshes the table.
- A Playwright spec covering the happy path and the empty-title error.

https://primevue.dev/llms/components/dialog.md

Acceptance Criteria:
- Clicking "New task" opens the dialog.
- Submitting an empty title shows the validation message.
- Submitting a valid title closes the dialog and the new row appears in the
  table.
""",
    },
)

_REACT_MANTINE_ISSUES: tuple[dict[str, str], ...] = (
    {
        "subject": "Show the task list in a data table",
        "description": """Context: the task API exists but nothing renders it.

Requirements:
- `frontend/src/components/TaskTable.tsx` fetching `GET /api/tasks`.
- Columns for `title`, `due_date` and `is_done`.
- Sortable columns.
- Pagination driven by the API's `meta` (10 per page).
- Shown on a `/tasks` page registered in the SPA router and linked from the
  navbar.

Acceptance Criteria:
- The table renders the three columns.
- Clicking the `title` header sorts the rows.
- Moving to the next page loads the next 10 tasks.
- The `/tasks` link in the navbar opens the page.
""",
    },
    {
        "subject": "Add a dialog form that creates a task",
        "description": """Context: tasks can be listed but not created from the UI.

Requirements:
- `frontend/src/components/TaskCreateDialog.tsx`: a dialog that shows a
  success toast, with a `due_date` date picker, a `title` text input and a
  `description` textarea.
- Opened by a "New task" button on the `/tasks` page.
- Posts to `POST /api/tasks`.
- Shows the 422 validation messages inline under their fields.
- Shows a success toast, closes the dialog and refreshes the task table.

Acceptance Criteria:
- Clicking "New task" opens the dialog.
- Submitting an empty title shows the validation message under the field.
- Submitting a valid title shows the toast, closes the dialog and the new row
  appears in the table.
""",
    },
)

PRESET_ISSUES: dict[str, tuple[dict[str, str], ...]] = {
    "primevue": (_BACKEND_ISSUE, *_PRIMEVUE_ISSUES),
    "react-mantine": (_BACKEND_ISSUE, *_REACT_MANTINE_ISSUES),
}
assert set(PRESET_ISSUES) == set(frontend_preset.PRESETS), "seed issues must cover every frontend preset"


def _existing_open_titles(client: forge.IssueClient) -> dict[str, int]:
    """Map title → iid for every open issue already carrying the opt-in label."""
    return {
        issue["subject"]: issue["iid"]
        for issue in client.list_issues(state="opened", labels=[client.issue_label])
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="print what would be created without calling the forge")
    parser.add_argument("--preset", choices=tuple(frontend_preset.PRESETS), default=frontend_preset.DEFAULT,
                        help=f"frontend preset whose UI issues are seeded (default {frontend_preset.DEFAULT})")
    args = parser.parse_args()
    issues = PRESET_ISSUES[args.preset]

    client = forge.issue_client()

    if args.dry_run:
        print(
            f"DRY RUN – would create in {client.project_path!r} "
            f"with label {client.issue_label!r}\n"
        )
        for index, issue in enumerate(issues, start=1):
            print(f"── Issue {index} ─────────────────────────────────────────────")
            print(f"Title: {issue['subject']}")
            print(issue["description"])
        return 0

    existing = _existing_open_titles(client)

    created: list[int] = []
    for issue in issues:
        title = issue["subject"]
        if title in existing:
            print(f"SKIP #{existing[title]} {title}")
            continue
        try:
            payload = client.create_issue(
                title, issue["description"], labels=[client.issue_label]
            )
        except Exception as exc:  # pylint: disable=broad-except
            print(f"FAIL  {title} → {exc}")
            return 1
        created.append(payload["iid"])
        print(f"CREATED #{payload['iid']} {title}  {payload.get('web_url', '')}")

    print(f"\nCreated {len(created)} issue(s): {created or '(none – all already seeded)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
