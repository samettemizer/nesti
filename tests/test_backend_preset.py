"""Backend presets: parsing, application detection, layout and startup per NESTI_BACKEND."""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# Importing the CLI must not load operator credentials.
with patch("dotenv.load_dotenv"):
    import main as startup  # noqa: E402

import architecture_view  # noqa: E402
import backend_preset  # noqa: E402
import issue_domain  # noqa: E402
import project_boost  # noqa: E402
import project_layout  # noqa: E402

CARGO = """[package]
name = "webservice"

[dependencies]
laravel-rust = { version = "0.7", default-features = false, features = ["minijinja", "database-postgres"] }
serde_json = "1"
shared = { git = "https://example.com/shared.git" }
"""
VUE_PACKAGE = {"type": "module", "dependencies": {"vue": "^3.5.0", "primevue": "^5.0.0"}}
INERTIA_HANDLER = """use laravel::inertia::{self, Page, props};

pub async fn show() -> Page {
    inertia::render("Welcome", props! {})
}
"""


def backend(key: str):
    """Select the backend preset *key* for the duration of a ``with`` block."""
    return patch.dict(os.environ, {"NESTI_BACKEND": key})


def put(root: Path, rel: str, body: str | dict = "") -> None:
    """Write *body* (a dict as JSON) to *root*/*rel*."""
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body) if isinstance(body, dict) else body, encoding="utf-8")


class TempDirTestCase(unittest.TestCase):
    """A fresh temporary directory per test."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nesti-backend-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


class PresetParsingTests(unittest.TestCase):
    def test_empty_or_unset_is_php(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(backend_preset.current().key, "php")
        with backend(""):
            self.assertEqual(backend_preset.current().key, "php")

    def test_value_is_stripped_and_lowercased(self) -> None:
        with backend(" Rust "):
            self.assertEqual(backend_preset.current().key, "rust")

    def test_unknown_value_names_every_preset(self) -> None:
        with backend("go"), self.assertRaises(ValueError) as caught:
            backend_preset.current()
        self.assertEqual(str(caught.exception), "NESTI_BACKEND must be one of php, rust, got 'go'")


class DetectTests(TempDirTestCase):
    def test_detect_names_the_application_kind(self) -> None:
        for name, files, expected in (
            ("artisan", {"artisan": ""}, "php"),
            ("laravel", {"Cargo.toml": CARGO}, "rust"),
            ("string", {"Cargo.toml": '[dependencies]\nlaravel-rust = "0.7"\n'}, "rust"),
            ("renamed", {"Cargo.toml": '[dependencies]\nlaravel = { package = "laravel-rust", version = "0.7" }\n'},
             "rust"),
            ("both", {"artisan": "", "Cargo.toml": CARGO}, "php"),
            ("foreign", {"Cargo.toml": '[dependencies]\naxum = "1"\n'}, None),
            ("shadowed", {"Cargo.toml": '[dependencies]\nlaravel-rust = { package = "other" }\n'}, None),
            ("broken", {"Cargo.toml": "[dependencies\nlaravel-rust = "}, None),
            ("scalar", {"Cargo.toml": "dependencies = 1\n"}, None),
            ("empty", {"README.md": ""}, None),
        ):
            for rel, body in files.items():
                put(self.tmp / name, rel, body)
            with self.subTest(name=name):
                self.assertEqual(backend_preset.detect(self.tmp / name), expected)

    def test_a_string_dependency_becomes_a_table(self) -> None:
        put(self.tmp, "Cargo.toml", '[dependencies]\nlaravel-rust = "0.7"\n')
        self.assertEqual(backend_preset.laravel_dependency(self.tmp), {"version": "0.7"})
        self.assertEqual(backend_preset.database_driver(self.tmp), "")

    def test_database_driver_prefers_what_the_sandbox_can_run(self) -> None:
        for features, expected in (
            (["database-mysql", "database-sqlite", "database-postgres"], "postgres"),
            (["database-mysql", "database-sqlite"], "sqlite"),
            (["redis", "database-mysql"], "mysql"),
            (["redis"], ""),
        ):
            put(self.tmp, "Cargo.toml",
                f'[dependencies]\nlaravel-rust = {{ version = "0.7", features = {json.dumps(features)} }}\n')
            with self.subTest(features=features):
                self.assertEqual(backend_preset.database_driver(self.tmp), expected)


class LayoutTests(TempDirTestCase):
    def _resolve(self) -> dict:
        """The deterministic layout of the project; the LLM is never needed."""
        layout = project_layout.deterministic_layout(self.tmp)
        self.assertIsNotNone(layout, "the layout went to the LLM")
        project_layout.validate_layout(self.tmp, layout)
        return layout

    def test_rust_apps_resolve_without_an_llm(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        with backend("rust"):
            self.assertEqual(self._resolve(), {"backend": ".", "frontend": None})
        put(self.tmp, ".frontend/package.json", VUE_PACKAGE)
        with backend("rust"):
            self.assertEqual(self._resolve(), {"backend": ".", "frontend": ".frontend"})

    def test_the_rust_scaffold_layout_resolves_without_an_llm(self) -> None:
        put(self.tmp, "webservice/Cargo.toml", CARGO)
        put(self.tmp, "frontend/package.json", VUE_PACKAGE)
        with backend("rust"):
            self.assertEqual(self._resolve(), {"backend": "webservice", "frontend": "frontend"})

    def test_the_other_backend_kind_names_the_project_command(self) -> None:
        for folder, label in ((".", "the project root"), ("webservice", "webservice/")):
            for active, found, display, files in (
                ("php", "rust", "Laravel for Rust 0.7", {"Cargo.toml": CARGO}),
                ("rust", "php", "Laravel 13", {"artisan": "", "composer.json": {"require": {"php": "^8.4"}}}),
            ):
                root = self.tmp / f"{active}-{label.strip('/')}"
                for rel, body in files.items():
                    put(root / folder, rel, body)
                with self.subTest(folder=folder, active=active), backend(active), \
                        patch.object(project_layout.forge, "identity", return_value="github.com/acme/shop"), \
                        self.assertRaises(project_layout.LayoutError) as caught:
                    project_layout.deterministic_layout(root)
                self.assertEqual(
                    str(caught.exception),
                    f"the backend in {label} is {display}, but NESTI_BACKEND={active}; "
                    f"run: nesti /project set github.com/acme/shop backend {found}")

    def test_validate_layout_names_the_rust_marker(self) -> None:
        put(self.tmp, "api/Cargo.toml", '[dependencies]\naxum = "1"\n')
        for folder, message in ((".", "backend '.' but the root has no Cargo.toml requiring laravel-rust"),
                                ("api", "backend folder 'api' has no Cargo.toml requiring laravel-rust")):
            with self.subTest(folder=folder), backend("rust"), \
                    self.assertRaises(project_layout.LayoutError) as caught:
                project_layout.validate_layout(self.tmp, {"backend": folder, "frontend": None})
            self.assertEqual(str(caught.exception), message)

    def test_a_rust_app_with_its_own_pages_is_refused(self) -> None:
        for name, rel, body, reason in (
            ("stock", "vite.config.ts", "import react from '@vitejs/plugin-react';\n",
             "vite.config.ts uses @vitejs/plugin-react"),
            ("inertia", "src/http/handlers/welcome.rs", INERTIA_HANDLER,
             "src/http/handlers/welcome.rs renders its own pages"),
            ("middleware", "src/app.rs", "web.append(inertia::middleware(HandleInertiaRequests));\n",
             "src/app.rs renders its own pages"),
            ("route", "src/routes/web.rs", 'route.view("/", "home");\n', "src/routes/web.rs renders its own pages"),
            ("view", "src/http/handlers/home.rs", 'pub async fn show() -> laravel::Result<View> {\n    page()\n}\n',
             "src/http/handlers/home.rs renders its own pages"),
        ):
            put(self.tmp / name, "Cargo.toml", CARGO)
            put(self.tmp / name, rel, body)
            with self.subTest(name=name), backend("rust"), \
                    self.assertRaises(project_layout.UnsupportedProjectError) as caught:
                project_layout.deterministic_layout(self.tmp / name)
            self.assertEqual(caught.exception.reason, reason)

    def test_an_api_only_rust_app_is_accepted(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        put(self.tmp, "src/mail/welcome.rs", 'Content::new().view("mail.welcome")\n')
        put(self.tmp, "src/routes/web.rs", '// route.view("/", "home");\n')
        # An API whose own model is called Page returns JSON, not an Inertia page.
        put(self.tmp, "src/http/handlers/pages.rs",
            "pub async fn show(page: Page) -> laravel::Result<Json<Page>> {\n    Ok(Json(page))\n}\n\n"
            "async fn published(id: u64) -> laravel::Result<Page> {\n    Page::find(id).await\n}\n")
        with backend("rust"):
            self.assertEqual(self._resolve(), {"backend": ".", "frontend": None})

    def test_architecture_of_a_rust_app(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        for rel in ("src/http/mod.rs", "src/models/user.rs", "src/billing/mod.rs", "target/debug/build.rs"):
            put(self.tmp, rel)
        with backend("rust"):
            architecture = project_layout.scan_architecture(self.tmp, {"backend": ".", "frontend": None})
            page = architecture_view.render_page(
                {"project_path": str(self.tmp), "architecture": architecture},
                self.tmp / "architecture.html").read_text(encoding="utf-8")
            self.assertIsNone(issue_domain.domain_catalog(self.tmp))
        scan = architecture["backend"]
        self.assertEqual(scan["laravel"], "0.7")
        self.assertEqual(scan["packages"], {"laravel-rust": "0.7", "serde_json": "1", "shared": ""})
        self.assertEqual(scan["app_dirs"], ["billing", "http", "models"])
        self.assertEqual((scan["custom_dirs"], scan["style"]), (["billing"], "custom"))
        self.assertIn("`src/billing`", architecture["summary"][0])
        self.assertNotIn("target", [child["name"] for child in architecture["tree"]["children"]])
        self.assertIn("<tr><th>laravel-rust</th><td>0.7</td></tr>", page)
        self.assertNotIn("laravel/framework", page)

    def test_both_scans_return_the_same_facts(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        scans = {}
        for key in backend_preset.PRESETS:
            with backend(key):
                scans[key] = set(project_layout._scan_backend(self.tmp))
        self.assertEqual(scans["php"], scans["rust"])


class StartupTests(TempDirTestCase):
    def _main(self, value: str) -> int | None:
        """The exit code of a single run under *value*, stopped before any service is contacted."""
        with patch.dict(os.environ, {"NESTI_BACKEND": value, "NESTI_MEMORY_ENABLED": "false",
                                     "NESTI_APP_MODE": "", "NESTI_FRONTEND": ""}), \
                patch.dict(sys.modules, {"task_engine": SimpleNamespace(
                    TaskEngine=Mock(return_value=SimpleNamespace(run_once=lambda: True, close=lambda: None)))}), \
                patch.object(sys, "argv", ["main.py"]), patch.object(startup, "_setup_logging"), \
                patch.object(startup.signal, "signal"), patch.object(startup, "_warn_owner_token"), \
                patch.object(startup, "_prepare_project"), self.assertRaises(SystemExit) as caught:
            startup.main()
        return caught.exception.code

    def test_an_unknown_backend_stops_the_startup(self) -> None:
        with patch.object(startup.logger, "error") as error:
            self.assertEqual(self._main("go"), 1)
        self.assertIn("NESTI_BACKEND", str(error.call_args))

    def test_the_backend_preset_is_logged(self) -> None:
        with patch.object(startup.logger, "info") as info:
            self.assertEqual(self._main("rust"), 0)
        self.assertIn(call("Backend preset: %s (NESTI_BACKEND).", "rust"), info.call_args_list)

    def test_startup_boost_is_skipped_for_rust(self) -> None:
        boost = Mock()
        with backend("rust"), patch.object(project_layout, "project_root", return_value=self.tmp), \
                patch.object(project_layout, "ensure_layout", return_value={"mode": "backend-only"}), \
                patch.dict(sys.modules, {"project_boost": SimpleNamespace(run_boost=boost)}), \
                patch.object(startup.logger, "info") as info:
            startup._prepare_project(False, 1)
        boost.assert_not_called()
        info.assert_called_once_with("Laravel Boost is PHP only; startup Boost skipped for a Rust backend.")

    def test_boost_refuses_a_rust_project(self) -> None:
        with backend("rust"), patch.object(project_boost, "_ensure_boost") as ensure, \
                self.assertRaises(project_boost.BoostError) as caught:
            project_boost._boost(self.tmp, {"layout": {"backend": ".", "frontend": None}}, None, print)
        self.assertIn("Laravel Boost is a PHP package", str(caught.exception))
        ensure.assert_not_called()


if __name__ == "__main__":
    unittest.main()
