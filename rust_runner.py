"""
Rust runner – the backend sandbox for a Laravel for Rust application.

Reuses DockerRunner's container handling and PostgreSQL sidecar with the Rust
image and its own recipes: ``cargo fmt`` is applied, then ``cargo clippy`` and
``cargo test`` both gate the change.
"""

import logging
import os
from pathlib import Path

import backend_preset
from docker_runner import _CAPTURE_OWNER, _TRAP_OWNER, DockerRunner

logger = logging.getLogger(__name__)

MYSQL_UNSUPPORTED = "The Rust sandbox runs PostgreSQL or SQLite; this project enables only database-mysql."

_TEST_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "cargo fmt;",
        "cargo clippy --all-targets -- -D warnings;",
        "cargo test",
    ]),
]

_BOOTSTRAP_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "cp -a /opt/nesti-skeleton/. /app/",
    ]),
]


class RustRunner(DockerRunner):
    """Runs a Laravel for Rust application's checks and scaffold in the Rust sandbox image."""

    # The skeleton's own CI version; its tests create numbered copies of the database.
    _postgres_image = "postgres:18-alpine"
    _role_options = " CREATEDB"

    def __init__(self) -> None:
        super().__init__()
        self.image = os.environ.get("DOCKER_SANDBOX_RUST_IMAGE", "nesti-sandbox-rust")
        self.timeout = int(os.environ.get("DOCKER_SANDBOX_RUST_TIMEOUT", "1800"))

    def _pg_environment(self, host: str, database: str, username: str, password: str) -> dict[str, str]:
        return {"DATABASE_URL": f"postgres://{username}:{password}@{host}:5432/{database}"}

    def run_tests(self, workspace_path: str) -> tuple[bool, str]:
        """
        Format, lint and test the app at *workspace_path* on the database its Cargo.toml enables.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        driver = backend_preset.database_driver(Path(workspace_path))
        if driver == "mysql":
            return False, MYSQL_UNSUPPORTED
        if driver == "postgres":
            return self._run_with_postgres(workspace_path, {"DB_DATABASE": "testing", "DB_USERNAME": "nesti"},
                                           command=_TEST_COMMAND, label="cargo-test")
        environment = {"DB_CONNECTION": "sqlite",
                       "DATABASE_URL": "sqlite:///tmp/nesti.sqlite?mode=rwc"} if driver == "sqlite" else None
        return self._run(workspace_path, _TEST_COMMAND, self.timeout, "cargo-test", environment=environment)

    def run_bootstrap(self, repo_path: str) -> tuple[bool, str]:
        """
        Copy the image's API-only Laravel for Rust skeleton into *repo_path*.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        return self._run(repo_path, _BOOTSTRAP_COMMAND, self.bootstrap_timeout, "bootstrap")
