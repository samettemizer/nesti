"""
Docker runner – executes generated code inside an isolated sandbox container.

Responsibilities:
- Write generated files into a temporary workspace directory.
- Mount that workspace into a Docker container.
- Run one of the container recipes — Laravel/PHPUnit tests, OpenAPI (Scramble)
  export, greenfield bootstrap, Scramble install or starter-kit install — inside the container.
- Return stdout/stderr and a boolean success flag.

The Nesti developer never runs code on the host machine directly.
"""

import logging
import os
import re
import secrets
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from pathlib import Path

import docker
import requests

logger = logging.getLogger(__name__)
_FILE_CHANGE_PATTERN = re.compile(
    r"^###[ \t]*(?:"
    r"FILE:[ \t]*(?P<write>[^\r\n]+)\r?\n"
    r"```[^\r\n]*\r?\n(?P<body>.*?)^```[ \t]*\r?$"
    r"|DELETE:[ \t]*(?P<delete>[^\r\n]+)\r?$)",
    re.MULTILINE | re.DOTALL,
)
_FILE_CHANGE_HEADER = re.compile(r"^###[ \t]*(?:FILE|DELETE):", re.MULTILINE)


# ---------------------------------------------------------------------------
# Sandbox command recipes.  Each is a list[str] (["bash", "-lc", <script>]) so
# docker-py passes it straight through: a str command is shlex-split, a list is
# not, so only bash ever parses the script body and the embedded quoting/command
# substitutions cannot be mangled on the way in.
# ---------------------------------------------------------------------------
# Ownership handling, shared by every recipe.
#
# NESTI_OWNER is captured *before* anything writes into /app, because
# `cp -a /tmp/skel/. /app/` applies the source directory's own root ownership
# to /app itself — a later `stat -c %u:%g /app` would then return 0:0 and the
# restoring chown would be a silent no-op, leaving the whole workspace
# root-owned and unwritable by the orchestrator.
#
# The restore runs from an EXIT trap rather than as the last statement: with
# `set -e` a red test suite aborts the script, and a workspace left root-owned
# would make the *next* retry fail to write its files — an infrastructure
# failure the model could never fix by rewriting its code.
_CAPTURE_OWNER = 'NESTI_OWNER="$(stat -c %u:%g /app)";'
_TRAP_OWNER = 'trap \'chown -R "$NESTI_OWNER" /app || true\' EXIT;'

_TEST_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer install --no-interaction --prefer-dist --no-progress;",
        "if [ -f artisan ]; then",
        '[ "$DB_CONNECTION" = pgsql ] || export DB_CONNECTION=sqlite DB_DATABASE="$PWD/database/database.sqlite";',
        "[ -f .env ] || cp .env.example .env;",
        "php artisan key:generate --force;",
        "php artisan config:clear;",
        # Recreate the database from scratch. The workspace is mounted
        # read-write, so attempt N's sqlite file survives into attempt N+1;
        # if the coder renames or edits its migration between attempts, the
        # already-applied table collides with the "pending" new migration
        # ("table already exists") and every later attempt fails on state the
        # model cannot see. The file is a gitignored test artifact.
        'if [ "$DB_CONNECTION" = sqlite ]; then rm -f database/database.sqlite; touch database/database.sqlite; fi;',
        "php artisan migrate --force;",
        "php artisan test;",
        "else",
        # to be on the safe side.
        "composer dump-autoload;",
        "./vendor/bin/phpunit --testdox;",
        "fi",
    ]),
]

APP_FACTS_MARK = "@@NESTI-FACTS@@"

# Laravel Boost ApplicationInfo ({} → e30=) and DatabaseSchema ({"summary": true}), each between
# APP_FACTS_MARK lines. Migrations run against the throwaway sandbox database only, exactly as
# the PHPUnit recipe does.
_APP_FACTS_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer install --no-interaction --prefer-dist --no-progress;",
        '[ "$DB_CONNECTION" = pgsql ] || export DB_CONNECTION=sqlite DB_DATABASE="$PWD/database/database.sqlite";',
        "[ -f .env ] || cp .env.example .env;",
        "php artisan key:generate --force;",
        "php artisan config:clear;",
        'if [ "$DB_CONNECTION" = sqlite ]; then rm -f database/database.sqlite; touch database/database.sqlite; fi;',
        "php artisan migrate --force;",
        f"echo '{APP_FACTS_MARK}';",
        "php artisan boost:execute-tool 'Laravel\\Boost\\Mcp\\Tools\\ApplicationInfo' e30=;",
        f"echo '{APP_FACTS_MARK}';",
        "php artisan boost:execute-tool 'Laravel\\Boost\\Mcp\\Tools\\DatabaseSchema' eyJzdW1tYXJ5IjogdHJ1ZX0=;",
        f"echo '{APP_FACTS_MARK}'",
    ]),
]

_OPENAPI_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer install --no-interaction --prefer-dist --no-progress;",
        "[ -f .env ] || cp .env.example .env;",
        "php artisan key:generate --force;",
        "php artisan config:clear;",
        "php artisan scramble:analyze || echo \"NESTI: scramble:analyze reported issues (advisory)\";",
        "php artisan scramble:export --path=openapi.json;",
        "php artisan route:list --json > storage/app/nesti-routes.json",
    ]),
]

# The registered routes alone: the OpenAPI gate's HEAD baseline for a project
# whose API routes carry no /api prefix (no Scramble steps needed).
_ROUTE_LIST_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer install --no-interaction --prefer-dist --no-progress;",
        "[ -f .env ] || cp .env.example .env;",
        "php artisan key:generate --force;",
        "php artisan config:clear;",
        "php artisan route:list --json > storage/app/nesti-routes.json",
    ]),
]

_BOOTSTRAP_COMMAND_TEMPLATE = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer create-project --no-interaction --prefer-dist \"laravel/laravel:{version}\" /tmp/skel;",
        "rm -rf /tmp/skel/.git;",
        # The skeleton ships Laravel's own README.md; copied over, it replaced
        # the project's README (or added one) in every scaffold Merge Request.
        "rm -f /tmp/skel/README.md;",
        "cp -a /tmp/skel/. /app/;",
        "cd /app;",
        "[ -f .env ] || cp .env.example .env;",
        "php artisan key:generate --force;",
        "touch database/database.sqlite;",
        "php artisan install:api --no-interaction;",
        "composer require --no-interaction dedoc/scramble spatie/laravel-permission;",
        "php artisan vendor:publish --provider=\"Dedoc\\\\Scramble\\\\ScrambleServiceProvider\" --tag=\"scramble-config\";",
        "php artisan vendor:publish --provider=\"Spatie\\\\Permission\\\\PermissionServiceProvider\"",
    ]),
]
# The domain-focused scaffold's extra step; its config is a Nesti template, so nothing is published.
_BOOTSTRAP_DOMAIN_STEP = "composer require --no-interaction stemizer/laravel-domain-repositories"

_SCRAMBLE_INSTALL_COMMAND = [
    "bash",
    "-lc",
    " ".join([
        "set -e;",
        _CAPTURE_OWNER,
        _TRAP_OWNER,
        "composer require --no-interaction dedoc/scramble;",
        "php artisan vendor:publish --provider=\"Dedoc\\\\Scramble\\\\ScrambleServiceProvider\" --tag=\"scramble-config\"",
    ]),
]

# Starter-kit prerequisites, appended by DockerRunner.run_starter_install per boolean flag.
_STARTER_INSTALL_BASE = " ".join([
    "set -e;",
    _CAPTURE_OWNER,
    _TRAP_OWNER,
    "composer install --no-interaction --prefer-dist --no-progress;",
    "[ -f .env ] || cp .env.example .env;",
    "php artisan key:generate --force;",
])
_STARTER_INSTALL_API = "php artisan install:api --without-migration-prompt --no-interaction;"
_STARTER_PUBLISH_SANCTUM = "php artisan vendor:publish --tag=sanctum-migrations --no-interaction;"
_STARTER_PUBLISH_PERMISSION = (
    "php artisan vendor:publish --provider=\"Spatie\\\\Permission\\\\PermissionServiceProvider\" --no-interaction;"
)

# Boost commands register only under APP_ENV=local; the cache paths keep the
# app's own bootstrap/cache untouched.
_BOOST_ENV = {
    "APP_ENV": "local", "BOOST_ENABLED": "true", "BOOST_RULES_ENABLED": "true",
    "HOME": "/tmp", "COMPOSER_HOME": "/tmp/composer", "COMPOSER_MEMORY_LIMIT": "-1",
    "APP_CONFIG_CACHE": "/tmp/nesti-config.php", "APP_ROUTES_CACHE": "/tmp/nesti-routes.php",
    "APP_SERVICES_CACHE": "/tmp/nesti-services.php", "APP_PACKAGES_CACHE": "/tmp/nesti-packages.php",
    "APP_EVENTS_CACHE": "/tmp/nesti-events.php",
}

# PHPUnit sidecar for a phpunit.xml that declares DB_CONNECTION=pgsql.
_POSTGRES_IMAGE = "postgres:15"
_PG_READY_TIMEOUT = 60
_PG_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def _pgsql_settings(app_root: str) -> dict[str, str] | None:
    """Return the phpunit.xml DB name/user when it declares pgsql, else None."""
    for name in ("phpunit.xml", "phpunit.xml.dist"):
        path = Path(app_root, name)
        if path.is_file():
            break
    else:
        return None
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return None
    env = {e.get("name"): e.get("value", "") for e in root.iter() if e.tag in ("env", "server")}
    if env.get("DB_CONNECTION") != "pgsql":
        return None
    return {key: env.get(key) or "testing" for key in ("DB_DATABASE", "DB_USERNAME")}


class DockerRunner:
    def __init__(self):
        self.image = os.environ.get("DOCKER_SANDBOX_PHP_IMAGE", "nesti-sandbox-php")
        self.workdir = os.environ.get("DOCKER_SANDBOX_WORKDIR", "/app")
        self.timeout = int(os.environ.get("DOCKER_SANDBOX_TIMEOUT", "600"))
        self.bootstrap_timeout = int(
            os.environ.get("DOCKER_SANDBOX_BOOTSTRAP_TIMEOUT", "1800")
        )
        self.client = docker.from_env()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run_tests(self, workspace_path: str) -> tuple[bool, str]:
        """
        Mount *workspace_path* and run the Laravel/PHPUnit test recipe.

        Returns
        -------
        (success, output)
            success – True if the test suite exited with code 0.
            output  – Combined stdout + stderr from the container.
        """
        settings = _pgsql_settings(workspace_path)
        if settings is None:
            return self._run(workspace_path, _TEST_COMMAND, self.timeout, "phpunit")
        return self._run_with_postgres(workspace_path, settings)

    def run_openapi_export(self, workspace_path: str) -> tuple[bool, str]:
        """
        Mount *workspace_path* and export the Scramble OpenAPI spec.

        Runs ``scramble:analyze`` (advisory), ``scramble:export`` and a
        ``route:list`` dump, then restores host ownership of the files the
        container created so a retry can rewrite them.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        return self._run(workspace_path, _OPENAPI_COMMAND, self.timeout, "openapi")

    def run_route_list(self, workspace_path: str) -> tuple[bool, str]:
        """
        Mount *workspace_path* and dump ``route:list --json`` to
        ``storage/app/nesti-routes.json``.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        return self._run(workspace_path, _ROUTE_LIST_COMMAND, self.timeout, "route-list")

    def run_bootstrap(self, repo_path: str, *, domain_focused: bool = False) -> tuple[bool, str]:
        """
        Scaffold a greenfield Laravel API (pinned to ``NESTI_LARAVEL_VERSION``)
        into *repo_path*: Sanctum via ``install:api``, Scramble and
        spatie/laravel-permission with their published config and migration;
        *domain_focused* also requires stemizer/laravel-domain-repositories.
        The flag is a boolean so no caller-supplied text reaches the shell.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        version = os.environ.get("NESTI_LARAVEL_VERSION", "^13.0")
        prefix, flag, script = _BOOTSTRAP_COMMAND_TEMPLATE
        script = script.format(version=version)
        if domain_focused:
            script += f"; {_BOOTSTRAP_DOMAIN_STEP}"
        return self._run(repo_path, [prefix, flag, script], self.bootstrap_timeout, "bootstrap")

    def run_scramble_install(self, repo_path: str) -> tuple[bool, str]:
        """
        Install and publish the Scramble config into an existing *repo_path*.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        return self._run(
            repo_path, _SCRAMBLE_INSTALL_COMMAND, self.bootstrap_timeout, "scramble-install"
        )

    def run_starter_install(
        self, app_path: str, *, install_api: bool, publish_sanctum: bool, publish_permission: bool
    ) -> tuple[bool, str]:
        """
        Install the starter kit's prerequisites into the existing Laravel app at *app_path*:
        ``install:api`` (Sanctum + routes/api.php), the Sanctum migration and the
        spatie/laravel-permission migration + config, each only when flagged.
        Flags are booleans so no caller-supplied text reaches the shell.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        steps = [step for flag, step in (
            (install_api, _STARTER_INSTALL_API),
            (publish_sanctum, _STARTER_PUBLISH_SANCTUM),
            (publish_permission, _STARTER_PUBLISH_PERMISSION),
        ) if flag]
        script = " ".join([_STARTER_INSTALL_BASE, *steps])
        return self._run(app_path, ["bash", "-lc", script], self.bootstrap_timeout, "starter-install")

    def run_boost_script(self, app_path: str, script: str, *, network: bool) -> tuple[bool, str]:
        """
        Run a Laravel Boost *script* in the real app at *app_path* as its owner.

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        st = os.stat(app_path)
        return self._run(
            app_path, ["bash", "-lc", script], self.bootstrap_timeout, "boost",
            user=f"{st.st_uid}:{st.st_gid}", environment=_BOOST_ENV,
            network_disabled=not network,
        )

    def run_app_facts(self, workspace_path: str) -> tuple[bool, str]:
        """
        Print Boost's ApplicationInfo and DatabaseSchema summary of the Laravel app at
        *workspace_path*, each segment delimited by APP_FACTS_MARK, after migrating a
        throwaway database (the pgsql sidecar when phpunit.xml declares pgsql).

        Returns ``(success, output)`` — success is True on exit code 0.
        """
        settings = _pgsql_settings(workspace_path)
        if settings is None:
            return self._run(workspace_path, _APP_FACTS_COMMAND, self.timeout, "app-facts",
                             environment=_BOOST_ENV)
        return self._run_with_postgres(workspace_path, settings, command=_APP_FACTS_COMMAND,
                                       label="app-facts", environment=_BOOST_ENV)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _run_with_postgres(
        self, workspace_path: str, settings: dict[str, str], *,
        command: list[str] = _TEST_COMMAND, label: str = "phpunit",
        environment: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """
        Run *command* (default: the PHPUnit recipe) against a disposable PostgreSQL sidecar.

        A per-run ``nesti-run-<hex>`` network and ``nesti-pg-<hex>`` container
        hold a non-superuser login role owning the phpunit.xml database; both
        are removed in ``finally`` on every path (Absolute Rule 8). Never raises.
        """
        database, username = settings["DB_DATABASE"], settings["DB_USERNAME"]
        if not all(_PG_IDENTIFIER.fullmatch(name) for name in (database, username)):
            return False, f"phpunit.xml DB_DATABASE/DB_USERNAME must be plain PostgreSQL identifiers: {database!r}, {username!r}."
        host = f"nesti-pg-{secrets.token_hex(6)}"
        password = secrets.token_hex(16)
        network = None
        try:
            network = self.client.networks.create(host.replace("-pg-", "-run-"), driver="bridge")
            sidecar = self.client.containers.run(
                image=_POSTGRES_IMAGE,
                name=host,
                network=network.name,
                environment={"POSTGRES_PASSWORD": secrets.token_hex(16)},
                detach=True,
            )
            # TCP, not the socket: the image's temporary init server listens on the socket only.
            deadline = time.monotonic() + _PG_READY_TIMEOUT
            while sidecar.exec_run(["pg_isready", "-h", "127.0.0.1", "-U", "postgres"]).exit_code != 0:
                if time.monotonic() >= deadline:
                    msg = f"PostgreSQL sidecar not ready after {_PG_READY_TIMEOUT}s."
                    logger.error(msg)
                    return False, msg
                time.sleep(1)
            created = sidecar.exec_run([
                "psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
                "-c", f"CREATE ROLE \"{username}\" LOGIN PASSWORD '{password}'",
                "-c", f'CREATE DATABASE "{database}" OWNER "{username}"',
            ])
            if created.exit_code != 0:
                msg = "PostgreSQL sidecar setup failed: " + created.output.decode("utf-8", errors="replace")
                logger.error(msg)
                return False, msg
            pg_environment = {
                "DB_CONNECTION": "pgsql", "DB_HOST": host, "DB_PORT": "5432",
                "DB_DATABASE": database, "DB_USERNAME": username, "DB_PASSWORD": password,
            }
            return self._run(workspace_path, command, self.timeout, label,
                             environment={**(environment or {}), **pg_environment}, network=network.name)
        except Exception as exc:  # pylint: disable=broad-except
            msg = f"PostgreSQL sidecar failed: {exc}"
            logger.error(msg)
            return False, msg
        finally:
            # By name: containers.run can raise after creating the container.
            # v=True: postgres:15 declares a VOLUME, which would outlive the container.
            try:
                self.client.containers.get(host).remove(force=True, v=True)
            except Exception:  # pylint: disable=broad-except
                pass
            if network is not None:
                try:
                    network.remove()
                except Exception:  # pylint: disable=broad-except
                    pass

    def _run(
        self,
        workspace_path: str,
        command: list[str],
        timeout: int,
        label: str,
        *,
        user: str | None = None,
        environment: dict[str, str] | None = None,
        network_disabled: bool = False,
        network: str | None = None,
    ) -> tuple[bool, str]:
        """
        Run *command* inside the sandbox image against *workspace_path*.

        Keeps the detach → ``wait(timeout=…)`` → ``logs()`` →
        ``finally: remove(force=True)`` sequence (Absolute Rule 8): never the
        blocking ``containers.run(remove=True)`` form, which cannot enforce a
        run-duration timeout. *label* names the recipe in the log messages so
        the four recipes stay distinguishable. Never raises.
        """
        logger.info("Running %s in Docker sandbox (image: %s) …", label, self.image)
        container = None
        try:
            container = self.client.containers.run(
                image=self.image,
                command=command,
                volumes={
                    os.path.abspath(workspace_path): {
                        "bind": self.workdir,
                        "mode": "rw",
                    }
                },
                working_dir=self.workdir,
                user=user,
                environment=environment,
                network_disabled=network_disabled,
                network=network,
                remove=False,
                stdout=True,
                stderr=True,
                detach=True,
            )
            exit_info = container.wait(timeout=timeout)
            output = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
            exit_code = exit_info["StatusCode"]
            if exit_code == 0:
                logger.info("%s passed.", label)
                return True, output
            logger.warning("%s FAILED (exit code %d):\n%s", label, exit_code, output)
            return False, output
        except requests.exceptions.ReadTimeout:
            msg = f"{label} container timed out after {timeout}s."
            logger.error(msg)
            return False, msg
        except docker.errors.ImageNotFound:
            msg = f"Docker image '{self.image}' not found. Build it first."
            logger.error(msg)
            return False, msg
        except Exception as exc:  # pylint: disable=broad-except
            logger.error("Unexpected Docker error while running %s: %s", label, exc)
            return False, str(exc)
        finally:
            if container is not None:
                try:
                    container.remove(force=True)
                except Exception:  # pylint: disable=broad-except
                    pass

    # ------------------------------------------------------------------
    # File helpers
    # ------------------------------------------------------------------

    @staticmethod
    def write_files(llm_output: str, workspace_path: str,
                    skeletons: Iterable[str] = ()) -> tuple[bool, list[str]]:
        """Apply FILE bodies and explicit DELETE directives inside the workspace.

        Return whether any operations were accepted and their repo-relative
        paths, including deletions for test gates and retry restoration.
        Validate the complete response before mutation; invalid declarations
        raise ValueError. DELETE is idempotent but never removes directories,
        symlinks, Git metadata or migrations. A FILE block for a path in
        *skeletons* (quoted to the coder with method bodies elided) raises
        ValueError; DELETE stays allowed.
        """
        skeletons = frozenset(skeletons)
        matches = list(_FILE_CHANGE_PATTERN.finditer(llm_output))
        for header in _FILE_CHANGE_HEADER.finditer(llm_output):
            if not any(match.start() <= header.start() < match.end() for match in matches):
                raise ValueError("Malformed FILE block or DELETE directive.")
        if not matches:
            logger.warning("No FILE blocks or DELETE directives found in LLM output.")
            return False, []

        root = Path(workspace_path).resolve(strict=True)
        operations: dict[str, tuple[Path, str | None]] = {}
        for match in matches:
            deleting = match.group("delete") is not None
            raw = (match.group("delete") if deleting else match.group("write")).strip()
            relative = Path(raw.replace("\\", "/"))
            if (relative.is_absolute() or not relative.parts
                    or any(part in ("..", ".git") for part in relative.parts)):
                raise ValueError(f"File change path must stay inside the repository: {raw!r}")
            path = relative.as_posix()
            if path in operations:
                raise ValueError(f"Duplicate or conflicting file changes for {path}.")
            if not deleting and path in skeletons:
                raise ValueError(
                    f"{path} was quoted as a skeleton with method bodies elided, so its FILE block would drop code; "
                    "the next attempt quotes it complete.")
            if deleting and any(relative.parts[i:i + 2] == ("database", "migrations")
                                for i in range(len(relative.parts) - 1)):
                raise ValueError(f"Migrations cannot be deleted: {path}.")
            target = root
            for part in relative.parts:
                target /= part
                if target.is_symlink():
                    raise ValueError(f"File changes cannot traverse symlinks: {path}.")
            if target.exists() and not target.is_file():
                raise ValueError(f"File changes require a file, not a directory: {path}.")
            operations[path] = (target, None if deleting else match.group("body"))

        for path in operations:
            if any(parent.as_posix() in operations for parent in Path(path).parents):
                raise ValueError(f"Overlapping file change paths: {path}.")
        for path, (target, content) in operations.items():
            if content is None:
                target.unlink(missing_ok=True)
                logger.info("Deleted file: %s", path)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                logger.debug("Wrote %s", path)
        return True, list(operations)
