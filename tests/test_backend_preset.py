"""Backend presets: parsing, application detection, layout, startup and the Rust sandbox per NESTI_BACKEND."""

import json
import os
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
import backend_preset  # noqa: E402
import docker_runner  # noqa: E402
import issue_domain  # noqa: E402
import layer_output  # noqa: E402
import project_boost  # noqa: E402
import project_layout  # noqa: E402
import rust_runner  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
