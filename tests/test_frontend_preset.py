"""Frontend presets: parsing, skill selection, stack detection, layout and prompts per NESTI_FRONTEND."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import architecture_view  # noqa: E402
import frontend_preset  # noqa: E402
import issue_domain  # noqa: E402
import issue_scope  # noqa: E402
import project_boost  # noqa: E402
import project_layout  # noqa: E402
import prompt_builder  # noqa: E402
import skill_catalog  # noqa: E402
from docker_runner import DockerRunner  # noqa: E402
from graph import nodes  # noqa: E402
from graph import tools  # noqa: E402
from scripts import index_skills  # noqa: E402

GOLDEN = REPO / "tests" / "fixtures" / "primevue_golden"
GOLDEN_TEXTS = tuple(json.loads((GOLDEN / "select_skills.json").read_text(encoding="utf-8")))
PRESET_KEYS = ("primevue", "react-mantine")

# (issue text, primevue first URL ending, react-mantine first URL ending)
ALIAS_TABLE = (
    ("Open a dialog to edit the task", "/components/dialog.md", "/llms/core-modal.md"),
    ("Confirm dialog before deleting", "/components/confirmdialog.md", "/llms/x-modals.md"),
    ("Show a toast when the task is saved", "/components/toast.md", "/llms/x-notifications.md"),
    ("List the tasks in a data table", "/components/datatable.md", "react-mantine/crud-table.md"),
    ("Pick the due date with a date picker", "/components/datepicker.md", "/llms/dates-date-picker-input.md"),
    ("Add a toggle switch for is_done", "/components/toggleswitch.md", "/llms/core-switch.md"),
    ("Choose the assignee from a dropdown", "/components/select.md", "/llms/core-select.md"),
)

REACT_PACKAGE = {"type": "module", "dependencies": {"react": "^19.2.0", "@mantine/core": "9.9.0"}}
VUE_PACKAGE = {"type": "module", "dependencies": {"vue": "^3.5.0", "primevue": "^5.0.0"}}
USER_MODEL = """<?php

namespace App\\Models;

use Illuminate\\Database\\Eloquent\\Factories\\HasFactory;
use Illuminate\\Foundation\\Auth\\User as Authenticatable;
use Illuminate\\Notifications\\Notifiable;

class User extends Authenticatable
{
    use HasFactory, Notifiable;
}
"""
DATABASE_SEEDER = """<?php

namespace Database\\Seeders;

use Illuminate\\Database\\Seeder;

class DatabaseSeeder extends Seeder
{
    public function run(): void
    {
    }
}
"""


def preset(key: str):
    """Select the frontend preset *key* for the duration of a ``with`` block."""
    return patch.dict(os.environ, {"NESTI_FRONTEND": key})


def put(root: Path, rel: str, body: str | dict = "") -> None:
    """Write *body* (a dict as JSON) to *root*/*rel*."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body) if isinstance(body, dict) else body, encoding="utf-8")


class TempDirTestCase(unittest.TestCase):
    """A fresh temporary directory per test."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nesti-preset-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


class PresetParsingTests(unittest.TestCase):
    def test_empty_or_unset_is_primevue(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(frontend_preset.current().key, "primevue")
        with preset(""):
            self.assertEqual(frontend_preset.current().key, "primevue")

    def test_value_is_stripped_and_lowercased(self) -> None:
        with preset(" React-Mantine "):
            self.assertEqual(frontend_preset.current().key, "react-mantine")

    def test_unknown_value_names_every_preset(self) -> None:
        with preset("angular"), self.assertRaises(ValueError) as caught:
            frontend_preset.current()
        self.assertEqual(str(caught.exception),
                         "NESTI_FRONTEND must be one of primevue, react-mantine, got 'angular'")

    def test_preset_paths_exist(self) -> None:
        for key, value in frontend_preset.PRESETS.items():
            for folder in (value.starter_dir / "base", value.topup_dir, value.boost_skill_dir):
                self.assertTrue(folder.is_dir(), f"{key}: {folder}")
            for name in value.topup_files:
                self.assertTrue((value.topup_dir / name).is_file(), f"{key}: {name}")


class SkillSelectionTests(unittest.TestCase):
    def test_cross_preset_alias_resolution(self) -> None:
        for text, primevue, mantine in ALIAS_TABLE:
            for key, ending in (("primevue", primevue), ("react-mantine", mantine)):
                with self.subTest(text=text, preset=key), preset(key):
                    skills = skill_catalog.select_skills(text, max_topic_docs=0, max_practice_docs=0)
                    self.assertTrue(skills)
                    self.assertTrue(skills[0].url.endswith(ending), skills[0].url)

    def test_presets_never_mix_docs(self) -> None:
        for text in GOLDEN_TEXTS:
            with self.subTest(text=text):
                with preset("react-mantine"):
                    urls = [s.url for s in skill_catalog.select_skills(text)]
                    self.assertFalse([u for u in urls if "primevue.dev" in u])
                with preset("primevue"):
                    urls = [s.url for s in skill_catalog.select_skills(text)]
                    self.assertFalse([u for u in urls if "mantine.dev" in u or "react-mantine/" in u])

    def test_catalog_status_per_preset(self) -> None:
        with preset("react-mantine"):
            status = skill_catalog.catalog_status()
        self.assertEqual(status["mantine_version"], "9.9.0")
        self.assertGreaterEqual(status["components"], 150)
        self.assertNotIn("primevue_version", status)
        with preset("primevue"):
            self.assertEqual(skill_catalog.catalog_status(),
                             json.loads((GOLDEN / "catalog_status.json").read_text(encoding="utf-8")))

    def test_mantine_practice_replaces_the_neutral_one(self) -> None:
        text = "improve the visual design and typography"
        for key, path in (("react-mantine", "practices/react-mantine/frontend-design.md"),
                          ("primevue", "practices/frontend-design.md")):
            with self.subTest(preset=key), preset(key):
                skills = skill_catalog.select_skills(text, max_component_docs=0, max_topic_docs=0)
                self.assertTrue(skills)
                self.assertTrue(skills[0].url.endswith(path), skills[0].url)

    def test_practice_replacement_keeps_registry_order(self) -> None:
        registry = skill_catalog.load_registry()
        neutral = [d["slug"] for d in registry["practices"]["documents"]]
        with preset("react-mantine"):
            mantine = skill_catalog.effective_practices(registry)
        self.assertEqual(len(mantine), len(neutral))
        for slug, document in zip(neutral, mantine):
            self.assertIn(document["slug"], (slug, f"{slug}-mantine"))
        self.assertIn("frontend-design-mantine", [d["slug"] for d in mantine])

    def test_index_only_other_frontend_corpus_is_refused(self) -> None:
        with preset("react-mantine"), patch.object(index_skills, "load_dotenv"), \
                patch.object(index_skills, "get_document_memory") as memory:
            self.assertEqual(index_skills.main(["--only", "primevue"]), 1)
        memory.assert_not_called()

    def test_index_sources_follow_the_preset(self) -> None:
        with preset("react-mantine"):
            sources = index_skills.iter_sources("mantine")
        self.assertTrue(sources)
        self.assertEqual({(s["source"], s["stack"]) for s in sources}, {("mantine", "react")})


class StackDetectionTests(TempDirTestCase):
    def _fullstack(self) -> Path:
        put(self.tmp, "webservice/artisan")
        put(self.tmp, "webservice/composer.json", {"require": {"php": "^8.4"}})
        put(self.tmp, "frontend/package.json", REACT_PACKAGE)
        put(self.tmp, "frontend/src/App.tsx", "export default function App() { return null; }\n")
        put(self.tmp, "frontend/node_modules/vendor/Widget.tsx")
        return self.tmp

    def test_react_change_runs_the_frontend_layers_under_react_mantine(self) -> None:
        root = self._fullstack()
        with preset("react-mantine"):
            result = tools.tool_detect_stack(str(root), ["frontend/src/pages/Tasks.tsx"], "webservice", "frontend")
        self.assertTrue(result["success"], result)
        detected = result["result"]
        self.assertEqual(detected["stack"], "fullstack")
        self.assertIs(detected["run_frontend"], True)
        self.assertIs(detected["run_phpunit"], False)
        self.assertEqual(detected["vue_files"], ["frontend/src/App.tsx"])

    def test_react_files_are_not_a_frontend_under_primevue(self) -> None:
        root = self._fullstack()
        with preset("primevue"):
            detected = tools.tool_detect_stack(
                str(root), ["frontend/src/pages/Tasks.tsx"], "webservice", "frontend")["result"]
        self.assertIs(detected["run_frontend"], False)
        self.assertIs(detected["run_phpunit"], True)

    def test_frontend_only_react_workspace(self) -> None:
        put(self.tmp, "frontend/package.json", REACT_PACKAGE)
        put(self.tmp, "frontend/src/App.jsx", "export default function App() { return null; }\n")
        with preset("react-mantine"):
            detected = tools.tool_detect_stack(
                str(self.tmp), ["frontend/src/App.jsx"], "webservice", "frontend")["result"]
        self.assertEqual(detected["stack"], "react")
        self.assertIs(detected["run_frontend"], True)
        self.assertIs(detected["run_phpunit"], False)

    def test_override_accepts_the_preset_stack_only(self) -> None:
        root = self._fullstack()
        with preset("react-mantine"), patch.dict(os.environ, {"NESTI_STACK": "react"}):
            self.assertEqual(tools.tool_detect_stack(str(root), None, "webservice", "frontend")
                             ["result"]["stack"], "react")
        with preset("react-mantine"), patch.dict(os.environ, {"NESTI_STACK": "vue"}):
            self.assertFalse(tools.tool_detect_stack(str(root), None, "webservice", "frontend")["success"])


class LayoutTests(TempDirTestCase):
    def test_is_spa_needs_every_preset_package(self) -> None:
        for name, package, expected in (
            ("mantine", REACT_PACKAGE, True),
            ("react", {"dependencies": {"react": "^19.2.0"}}, False),
            ("vue", VUE_PACKAGE, False),
        ):
            put(self.tmp, f"{name}/package.json", package)
            with self.subTest(name=name), preset("react-mantine"):
                self.assertIs(project_layout._is_spa(self.tmp / name), expected)

    def test_validate_layout_names_the_react_packages(self) -> None:
        put(self.tmp, "webservice/artisan")
        put(self.tmp, "webservice/composer.json", {"require": {"php": "^8.4"}})
        put(self.tmp, "frontend/package.json", VUE_PACKAGE)
        with preset("react-mantine"), self.assertRaises(project_layout.LayoutError) as caught:
            project_layout.validate_layout(self.tmp, {"backend": "webservice", "frontend": "frontend"})
        self.assertIn("does not depend on react and @mantine/core", str(caught.exception))

    def test_layout_words_name_the_react_spa(self) -> None:
        with preset("react-mantine"):
            system = project_layout._layout_system_prompt()
            summary = project_layout._summary(
                "webservice", "frontend", {"style": "laravel"},
                {"packages": {**REACT_PACKAGE["dependencies"], "react-router": "^8.5.0"}, "typescript": True})
            empty = project_layout._summary(None, None, None, None)
        self.assertIn("one separate React + Mantine single-page application folder", system)
        self.assertIn("frontend is a React + Mantine SPA", system)
        self.assertNotIn("Vue", system)
        self.assertIn("The frontend is a separate React + Mantine SPA in `frontend/` "
                      "(react ^19.2.0, @mantine/core 9.9.0, TypeScript, react-router).", summary)
        self.assertIn("the Mantine starter SPA in frontend/", empty[0])

    def test_boost_and_architecture_page_name_the_react_spa(self) -> None:
        record = {
            "mode": "separated",
            "project_path": str(self.tmp),
            "layout": {"backend": "webservice", "frontend": "frontend"},
            "architecture": {"frontend": {"path": "frontend", "typescript": True, "packages": {
                "react": "^19.2.0", "@mantine/core": "9.9.0", "react-router": "^8.5.0", "vue": "^3.5.0"}}},
        }
        with preset("react-mantine"):
            rule = project_boost._architecture_rule(record)
            page = architecture_view.render_page(record, self.tmp / "architecture.html").read_text(encoding="utf-8")
            skill = (frontend_preset.current().boost_skill_dir / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Frontend (React + Mantine SPA): `frontend/` "
                      "(react ^19.2.0, @mantine/core 9.9.0, react-router ^8.5.0, TypeScript).", rule)
        self.assertIn("never put React/JS/CSS into the backend", rule)
        for name in ("@mantine/core", "react-router"):
            self.assertIn(name, page)
        self.assertNotIn("^3.5.0", page)
        self.assertIn("React 19 + Mantine", skill)


class StarterKitTests(TempDirTestCase):
    def _app(self, roles: bool) -> Path:
        require = {"php": "^8.4", "laravel/sanctum": "^4.0"}
        if roles:
            require["spatie/laravel-permission"] = "^6.0"
            put(self.tmp, "database/migrations/2026_01_01_000001_create_permission_tables.php", "<?php\n")
        put(self.tmp, "artisan")
        put(self.tmp, "composer.json", {"require": require})
        put(self.tmp, "app/Models/User.php", USER_MODEL)
        put(self.tmp, "database/seeders/DatabaseSeeder.php", DATABASE_SEEDER)
        put(self.tmp, "database/migrations/2026_01_01_000000_create_personal_access_tokens_table.php", "<?php\n")
        put(self.tmp, "routes/api.php", "<?php\n\nuse Illuminate\\Support\\Facades\\Route;\n")
        return self.tmp

    def _run(self, roles: bool) -> dict:
        root = self._app(roles)
        with preset("react-mantine"), patch.object(DockerRunner, "run_starter_install",
                                                   side_effect=AssertionError("no sandbox expected")):
            return tools.tool_starter_kit(str(root), ".", "frontend")

    def test_starter_without_roles(self) -> None:
        result = self._run(roles=False)
        self.assertTrue(result["success"], result)
        spa = self.tmp / "frontend"
        self.assertTrue((spa / "src/pages/Users.tsx").is_file())
        self.assertFalse((spa / "src/pages/Roles.tsx").exists())
        self.assertFalse(list(spa.rglob("*.vue")))
        self.assertIn("Mantine starter SPA in frontend/", result["result"]["reason"])

    def test_starter_with_roles_overlay(self) -> None:
        result = self._run(roles=True)
        self.assertTrue(result["success"], result)
        spa = self.tmp / "frontend"
        self.assertEqual(result["result"]["variant"], "spatie")
        self.assertTrue((spa / "src/pages/Roles.tsx").is_file())
        self.assertIn("roles", (spa / "src/router/index.tsx").read_text(encoding="utf-8"))
        self.assertIn("frontend/src/pages/Roles.tsx", result["result"]["files"])


class PackageMergeTests(TempDirTestCase):
    def test_added_mantine_packages_follow_the_spa_core_version(self) -> None:
        put(self.tmp, "package.json", {"type": "module", "dependencies": {"react": "^19.0.0", "@mantine/core": "8.3.1"}})
        with preset("react-mantine"):
            tools._merge_package_json(str(self.tmp))
        data = json.loads((self.tmp / "package.json").read_text(encoding="utf-8"))
        mantine = {k: v for k, v in data["dependencies"].items() if k.startswith("@mantine/")}
        self.assertEqual(set(mantine.values()), {"8.3.1"})
        self.assertGreater(len(mantine), 1)
        self.assertEqual(data["dependencies"]["react"], "^19.0.0")
        self.assertEqual(data["devDependencies"]["@playwright/test"], "1.50.0")

    def test_new_spa_gets_the_preset_mantine_version(self) -> None:
        put(self.tmp, "package.json", {"type": "module"})
        with preset("react-mantine"):
            tools._merge_package_json(str(self.tmp))
        data = json.loads((self.tmp / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(data["dependencies"]["@mantine/hooks"], "9.9.0")


class InventoryTests(TempDirTestCase):
    def test_extensionless_react_import_brings_its_test(self) -> None:
        put(self.tmp, "artisan")
        put(self.tmp, ".frontend/package.json", REACT_PACKAGE)
        put(self.tmp, ".frontend/src/pages/Tasks.tsx", "export default function Tasks() { return null; }\n")
        put(self.tmp, ".frontend/src/pages/Other.tsx", "export default function Other() { return null; }\n")
        own = "import Tasks from '../Tasks';\nconst ownSpec = true;\n"
        other = "import Other from '../Other';\nconst otherSpec = true;\n"
        put(self.tmp, ".frontend/src/pages/__tests__/Tasks.spec.tsx", own)
        put(self.tmp, ".frontend/src/pages/__tests__/Other.spec.tsx", other)
        layout = {"backend": ".", "frontend": ".frontend"}
        with preset("react-mantine"):
            inventory = nodes._repo_inventory(
                str(self.tmp), layout, "frontend", "Filter .frontend/src/pages/Tasks.tsx")
        self.assertIn(own, inventory)
        self.assertNotIn(other, inventory)


class IssueTextTests(unittest.TestCase):
    def test_react_signals_only_under_react_mantine(self) -> None:
        text = "Rename the heading in the React Tasks.tsx file"
        with preset("react-mantine"):
            decision = issue_scope.classify_issue(text, "")
        self.assertEqual(decision.scope, "frontend")
        self.assertIn("React", decision.frontend)
        self.assertIn(".tsx/.jsx file", decision.frontend)
        with preset("primevue"):
            self.assertNotIn("React", issue_scope.classify_issue(text, "").frontend)

    def test_react_file_is_not_a_route(self) -> None:
        text = "Change /src/pages/Tasks.tsx"
        with preset("react-mantine"):
            self.assertEqual(issue_domain.route_paths(text), [])
        with preset("primevue"):
            self.assertEqual(issue_domain.route_paths(text), ["/src/pages/Tasks.tsx"])


class PromptTests(unittest.TestCase):
    LAYOUT = {"backend": "webservice", "frontend": "frontend",
              "spa_versions": {"react": "^19.2.0", "@mantine/core": "9.9.0"}, "domain_repositories": False}
    ISSUE = {"iid": 7, "title": "Show tasks", "description": "List the tasks in a data table."}

    def test_react_mantine_prompts(self) -> None:
        with preset("react-mantine"):
            code_system, _ = prompt_builder.build_code_prompt(
                self.ISSUE, "plan", scope="frontend", layout=self.LAYOUT)
            plan_system, _ = prompt_builder.build_plan_prompt(self.ISSUE, scope="frontend", layout=self.LAYOUT)
        self.assertEqual(code_system.count("from @testing-library/react"), 1)
        self.assertIn("never from @testing-library/react", code_system)
        self.assertIn("MANTINE SPA", code_system)
        for word in ("PrimeVue", ".vue", "@vue/"):
            self.assertNotIn(word, code_system)
        self.assertIn("Issue vocabulary → Mantine:", plan_system)

    def test_primevue_plan_has_no_vocabulary_hint(self) -> None:
        with preset("primevue"):
            plan_system, _ = prompt_builder.build_plan_prompt(self.ISSUE, scope="frontend", layout=self.LAYOUT)
        self.assertNotIn("Issue vocabulary", plan_system)


if __name__ == "__main__":
    unittest.main()
