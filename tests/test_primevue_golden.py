"""
Golden snapshot of every PrimeVue-facing surface that must stay byte-identical.

The fixtures under ``tests/fixtures/primevue_golden/`` were generated from the
code as it stood before frontend presets existed; a refactor that changes any of
these bytes for the default (PrimeVue) frontend fails here. Every capture goes
through behaviour (prompt builders, node helpers with their side effects
patched, tool results), never through private constants, so a refactor that
keeps the output keeps the test green.

Offline and environment-independent: no network, Redis, Qdrant or Docker;
every workspace is a temporary directory built below.

Run:          .venv/bin/python tests/test_primevue_golden.py
Regenerate:   .venv/bin/python tests/test_primevue_golden.py --update
"""

import hashlib
import importlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

FIXTURES = REPO / "tests" / "fixtures" / "primevue_golden"
UPDATE = "--update" in sys.argv
if UPDATE:
    sys.argv.remove("--update")
_WRITTEN: dict[str, str] = {}  # fixtures written in this --update run

PROJECT = "acme/shop"
BRANCH = "main"

# ── Environment before any project import ────────────────────────────────────
for _name in (
    "NESTI_FRONTEND", "NESTI_APP_MODE", "NESTI_STACK", "NESTI_FORGE", "INCLUDE_SKILLS_IN_CODE_PROMPT",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
):
    os.environ.pop(_name, None)
os.environ.update({
    "NESTI_GITLAB_URL": "https://gitlab.test",
    "NESTI_GITLAB_REPOSITORY": PROJECT,
    "NESTI_GITLAB_DEFAULT_BRANCH": BRANCH,
    "REDIS_URL": "redis://127.0.0.1:1/0",   # unreachable → memory fallback
    "NESTI_RERANKER_ENABLED": "false",
    "ANTHROPIC_API_ENABLED": "false",
    "DEEPSEEK_API_ENABLED": "false",
    "OPENROUTER_API_ENABLED": "false",
    "CLOUDFLARE_API_ENABLED": "false",
    "GROQ_API_ENABLED": "false",
    "ZAI_API_ENABLED": "false",
    "OPENAI_API_ENABLED": "false",
    "LOCAL_LLM_ENABLED": "false",
    "HERMES3_LLM_ENABLED": "false",
})

import prompt_builder  # noqa: E402

# The role lines are composed at import: another test in this process may have imported it differently.
if (prompt_builder._GITLAB_PROJECT, prompt_builder._DEFAULT_BRANCH) != (PROJECT, BRANCH):
    prompt_builder = importlib.reload(prompt_builder)

import graph.nodes as nodes  # noqa: E402
import project_layout  # noqa: E402
import skill_catalog  # noqa: E402
import vector_store  # noqa: E402
from graph.tools import tool_detect_stack  # noqa: E402
from scripts import index_skills  # noqa: E402
from skill_loader import Skill  # noqa: E402

# Template roots: a move changes only this mapping, never the fixture.
TEMPLATE_ROOTS = {
    "starter": REPO / "templates" / "frontend" / "primevue" / "starter",
    "topup": REPO / "templates" / "frontend" / "primevue" / "topup",
    "boost": REPO / "templates" / "frontend" / "primevue" / "boost" / "spa-infer-conventions",
}

SELECTION_TEXTS = (
    "Open a dialog to edit the task",
    "Confirm dialog before deleting",
    "Show a toast when the task is saved",
    "List the tasks in a data table",
    "Pick the due date with a date picker",
    "Add a toggle switch for is_done",
    "Choose the assignee from a dropdown",
    "Add a DataTable with pagination and sorting to the orders page",
    "Add a sidebar menu with a breadcrumb and tabs",
    "Upload an avatar with a file upload and show a progress bar",
    "Show a chart of monthly revenue in a dashboard card",
    "Use a minimalist UI with an input text, a checkbox and a radio button on the settings form",
    "Add a REST API endpoint with validation in a form request",
    "Create a migration and an Eloquent model for invoices with a factory and a seeder",
    "Protect the routes with Sanctum authentication and policies",
    "Queue a job that sends a notification mail when an order ships",
    "Write PHPUnit feature tests for the orders controller",
    "improve the visual design and typography",
    "Sanitize user input to prevent XSS and SQL injection",
    "Rename the second heading of the changelog",
)

ISSUE = {
    "id": 42,
    "subject": "Show overdue tasks",
    "description": "Add GET /api/tasks/overdue and a page that lists the overdue tasks in a table.",
}
PLAN = "SCOPE: fullstack\n1. Add the overdue endpoint.\n2. Add the overdue tasks page and its tests."
CATALOG = [
    Skill(url="https://primevue.org/datatable", content="DataTable displays data in tabular format.",
          title="DataTable"),
    Skill(url="https://laravel.com/docs/13.x/routing", content="Routes are defined in route files.",
          title="Routing"),
]
CHUNKS = [{
    "doc_title": "Select", "heading": "Usage", "doc_url": "https://primevue.org/select",
    "text": "# Select\n## Usage\n\nSelect is used as a controlled component.", "score": 0.8,
}]
SOLUTIONS = [{"issue_id": 7, "subject": "Show done tasks", "similarity": 0.91,
              "mr_url": "https://gitlab.test/acme/shop/-/merge_requests/3",
              "plan": "SCOPE: fullstack\n1. Add the done endpoint.\n2. Add the done tasks page."}]
FAILURES = [{"attempt": 1, "layer": "Vitest", "similarity": 0.88,
             "summary": "TasksView.spec.js: expected 2 rows, got 0."}]
FACTS = "Laravel 13.1.0, PHP 8.4; tables: tasks (id, title, due_at, done)."
PROMPT_LAYOUTS = {
    "spa": {"backend": "webservice", "frontend": "frontend",
            "spa_versions": {"vue": "^3.5.0", "primevue": "^5.0.0"}, "domain_repositories": False},
    "root": {"backend": ".", "frontend": None, "spa_versions": {}, "domain_repositories": False},
}

# ── Fixture workspaces ───────────────────────────────────────────────────────
BACKEND = {
    "artisan": "#!/usr/bin/env php\n",
    "composer.json": json.dumps({"require": {"php": "^8.4", "laravel/framework": "^13.0"}}),
    "routes/api.php": (
        "<?php\n\nuse App\\Http\\Controllers\\TaskController;\nuse Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::get('/tasks', [TaskController::class, 'index']);\n"
    ),
    "app/Http/Controllers/TaskController.php": (
        "<?php\n\nnamespace App\\Http\\Controllers;\n\nclass TaskController\n{\n}\n"
    ),
    "app/Models/Task.php": "<?php\n\nnamespace App\\Models;\n\nclass Task\n{\n}\n",
}
SPA_ENTRY_FILES = (
    "src/main.ts", "src/main.js", "src/App.vue", "index.html", "vite.config.ts", "vite.config.js",
    "vitest.config.js", "vitest.config.ts", "vitest.setup.js", "playwright.config.js", "playwright.config.ts",
    "src/router/index.js", "src/router/index.ts", "src/layout/AppMenu.vue", "src/service/api.js",
    "e2e/support/session.js", "e2e/support/session.ts",
)
FULL_SPA = {
    "package.json": json.dumps({
        "dependencies": {"vue": "^3.5.0", "primevue": "^5.0.0", "@primeuix/themes": "^2.0.0",
                         "vue-router": "^4.5.0", "pinia": "^3.0.0", "axios": "^1.7.0",
                         "react": "^19.2.0", "@mantine/core": "9.9.0", "lodash": "^4.17.0"},
        "devDependencies": {"typescript": "~5.8.0", "vitest": "^5.0.0"},
    }, indent=2),
    "tsconfig.json": "{}\n",
    **{name: f"// {name}\n" for name in SPA_ENTRY_FILES},
    "src/views/Tasks.vue": "<template><div /></template>\n",
    "src/views/__tests__/Tasks.spec.js": "import Tasks from '../Tasks.vue';\n",
    "e2e/tasks.spec.js": "// e2e\n",
    "node_modules/lib/Widget.vue": "<template />\n",
}
PLAIN_SPA = {
    "package.json": json.dumps({"dependencies": {"vue": "^3.5.0", "primevue": "^5.0.0"}}),
    "src/App.vue": "<template><router-view /></template>\n",
    "src/main.js": "const router = createRouter({});\n",
    "src/stores/auth.js": "export const token = () => localStorage.getItem('auth_token');\n",
}
REACT_SPA = {"package.json": json.dumps({"dependencies": {"react": "^19.2.0"}}), "src/App.jsx": "//\n"}


def _prefixed(prefix: str, files: dict) -> dict:
    return {f"{prefix}/{name}": body for name, body in files.items()}


WORKSPACES = {
    "separated": {**_prefixed("webservice", BACKEND), **_prefixed("frontend", FULL_SPA)},
    "root_spa": {**BACKEND, **_prefixed(".frontend", PLAIN_SPA)},
    "root": dict(BACKEND),
    "foreign": {**_prefixed("webservice", BACKEND), **_prefixed("frontend", REACT_SPA)},
    "named": {**_prefixed("api", BACKEND), **_prefixed("web", REACT_SPA), **_prefixed("client", PLAIN_SPA),
              "docs/index.md": "# Docs\n"},
    "website": {**BACKEND, "composer.json": json.dumps({"require": {"laravel/framework": "^13.0",
                                                                    "livewire/livewire": "^3.0"}})},
    "empty": {},
}


def _dump(value: object) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PrimeVueGoldenTests(unittest.TestCase):
    """Every default-frontend surface equals its committed golden fixture."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.mkdtemp(prefix="nesti-golden-")
        # Recorded authentication profiles go below the temporary directory, never the checkout's state/.
        cls._state = patch.object(project_layout, "STATE_DIR", Path(cls._tmp, "state"))
        cls._state.start()
        cls.ws: dict[str, Path] = {}
        for name, files in WORKSPACES.items():
            root = Path(cls._tmp, name)
            root.mkdir()
            for rel, body in files.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body, encoding="utf-8")
            cls.ws[name] = root

    @classmethod
    def tearDownClass(cls) -> None:
        cls._state.stop()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def check(self, name: str, text: str) -> None:
        """Compare *text* with fixture *name*, or write it under ``--update``."""
        text = text.replace(self._tmp, "<ws>")
        path = FIXTURES / name
        if UPDATE:
            # One fixture may serve several captures, but only while they agree byte for byte.
            self.assertEqual(_WRITTEN.setdefault(name, text), text, f"captures sharing {name} differ")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return
        self.assertTrue(path.is_file(), f"missing fixture {name}: run with --update on unchanged code")
        self.assertEqual(path.read_text(encoding="utf-8"), text, f"golden fixture {name} changed")

    def test_prompts(self) -> None:
        for layout_name, layout in PROMPT_LAYOUTS.items():
            for scope in ("backend", "frontend", "fullstack"):
                plan = prompt_builder.build_plan_prompt(
                    ISSUE, catalog_skills=CATALOG, repo_context="- webservice/app/Models/: Task.php",
                    retrieved_chunks=CHUNKS, past_solutions=SOLUTIONS, scope=scope,
                    scope_evidence="frontend signals: Vue; backend signals: new endpoint",
                    layout=layout, app_facts=FACTS,
                )
                code = prompt_builder.build_code_prompt(
                    ISSUE, PLAN, catalog_skills=CATALOG, repo_context="- webservice/app/Models/: Task.php",
                    retrieved_chunks=CHUNKS, recalled_failures=FAILURES, scope=scope,
                    layout=layout, app_facts=FACTS,
                )
                for phase, (system, user) in (("plan", plan), ("code", code)):
                    with self.subTest(phase=phase, scope=scope, layout=layout_name):
                        self.check(f"prompts/{phase}_{scope}_{layout_name}_system.txt", system)
                        # The user prompt carries no layout text: both layouts share one fixture.
                        self.check(f"prompts/{phase}_{scope}_user.txt", user)

    def test_skill_selection_and_catalog_status(self) -> None:
        selected = {
            text: [[skill.title, skill.url, _sha256(skill.content.encode())]
                   for skill in skill_catalog.select_skills(text)]
            for text in SELECTION_TEXTS
        }
        self.check("select_skills.json", _dump(selected))
        self.check("catalog_status.json", _dump(skill_catalog.catalog_status()))

    def test_registry_sections(self) -> None:
        registry = json.loads((REPO / "skills" / "registry.json").read_text(encoding="utf-8"))
        for key in ("primevue", "laravel", "practices"):
            with self.subTest(section=key):
                self.check(f"registry_{key}.json", json.dumps(registry[key], indent=2, ensure_ascii=False) + "\n")

    def test_detect_stack(self) -> None:
        cases = {
            "separated": ("separated", "webservice", "frontend", (
                None, [], ["frontend/src/views/Tasks.vue"], ["webservice/app/Models/Task.php"],
                ["webservice/routes/api.php", "frontend/src/App.vue"], ["README.md"],
            )),
            "root_spa": ("root_spa", ".", ".frontend", (
                None, [".frontend/src/App.vue"], ["app/Models/Task.php"], ["routes/api.php"],
            )),
            "root": ("root", ".", "", (None, ["app/Models/Task.php"], ["routes/api.php"])),
            "frontend_dot": ("root", ".", ".", (None,)),
        }
        results = {}
        for label, (workspace, backend, frontend, writes) in cases.items():
            results[label] = [
                {"written_files": written,
                 "detected": tool_detect_stack(str(self.ws[workspace]), written, backend, frontend)}
                for written in writes
            ]
        with patch.dict(os.environ, {"NESTI_STACK": "vue"}):
            results["override_vue"] = [{"written_files": ["frontend/src/App.vue"], "detected": tool_detect_stack(
                str(self.ws["separated"]), ["frontend/src/App.vue"], "webservice", "frontend")}]
        self.check("detect_stack.json", _dump(results))

    def _bootstrap(self, workspace: str, layout: dict, subject: str, description: str) -> dict:
        """node_bootstrap's frontend decision with the sandbox, commit and forge calls patched."""
        notes: list[str] = []
        state = {"issue_id": 42, "subject": subject, "issue": {"description": description},
                 "layout": layout, "repo_path": str(self.ws[workspace]), "workspace": ""}
        bootstrapped = {"success": True, "result": {"created": False, "mode": "existing",
                                                    "reason": "existing app", "output": ""}}

        def pause(issue_id: int, note: str) -> dict:
            notes.append(note)
            return {"success": True, "result": {"issue_id": issue_id, "status": "paused"}}

        with patch.object(nodes, "tool_laravel_bootstrap", return_value=bootstrapped), \
                patch.object(nodes, "_commit_bootstrap", return_value=[]), \
                patch.object(nodes, "tool_issue_pause_with_note", side_effect=pause):
            basis = nodes._frontend_plan(state)["basis"]
            result = nodes.node_bootstrap(state)
        return {"basis": basis, "frontend_note": result.get("frontend_note", ""), "pause_notes": notes,
                "failure_reason": result.get("failure_reason", "")}

    def _unsupported_note(self) -> dict:
        """The note node_setup posts for a Laravel app that renders its own frontend."""
        notes: list[str] = []

        def clone(target: str) -> dict:
            shutil.copytree(self.ws["website"], target)
            return {"success": True, "result": {"head_sha": "0" * 40}}

        def pause(issue_id: int, note: str) -> dict:
            notes.append(note)
            return {"success": True, "result": {"issue_id": issue_id, "status": "paused"}}

        with patch.object(nodes._llm, "apply_provider_priority"), \
                patch.object(nodes, "tool_issue_set_status", return_value={"success": True, "result": {}}), \
                patch.object(nodes, "tool_gitlab_clone", side_effect=clone), \
                patch.object(nodes, "tool_gitlab_open_branch",
                             return_value={"success": True, "result": {"branch_name": "", "mr_url": ""}}), \
                patch.object(nodes, "tool_issue_pause_with_note", side_effect=pause):
            result = nodes.node_setup({"issue_id": 42, "subject": ISSUE["subject"]})
        return {"notes": notes, "failure_reason": result.get("failure_reason", "")}

    def _layout_prompt(self) -> dict:
        """The layout system prompt and its retry message, via a fake planner."""
        calls: list[dict] = []
        replies = iter(['{"backend": "api", "frontend": "web", "reason": "first"}',
                        '{"backend": "api", "frontend": "client", "reason": "second"}'])

        class Planner:
            def generate_plan(self, system: str, user: str, messages: list | None = None) -> str:
                calls.append({"system": system, "retry": messages[-1]["content"] if messages else None})
                return next(replies)

        layout, reason = project_layout._llm_layout(self.ws["named"], Planner())
        first, retry = calls
        return {"system": first["system"], "retry_system_unchanged": retry["system"] == first["system"],
                "retry": retry["retry"], "layout": layout, "reason": reason}

    def test_layout_notes_and_versions(self) -> None:
        separated = {"backend": "webservice", "frontend": "frontend"}
        root_spa = {"backend": ".", "frontend": ".frontend"}
        captured = {
            "layout_prompt": self._layout_prompt(),
            "deterministic_layout": {
                name: project_layout.deterministic_layout(self.ws[name])
                for name in ("separated", "root_spa", "root", "foreign", "named", "empty")
            },
            "unsupported": self._unsupported_note(),
            "summary": {
                "separated": project_layout.scan_architecture(self.ws["separated"], separated)["summary"],
                "root_spa": project_layout.scan_architecture(self.ws["root_spa"], root_spa)["summary"],
                "root": project_layout.scan_architecture(self.ws["root"], {"backend": ".", "frontend": None})[
                    "summary"],
                "empty": project_layout.scan_architecture(self.ws["empty"], {"backend": None, "frontend": None})[
                    "summary"],
            },
            "prompt_layout": nodes._prompt_layout({"layout": separated, "repo_path": str(self.ws["separated"])}),
        }
        frontend_only = ("Add a PrimeVue DataTable page for tasks",
                         "Show the tasks in a DataTable on a new page in the SPA.")
        fullstack = (ISSUE["subject"], "Add GET /api/tasks/overdue and a Vue page that lists the overdue tasks.")
        folder = {"backend": "webservice", "frontend": None}
        captured["frontend_notes"] = {
            "folder_fullstack": self._bootstrap("foreign", folder, *fullstack),
            "folder_frontend_only": self._bootstrap("foreign", folder, *frontend_only),
        }
        with patch.dict(os.environ, {"NESTI_APP_MODE": "api"}):
            captured["frontend_notes"]["api_fullstack"] = self._bootstrap("separated", separated, *fullstack)
            captured["frontend_notes"]["api_frontend_only"] = self._bootstrap("separated", separated, *frontend_only)
        self.check("layout.json", _dump(captured))

    def test_repository_inventory(self) -> None:
        task = "Show the overdue tasks in Tasks.vue from /api/tasks."
        separated = {"backend": "webservice", "frontend": "frontend"}
        inventories = {
            f"separated_{scope}": nodes._repo_inventory(str(self.ws["separated"]), separated, scope, task)
            for scope in ("frontend", "fullstack")
        }
        inventories["root_spa_frontend"] = nodes._repo_inventory(
            str(self.ws["root_spa"]), {"backend": ".", "frontend": ".frontend"}, "frontend", task)
        self.check("inventory.json", _dump(inventories))

    def test_qdrant_lanes(self) -> None:
        scores = {"php": 0.9, "vue": 0.8, vector_store.PRACTICE_STACK: 0.75}
        lanes: dict[str, dict] = {}
        memory = vector_store.DocumentMemory.__new__(vector_store.DocumentMemory)
        memory._url, memory._collection_known = "http://qdrant.test", True

        class Embedder:
            def embed_query(self, text: str) -> list[float]:
                return [0.0]

        for stack in ("", "php", "vue", "fullstack"):
            queried: list[list] = []

            def query(vector: list[float], name: str, limit: int) -> list[dict]:
                queried.append([name, limit])
                return [{"stack": name, "score": scores.get(name, 0.5)}]

            with patch.object(vector_store.DocumentMemory, "available", new_callable=PropertyMock,
                              return_value=True), \
                    patch.object(vector_store, "get_embedder", return_value=Embedder()), \
                    patch.object(memory, "_query", side_effect=query):
                hits = memory.search("overdue tasks", stack=stack, limit=6)
            lanes[stack] = {"queried": queried, "merged": [hit["stack"] for hit in hits]}
        self.check("qdrant_lanes.json", _dump(lanes))

    def test_index_sources(self) -> None:
        self.check("index_sources.json", _dump(index_skills.iter_sources()))

    def test_template_hashes(self) -> None:
        hashes = {
            label: {path.relative_to(root).as_posix(): _sha256(path.read_bytes())
                    for path in sorted(root.rglob("*")) if path.is_file()}
            for label, root in TEMPLATE_ROOTS.items()
        }
        self.check("templates.json", _dump(hashes))


if __name__ == "__main__":
    unittest.main()
