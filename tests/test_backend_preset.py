"""Backend presets: detection, layout, startup, the Rust sandbox, tools, starter kit, prompts per NESTI_BACKEND."""

import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import docker
import requests

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# Importing these entry points must not load operator credentials.
with patch("dotenv.load_dotenv"):
    import main as startup  # noqa: E402
    from scripts import preflight  # noqa: E402

import architecture_view  # noqa: E402
import auth_profile  # noqa: E402
import backend_preset  # noqa: E402
import docker_runner  # noqa: E402
import frontend_preset  # noqa: E402
import issue_domain  # noqa: E402
import issue_scope  # noqa: E402
import layer_output  # noqa: E402
import project_boost  # noqa: E402
import project_layout  # noqa: E402
import prompt_builder  # noqa: E402
import rust_runner  # noqa: E402
import starter_kit  # noqa: E402
from docker_runner import DockerRunner  # noqa: E402
from graph import nodes, tools  # noqa: E402
from rust_runner import RustRunner  # noqa: E402
from skill_loader import Skill  # noqa: E402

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
        self.assertNotIn("nesti /boost", page)

    def test_the_layout_listing_skips_the_cargo_build_folder(self) -> None:
        put(self.tmp, "target/debug/build.rs")
        put(self.tmp, "api/Cargo.toml", CARGO)
        put(self.tmp, "api/target/debug/build.rs")
        with backend("rust"):
            listing = project_layout._listing(self.tmp)
        self.assertNotIn("$ ls -A target", listing)
        self.assertTrue(listing.endswith("$ ls -A api\nCargo.toml"), listing)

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


class FakeDocker:
    """A Docker client that records every container and network it starts and removes."""

    def __init__(self, exit_code: int = 0, error: Exception | None = None) -> None:
        self.runs: list[dict] = []
        self.sql: list[str] = []
        self.live: set[str] = set()
        self.exit_code, self.error = exit_code, error
        self.containers = SimpleNamespace(run=self._run, get=self._container)
        self.networks = SimpleNamespace(create=self._create)

    def _run(self, **kwargs) -> SimpleNamespace:
        self.runs.append(kwargs)
        name = kwargs.get("name", "sandbox")
        self.live.add(name)
        return self._container(name)

    def _container(self, name: str) -> SimpleNamespace:
        return SimpleNamespace(wait=self._wait, logs=lambda **_: b"test result", exec_run=self._exec,
                               remove=lambda **_: self.live.discard(name))

    def _wait(self, timeout: int) -> dict:
        if self.error:
            raise self.error
        return {"StatusCode": self.exit_code}

    def _exec(self, cmd: list[str]) -> SimpleNamespace:
        self.sql += [part for part in cmd if part.startswith("CREATE ")]
        return SimpleNamespace(exit_code=0, output=b"")

    def _create(self, name: str, **_) -> SimpleNamespace:
        self.live.add(name)
        return SimpleNamespace(name=name, remove=lambda: self.live.discard(name))


class RustRunnerTests(TempDirTestCase):
    def _run(self, features: list[str], client: FakeDocker, **env: str) -> tuple[bool, str]:
        put(self.tmp, "Cargo.toml",
            f'[dependencies]\nlaravel-rust = {{ version = "0.7", features = {json.dumps(features)} }}\n')
        with patch.dict(os.environ, env), patch.object(docker, "from_env", return_value=client):
            return rust_runner.RustRunner().run_tests(str(self.tmp))

    def test_postgres_app_runs_against_its_own_sidecar(self) -> None:
        client = FakeDocker()
        self.assertEqual(self._run(["database-postgres"], client, DOCKER_SANDBOX_RUST_IMAGE="custom-rust"),
                         (True, "test result"))
        sidecar, sandbox = client.runs
        self.assertEqual((sidecar["image"], sandbox["image"]), ("postgres:18-alpine", "custom-rust"))
        self.assertEqual(sandbox["command"], rust_runner._TEST_COMMAND)
        self.assertEqual(list(sandbox["environment"]), ["DATABASE_URL"])
        self.assertRegex(sandbox["environment"]["DATABASE_URL"],
                         rf"^postgres://nesti:[0-9a-f]{{32}}@{sidecar['name']}:5432/testing$")
        self.assertRegex(client.sql[0], r"^CREATE ROLE \"nesti\" LOGIN CREATEDB PASSWORD '[0-9a-f]{32}'$")
        self.assertEqual(client.live, set())

    def test_nothing_survives_a_failure_or_a_timeout(self) -> None:
        for client, output in (
            (FakeDocker(exit_code=101), "test result"),
            (FakeDocker(error=requests.exceptions.ReadTimeout("t")), "cargo-test container timed out after 7s."),
        ):
            with self.subTest(output=output):
                self.assertEqual(self._run(["database-postgres"], client, DOCKER_SANDBOX_RUST_TIMEOUT="7"),
                                 (False, output))
                self.assertEqual(len(client.runs), 2)
                self.assertEqual(client.live, set())

    def test_other_databases_start_no_sidecar(self) -> None:
        sqlite = {"DB_CONNECTION": "sqlite", "DATABASE_URL": "sqlite:///tmp/nesti.sqlite?mode=rwc"}
        for features, environment in ((["database-sqlite"], sqlite), (["redis"], None)):
            client = FakeDocker()
            with self.subTest(features=features):
                self.assertTrue(self._run(features, client)[0])
                self.assertEqual([run["environment"] for run in client.runs], [environment])

    def test_a_mysql_only_app_is_refused(self) -> None:
        client = FakeDocker()
        self.assertEqual(self._run(["database-mysql"], client), (False, rust_runner.MYSQL_UNSUPPORTED))
        self.assertEqual(client.runs, [])

    def test_the_php_sidecar_is_unchanged(self) -> None:
        put(self.tmp, "phpunit.xml", '<phpunit><php><env name="DB_CONNECTION" value="pgsql"/></php></phpunit>')
        client = FakeDocker()
        with patch.object(docker, "from_env", return_value=client):
            docker_runner.DockerRunner().run_tests(str(self.tmp))
        self.assertEqual(client.runs[0]["image"], "postgres:15")
        self.assertRegex(client.sql[0], r"^CREATE ROLE \"testing\" LOGIN PASSWORD '[0-9a-f]{32}'$")

    def test_the_dockerfile_matches_the_runner_and_the_release(self) -> None:
        lines = (REPO / "Dockerfile.sandbox.rust").read_text(encoding="utf-8").splitlines()
        cmd = next(line for line in lines if line.startswith("CMD "))
        self.assertEqual(json.loads(cmd[4:]), rust_runner._TEST_COMMAND)
        self.assertIn(f"ARG LARAVEL_RUST={backend_preset.RUST_RELEASE}", lines)

    def test_cargo_noise_is_dropped_and_errors_stay(self) -> None:
        output = "\n".join((
            "    Updating crates.io index", "     Locking 412 packages to latest compatible versions",
            "      Adding axum v0.8.1 (available: v0.9.0)", " Downloading crates ...",
            "  Downloaded wasi v0.11.1+wasi-snapshot-preview1", "  Downloaded 381 crates (41.2MiB) in 1.86s",
            "   Compiling serde_json v1.0.140", "    Checking webservice v0.1.0 (/app)",
            "error[E0425]: cannot find value `foo` in this scope", " --> src/routes/api.rs:5:9",
            "error: could not compile `webservice` (lib) due to 1 previous error",
        ))
        self.assertEqual(layer_output.condense(output, 2000), "\n".join(output.splitlines()[-3:]))

    def test_failure_text_that_looks_like_cargo_output_stays(self) -> None:
        output = "\n".join((
            "  Downloading invoice 42 failed: storage returned 404", "Downloaded 0 files, expected 3",
            "Downloaded 3 crates, expected 4", "Checking api v2 returned 500", "Compiling template v1.0 failed",
            "Adding coupon v1.2.3 failed", "Locking 2 packages failed: already locked",
            "Updating crates.io index failed",
        ))
        self.assertEqual(layer_output.condense(output, 2000), output)

    def test_preflight_needs_the_rust_image_only_for_a_rust_backend(self) -> None:
        for key in backend_preset.PRESETS:
            client = Mock()
            with self.subTest(backend=key), backend(key), patch.object(docker, "from_env", return_value=client), \
                    patch.object(preflight, "print", create=True), \
                    patch.dict(os.environ, {"DOCKER_SANDBOX_RUST_IMAGE": "custom-rust"}):
                preflight.check_docker()
            self.assertEqual(call("custom-rust") in client.images.get.call_args_list, key == "rust")

    def test_preflight_names_the_build_command_of_a_missing_image(self) -> None:
        for missing, hint in (("custom-rust", "docker compose --profile rust build nesti-sandbox-rust"),
                              ("custom-php", "the matching Dockerfile")):
            def get(image: str, missing: str = missing) -> None:
                if image == missing:
                    raise docker.errors.ImageNotFound(image)

            client = Mock()
            client.images.get.side_effect = get
            with self.subTest(missing=missing), backend("rust"), \
                    patch.object(docker, "from_env", return_value=client), \
                    patch.object(preflight, "print", create=True) as printed, \
                    patch.dict(os.environ, {"DOCKER_SANDBOX_RUST_IMAGE": "custom-rust",
                                            "DOCKER_SANDBOX_PHP_IMAGE": "custom-php"}), \
                    self.assertRaises(SystemExit):
                preflight.check_docker()
            self.assertIn(hint, str(printed.call_args_list))


class StackDetectionTests(TempDirTestCase):
    def _detect(self, written: list[str] | None, **env: str) -> dict:
        put(self.tmp, "webservice/Cargo.toml", CARGO)
        put(self.tmp, "webservice/src/routes/api.rs")
        put(self.tmp, "frontend/package.json", VUE_PACKAGE)
        put(self.tmp, "frontend/src/App.vue", "<template><div /></template>")
        with backend("rust"), patch.dict(os.environ, {"NESTI_FRONTEND": "primevue", "NESTI_STACK": "auto", **env}):
            return tools.tool_detect_stack(str(self.tmp), written, "webservice", "frontend")

    def test_the_change_selects_the_layers(self) -> None:
        for written, cargo, spa in (
            (["webservice/src/http/handlers/posts.rs"], True, False),
            (["webservice/src/routes/api.rs"], True, False),
            (["frontend/src/App.vue"], False, True),
            (["webservice/Cargo.toml", "frontend/src/App.vue"], True, True),
            (["README.md"], False, False),
            ([], True, False),
            (None, True, True),
        ):
            with self.subTest(written=written):
                detected = self._detect(written)["result"]
                self.assertEqual((detected["run_phpunit"], detected["run_frontend"]), (cargo, spa))
                self.assertEqual(detected["stack"], "fullstack")
                self.assertIs(detected["has_php"], False)
                self.assertIs(detected["is_laravel"], True)
                self.assertIs(detected["has_api_routes"], True)
                self.assertIs(detected["run_openapi"], False)

    def test_a_backend_only_repository_is_the_rust_stack(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        with backend("rust"), patch.dict(os.environ, {"NESTI_STACK": "auto"}):
            detected = tools.tool_detect_stack(str(self.tmp), ["src/http/handlers/posts.rs"])["result"]
        self.assertEqual((detected["stack"], detected["run_phpunit"]), ("rust", True))

    def test_the_stack_can_be_pinned_to_the_active_backend_only(self) -> None:
        self.assertEqual(self._detect(None, NESTI_STACK="rust")["result"]["stack"], "rust")
        self.assertFalse(self._detect(None, NESTI_STACK="php")["success"])


class RustToolTests(TempDirTestCase):
    """The tools that branch on the application kind; no container ever starts."""

    def setUp(self) -> None:
        super().setUp()
        for runner, method in ((DockerRunner, "run_bootstrap"), (DockerRunner, "run_scramble_install"),
                               (DockerRunner, "run_openapi_export"), (DockerRunner, "run_app_facts")):
            patcher = patch.object(runner, method, side_effect=AssertionError(f"{method} must not run"))
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(docker, "from_env")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_rust_app_is_never_scaffolded_over(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        for key in backend_preset.PRESETS:
            with self.subTest(backend=key), backend(key), \
                    patch.object(RustRunner, "run_bootstrap", side_effect=AssertionError("no scaffold")):
                result = tools.tool_laravel_bootstrap(str(self.tmp))
            self.assertEqual(result["result"], {"created": False, "mode": "top-up",
                                                "reason": "already fully wired", "output": ""})
        self.assertEqual([path.name for path in self.tmp.iterdir()], ["Cargo.toml"])

    def test_an_existing_app_gets_only_its_spa_topped_up(self) -> None:
        put(self.tmp, "webservice/Cargo.toml", CARGO)
        put(self.tmp, "frontend/package.json", VUE_PACKAGE)
        with backend("rust"), patch.dict(os.environ, {"NESTI_FRONTEND": "primevue"}):
            result = tools.tool_laravel_bootstrap(str(self.tmp / "webservice"), str(self.tmp / "frontend"))["result"]
        self.assertIn("frontend/vitest.config.js", result["reason"])
        self.assertTrue((self.tmp / "frontend/playwright.config.js").is_file())
        self.assertEqual([path.name for path in (self.tmp / "webservice").iterdir()], ["Cargo.toml"])

    def test_an_empty_folder_gets_the_rust_scaffold(self) -> None:
        def scaffold(_runner, path: str) -> tuple[bool, str]:
            put(Path(path), "Cargo.toml", CARGO)
            return True, "copied"

        with backend("rust"), patch.object(RustRunner, "run_bootstrap", scaffold):
            result = tools.tool_laravel_bootstrap(str(self.tmp / "webservice"))
        self.assertEqual(result["result"], {
            "created": True, "mode": "scaffold", "output": "copied",
            "reason": "API-only Laravel for Rust 0.7.0 skeleton scaffolded"})
        with backend("rust"), patch.object(RustRunner, "run_bootstrap", return_value=(True, "nothing")):
            self.assertFalse(tools.tool_laravel_bootstrap(str(self.tmp / "other"))["success"])

    def test_a_foreign_folder_is_refused_untouched(self) -> None:
        mysql = CARGO.replace("database-postgres", "database-mysql")
        for name, files, domain, error in (
            ("composer", {"composer.json": {}}, False, "not a Laravel for Rust app and not greenfield"),
            ("artisan", {"artisan": ""}, False, "not a Laravel for Rust app and not greenfield"),
            ("cargo", {"Cargo.toml": '[dependencies]\naxum = "1"\n'}, False,
             "not a Laravel for Rust app and not greenfield"),
            ("mysql", {"Cargo.toml": mysql}, False, rust_runner.MYSQL_UNSUPPORTED),
            ("domain", {}, True, "the domain focused blank project is PHP only"),
        ):
            for rel, body in files.items():
                put(self.tmp / name, rel, body)
            with self.subTest(name=name), backend("rust"), \
                    patch.object(RustRunner, "run_bootstrap", side_effect=AssertionError("no scaffold")):
                result = tools.tool_laravel_bootstrap(str(self.tmp / name), domain_focused=domain)
            self.assertEqual((result["success"], result.get("error")), (False, error))

    def test_the_application_kind_picks_the_test_runner(self) -> None:
        put(self.tmp / "rust", "Cargo.toml", CARGO)
        put(self.tmp / "php", "artisan")
        put(self.tmp / "broken", "Cargo.toml", "[package\n")
        with patch.object(DockerRunner, "run_tests", return_value=(True, "phpunit")), \
                patch.object(RustRunner, "run_tests", return_value=(True, "cargo")):
            for active, folder, expected in (("php", "rust", "cargo"), ("rust", "php", "phpunit"),
                                             ("rust", "broken", "cargo"), ("php", "broken", "phpunit")):
                with self.subTest(active=active, folder=folder), backend(active):
                    result = tools.tool_docker_run_tests(str(self.tmp / folder))["result"]
                    self.assertEqual(result["output"], expected)

    def test_the_php_only_tools_answer_without_a_container(self) -> None:
        put(self.tmp, "Cargo.toml", CARGO)
        self.assertEqual(tools.tool_app_facts(str(self.tmp))["result"],
                         {"facts": "", "tables": 0, "reason": "Laravel Boost is PHP only"})
        exported = tools.tool_openapi_export(str(self.tmp))
        self.assertFalse(exported["success"])
        self.assertIn("no OpenAPI export", exported["error"])

    def test_a_greenfield_run_posts_no_scaffold_question(self) -> None:
        with backend("rust"), patch.object(nodes, "tool_issue_scaffold_answer") as answer, \
                patch.object(nodes, "tool_issue_ask_scaffold") as ask, \
                self.assertLogs(nodes.logger, "INFO") as logs:
            self.assertEqual(nodes._scaffold_choice({"issue_id": 7}), {"scaffold": "default"})
        answer.assert_not_called()
        ask.assert_not_called()
        self.assertEqual(len(logs.output), 1)
        self.assertRegex(logs.output[0], r"SCAFFOLD: default · .* · Laravel for Rust has one blank project$")


class RustStarterKitTests(TempDirTestCase):
    def _scaffold(self) -> Path:
        shutil.copytree(starter_kit.RUST_TEMPLATES / "scaffold", self.tmp / "webservice")
        put(self.tmp, "webservice/src/models/user.rs")
        return self.tmp / "webservice"

    def _add(self, frontend: str) -> dict:
        with backend("rust"), patch.dict(os.environ, {"NESTI_FRONTEND": frontend}), \
                patch.object(docker, "from_env", side_effect=AssertionError("no sandbox expected")):
            return tools.tool_starter_kit(str(self.tmp), "webservice", "frontend")

    def test_the_untouched_scaffold_gets_the_whole_kit(self) -> None:
        for frontend in frontend_preset.PRESETS:
            app = self._scaffold()
            with self.subTest(frontend=frontend):
                self.assertIs(auth_profile.scan(app)["standard"], True)
                result = self._add(frontend)["result"]
                self.assertEqual((result["variant"], result["backend"]), ("none", True))
                self.assertIn("webservice/src/http/handlers/auth.rs", result["files"])
                self.assertEqual([rel for rel in result["files"] if not (self.tmp / rel).is_file()], [])
                self.assertIn("auth.tokens();", (app / "src/app.rs").read_text(encoding="utf-8"))
                readme = (self.tmp / "frontend/README.md").read_text(encoding="utf-8")
                self.assertIn("`cargo run -- migrate` and `cargo run -- db:seed`", readme)
                self.assertNotRegex(readme, "artisan|Sanctum")
                # The kit is now the application's own code: a second run would find nothing to add.
                self.assertIs(auth_profile.scan(app)["standard"], False)
            shutil.rmtree(self.tmp / "webservice")
            shutil.rmtree(self.tmp / "frontend")

    def test_an_app_with_its_own_code_gets_the_spa_only(self) -> None:
        for rel in starter_kit.replaced_scaffold_files():
            app = self._scaffold()
            with (app / rel).open("a", encoding="utf-8") as handle:
                handle.write("// changed\n")
            before = {path: path.read_bytes() for path in app.rglob("*") if path.is_file()}
            with self.subTest(changed=rel):
                result = self._add("primevue")["result"]
                self.assertIs(result["backend"], False)
                self.assertIn("Nesti's default sign-in", result["reason"])
                self.assertEqual({path: path.read_bytes() for path in app.rglob("*") if path.is_file()}, before)
                self.assertNotIn("artisan", (self.tmp / "frontend/README.md").read_text(encoding="utf-8"))
            shutil.rmtree(app)
            shutil.rmtree(self.tmp / "frontend")

    def test_the_installed_starter_is_resolved_but_never_reinstalled(self) -> None:
        app = self._scaffold()
        shutil.copytree(starter_kit.RUST_TEMPLATES / "starter", app, dirs_exist_ok=True)
        api = app / "src/routes/api.rs"
        merged = api.read_text(encoding="utf-8").replace(
            '    route.post("/login"', '    route.get("/posts", posts::index);\n    route.post("/login"')
        put(app, "src/routes/api.rs", merged)
        with (app / "src/http/resources.rs").open("a", encoding="utf-8") as handle:
            handle.write("\npub struct PostResource;\n")
        llm = Mock()
        with backend("rust"):
            profile = auth_profile.resolve(app, "webservice", llm)
            self.assertEqual(auth_profile.prompt_block(profile), "")
        llm.generate_plan.assert_not_called()
        self.assertEqual((profile["standard"], profile["status"], profile["unresolved"]), (False, "deterministic", ""))
        self.assertEqual({kind: route and route["path"] for kind, route in profile["routes"].items()},
                         {"login": "/api/login", "current_user": None, "logout": "/api/logout", "refresh": None})
        self.assertEqual(auth_profile.summary(profile),
                         "Nesti starter app::models::User, tokens, login POST /api/login")
        self.assertIs(self._add("primevue")["result"]["backend"], False)
        self.assertEqual(api.read_text(encoding="utf-8"), merged)

    def test_a_changed_starter_sign_in_is_unresolved(self) -> None:
        api = "src/routes/api.rs"
        login = '    route.post("/login", auth::store).middleware(Throttle::per_minute(6));\n'
        for name, rel, old, new in (
            ("handler", "src/http/handlers/auth.rs", '"spa"', '"web"'),
            ("api prefix", "src/app.rs", ".with_routing(|routing, _| {\n            routing",
             '.with_routing(|routing, _| {\n            routing\n                .api_prefix("/api/v1")'),
            ("prefix group", api, login,
             f'    route.prefix("/v1").group(|route| {{\n    {login}    }});\n'),
            ("domain group", api, login,
             f'    route.domain("api.example.com").group(|route| {{\n        route.get("/x", x);\n    }});\n{login}'),
            ("login with middleware", api, login, '    route.post("/login", auth::store).middleware(Authenticate);\n'),
            ("login with more middleware", api, login, login.replace(";\n", ".middleware(Authenticate);\n")),
            ("login behind sign-in", api, login,
             f"    route.middleware(Authenticate).group(|route| {{\n    {login}    }});\n"),
            ("line comment", api, login, f"    //{login}"),
            ("block comment", api, login, f"    /*\n{login}    */\n"),
            ("no logout", api, '        route.post("/logout", auth::destroy);\n', ""),
            ("user fields", "src/http/resources.rs", "    email: String,\n", ""),
        ):
            app = self.tmp / name
            for overlay in ("scaffold", "starter"):
                shutil.copytree(starter_kit.RUST_TEMPLATES / overlay, app, dirs_exist_ok=True)
            text = (app / rel).read_text(encoding="utf-8")
            self.assertIn(old, text)
            put(app, rel, text.replace(old, new, 1))
            with self.subTest(changed=name):
                profile = auth_profile.scan(app)
                self.assertEqual((profile["status"], profile["routes"]["login"]), ("unresolved", None))

    def test_an_existing_contract_file_is_never_overwritten(self) -> None:
        put(self._scaffold(), "tests/users_api.rs", "// mine")
        result = self._add("primevue")
        self.assertEqual(result["error"], "starter kit files already exist: tests/users_api.rs")
        self.assertFalse((self.tmp / "frontend").exists())

    def test_a_custom_app_is_unresolved_without_an_llm(self) -> None:
        app = self._scaffold()
        put(app, "src/app.rs", "// mine")
        llm = Mock()
        with backend("rust"):
            profile = auth_profile.resolve(app, "webservice", llm)
            self.assertEqual(auth_profile.prompt_block(profile), "")
        llm.generate_plan.assert_not_called()
        self.assertEqual((profile["status"], profile["unresolved"]),
                         ("unresolved", "the application has its own code"))
        self.assertEqual(profile["model"]["class"], "app::models::User")
        put(self.tmp, "php/artisan")
        with backend("php"):
            self.assertEqual(set(profile), set(auth_profile.scan(self.tmp / "php")))


class InventoryTests(TempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.app = self.tmp / "webservice"
        for overlay in ("scaffold", "starter"):
            shutil.copytree(starter_kit.RUST_TEMPLATES / overlay, self.app, dirs_exist_ok=True)
        put(self.app, "src/lib.rs", "pub mod http;\n")
        put(self.app, "src/models/mod.rs", "mod user;\n")

    def _inventory(self, text: str = "Change the page size", scope: str = "backend") -> str:
        with backend("rust"):
            return nodes._repo_inventory(str(self.tmp), {"backend": "webservice", "frontend": None}, scope, text)

    def test_rust_folders_are_listed(self) -> None:
        put(self.app, "src/billing/invoices.rs")
        inventory = self._inventory()
        for line in ("- webservice/src/http/handlers/: auth.rs, mod.rs, users.rs",
                     "- webservice/database/seeders/: mod.rs, users.rs",
                     "- webservice/src/billing/: invoices.rs"):
            self.assertIn(line, inventory.splitlines())
        self.assertNotIn("- webservice/src/http/: ", inventory)

    def test_routed_handlers_and_module_files_are_quoted(self) -> None:
        put(self.app, "src/http/handlers/drafts.rs", "// not routed\n")
        put(self.app, "src/http/handlers/reports.rs", "// routed\n")
        put(self.app, "src/routes/admin/reports.rs", 'route.get("/reports", reports::index);\n')
        inventory = self._inventory()
        for rel, language in (("src/routes/api.rs", "rs"), ("src/routes/admin/reports.rs", "rs")):
            self.assertIn(f"\nCurrent webservice/{rel}:\n```{language}\n", inventory)
        for rel, language in (("Cargo.toml", "toml"), ("src/lib.rs", "rs"), ("src/http/handlers/mod.rs", "rs"),
                              ("database/seeders/mod.rs", "rs"), ("AGENTS.md", "md"),
                              ("src/http/handlers/users.rs", "rs"), ("src/http/handlers/reports.rs", "rs"),
                              ("src/http/resources.rs", "rs")):
            with self.subTest(rel=rel):
                self.assertIn(f"\nCurrent webservice/{rel} (complete):\n```{language}\n", inventory)
        self.assertNotIn("Current webservice/src/http/handlers/drafts.rs", inventory)
        self.assertEqual(inventory.count("Current webservice/src/routes/api.rs"), 1)

    def test_a_handler_outside_the_clone_is_never_quoted(self) -> None:
        put(self.tmp, "outside/secret.rs", "// outside the clone\n")
        shutil.rmtree(self.app / "src/http/handlers")
        (self.app / "src/http/handlers").symlink_to(self.tmp / "outside")
        put(self.app, "src/routes/web.rs", "secret::show")
        self.assertNotIn("outside the clone", self._inventory())

    def test_module_files_stay_quoted_when_the_handlers_fill_the_budget(self) -> None:
        names = [f"area{number}" for number in range(6)]
        for name in names:
            put(self.app, f"src/http/handlers/{name}.rs", "// line\n" * 2500)
        put(self.app, "src/routes/web.rs", " ".join(names))
        inventory = self._inventory()
        self.assertIn("quote budget is spent", inventory)
        for rel in ("src/lib.rs", "src/http/handlers/mod.rs", "src/models/mod.rs", "database/seeders/mod.rs"):
            self.assertIn(f"Current webservice/{rel} (complete):", inventory)

    def test_the_convention_test_sends_a_request(self) -> None:
        with backend("rust"):
            best = nodes._convention_test(self.app, "Reject a wrong password without a token", "tests/**/*.rs",
                                          nodes._RUST_HTTP_TEST_CALL)
        self.assertEqual(best, (("tests/auth_api.rs", "rs"),))
        self.assertIn("Current webservice/tests/", self._inventory())
        self.assertNotIn("Current webservice/tests/", self._inventory(scope="frontend"))

    def test_rust_paths_are_no_code_search_terms(self) -> None:
        self.assertEqual(nodes._search_terms("In `src/app.rs` and `Cargo.toml` change `per_page`"), ["per_page"])


class PipelineLabelTests(unittest.TestCase):
    def test_the_backend_layer_is_named_after_the_preset(self) -> None:
        red = {"files_written": True, "test_passed": False, "test_output": "boom"}
        for key, layer in (("php", "PHPUnit"), ("rust", "cargo test")):
            with self.subTest(backend=key), backend(key), \
                    patch.object(nodes, "tool_docker_run_tests",
                                 return_value={"success": True, "result": {"passed": True, "output": ""}}), \
                    self.assertLogs(nodes.logger, "INFO") as logs:
                self.assertEqual(nodes._last_failure_output(red), (layer, "boom"))
                self.assertEqual(nodes._last_failure_output({"files_written": True}), (layer, ""))
                self.assertTrue(nodes._test_report(red).startswith(f"### {layer}\n"))
                self.assertTrue(nodes._test_report({}).startswith(f"### {layer}\n"))
                nodes.node_test({"issue_id": 7, "repo_path": "/tmp/x", "layout": {"backend": "."}})
            self.assertEqual(len([line for line in logs.output if f"{layer} PASSED · " in line]), 1)

    def test_a_failed_stack_scan_falls_back_to_the_backend(self) -> None:
        for key in backend_preset.PRESETS:
            with self.subTest(backend=key), backend(key), \
                    patch.object(nodes, "tool_detect_stack", return_value={"success": False, "error": "scan"}), \
                    self.assertLogs(nodes.logger, "WARNING"):
                state = nodes.node_detect_stack({"repo_path": "/tmp/x", "layout": {"backend": ".", "frontend": None}})
            self.assertEqual((state["stack"], state["run_phpunit"], state["run_openapi"]), (key, True, False))

    def test_topic_counts_follow_the_backend_but_never_reach_a_frontend_issue(self) -> None:
        for key, plan, code in (("php", 2, 1), ("rust", 3, 3)):
            with self.subTest(backend=key), backend(key):
                self.assertEqual([nodes._catalog_limits(phase, "backend") for phase in ("plan", "code")],
                                 [(0, plan), (0, code)])
                self.assertEqual([nodes._catalog_limits(phase, "fullstack") for phase in ("plan", "code")],
                                 [(3, plan), (3, code)])
                self.assertEqual(nodes._catalog_limits("code", "frontend"), (3, 0))

    def test_rust_words_mean_backend_work_only_for_a_rust_backend(self) -> None:
        for text in ("Split the posts handler", "Fix the warning in slug.rs", "Update the cargo dependency"):
            with self.subTest(text=text):
                with backend("rust"):
                    self.assertEqual(issue_scope.classify_issue(text, "").scope, "backend")
                with backend("php"):
                    self.assertEqual(issue_scope.classify_issue(text, "").basis, "no signals")


class RustPromptTests(unittest.TestCase):
    ISSUE = {"id": 7, "subject": "Keep PHPUnit and Laravel 13 as written", "description": "Quote: Feature test."}
    LAYOUTS = ({"backend": ".", "frontend": None}, {"backend": ".", "frontend": ".frontend"},
               {"backend": "webservice", "frontend": "frontend"})

    def _prompts(self, issue: dict, scope: str, layout: dict) -> dict[str, tuple[str, str]]:
        docs = [Skill(url="u", title="Routing", content="Routes.")]
        return {"plan": prompt_builder.build_plan_prompt(issue, catalog_skills=docs, scope=scope, layout=layout),
                "code": prompt_builder.build_code_prompt(issue, "1. Do it", catalog_skills=docs, scope=scope,
                                                         layout=layout)}

    def test_no_prompt_names_a_php_tool(self) -> None:
        issue = {"id": 7, "subject": "Add posts", "description": "List the posts"}
        for frontend in frontend_preset.PRESETS:
            for scope in issue_scope.SCOPES:
                for layout in self.LAYOUTS:
                    with backend("rust"), patch.dict(os.environ, {"NESTI_FRONTEND": frontend}):
                        prompts = self._prompts(issue, scope, layout)
                    for phase, prompt in prompts.items():
                        text = "\n".join(prompt)
                        for word in ("PHP", "artisan", "composer", "Scramble", "Eloquent", "FormRequest",
                                     "OpenAPI document", "down()", "API Resource", "routes/api.php", "app/Http"):
                            with self.subTest(frontend=frontend, scope=scope, layout=layout, phase=phase, word=word):
                                self.assertNotIn(word, text)

    def test_the_issue_text_is_never_reworded(self) -> None:
        with backend("rust"):
            for phase, (_, user) in self._prompts(self.ISSUE, "backend", self.LAYOUTS[0]).items():
                with self.subTest(phase=phase):
                    self.assertIn("Keep PHPUnit and Laravel 13 as written", user)
                    self.assertIn("Quote: Feature test.", user)
                    self.assertIn("## Reference Documentation (Laravel for Rust 0.7)", user)

    def test_backend_rules_reach_backend_scopes_only(self) -> None:
        with backend("rust"):
            for scope in issue_scope.SCOPES:
                system = self._prompts(self.ISSUE, scope, self.LAYOUTS[2])["code"][0]
                for rule in ("Migrations are forward-only", "an undeclared file is silently never compiled",
                             "cargo clippy --all-targets -- -D warnings"):
                    with self.subTest(scope=scope, rule=rule):
                        self.assertEqual(rule in system, scope != "frontend")
                self.assertIn("FILE paths as webservice/src/…", system)

    def test_core_api_names_exist_in_the_vendored_docs(self) -> None:
        block = prompt_builder._BACKEND_PROMPTS["rust"].core_apis
        docs = "\n".join(path.read_text(encoding="utf-8") for path in (REPO / "skills/laravel-rust").rglob("*.md"))
        code = " ".join(re.findall(r"`([^`]+)`", block)) + " laravel::now()"
        calls = set(re.findall(r"(?:\.|::)[a-z_]+(?=\()|\b[a-z_]+!(?=\()", code))
        # The docs list some assertions in a table, without the leading dot.
        calls = {name.removeprefix(".") if name.startswith(".assert_") else name for name in calls}
        calls |= set(re.findall(r"\bassert_\w+", code))
        self.assertGreater(len(calls), 30)
        self.assertEqual(sorted(name for name in calls if f"{name}(" not in docs), [])
        for name in ("Created", "NoContent", "Timestamp", "ZonedDateTime", "fills = ", "Authenticated(user): Authenticated<User>",
                     "Valid(input): Valid<", "auth.tokens()", "laravel::auth::tokens_table!();", "#[belongs_to]", "pub user: BelongsTo<User>", "user: User::factory()"):
            self.assertIn(name, block)
            self.assertIn(name, docs)

    def test_only_a_rust_backend_prompt_carries_the_date_and_the_core_apis(self) -> None:
        today = "Today is 2031-02-03 (UTC)."
        with patch.object(prompt_builder, "_utc_today", return_value="2031-02-03"):
            for key in backend_preset.PRESETS:
                for scope in issue_scope.SCOPES:
                    expected = key == "rust" and scope != "frontend"
                    with self.subTest(backend=key, scope=scope), backend(key):
                        prompts = self._prompts(self.ISSUE, scope, self.LAYOUTS[2])
                        for system, user in prompts.values():
                            self.assertEqual(today in user, expected)
                            self.assertNotIn("2031", system)
                        self.assertEqual("CORE APIS" in prompts["code"][0], expected)
                        self.assertNotIn("CORE APIS", prompts["plan"][0])
                        self.assertNotIn(today, prompts["code"][1].split(prompt_builder.CACHE_BREAK)[0])

    def test_rust_gets_more_reference_documentation(self) -> None:
        docs = [Skill(url="u", title="Long", content="word " * 8_000)]
        sizes = {}
        for key in backend_preset.PRESETS:
            with backend(key):
                sizes[key] = len(prompt_builder.format_catalog_for_prompt(docs, "code", "backend"))
        self.assertGreater(sizes["rust"], sizes["php"] + 7_000)


if __name__ == "__main__":
    unittest.main()
