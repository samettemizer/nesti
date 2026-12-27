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

import run_claims

logger = logging.getLogger(__name__)
_HEADER = r"^###[ \t]*(?:FILE|EDIT|DELETE|KEEP):"
# A FILE body never spans another header line, so a block missing its closing
# fence stays uncovered instead of swallowing the next block. An EDIT block
# runs to the next header (or the end); its pairs are parsed by _EDIT_PAIR.
_FILE_CHANGE_PATTERN = re.compile(
    r"^###[ \t]*(?:"
    r"FILE:[ \t]*(?P<write>[^\r\n]+)\r?\n"
    rf"```[^\r\n]*\r?\n(?P<body>(?:(?!{_HEADER}).)*?)^```[ \t]*\r?$"
    rf"|EDIT:[ \t]*(?P<edit>[^\r\n]+)\r?\n(?P<pairs>(?:(?!{_HEADER}).)*)"
    r"|DELETE:[ \t]*(?P<delete>[^\r\n]+)\r?$"
    r"|KEEP:[ \t]*(?P<keep>[^\r\n]+)\r?$)",
    re.MULTILINE | re.DOTALL,
)
_FILE_CHANGE_HEADER = re.compile(_HEADER, re.MULTILINE)
_EDIT_PAIR = re.compile(
    r"^<<<<<<< SEARCH[ \t]*\r?\n(?P<search>.*?)^=======[ \t]*\r?\n"
    r"(?P<replace>.*?)^>>>>>>> REPLACE[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)
_EDIT_MARKER = re.compile(r"^(?:<<<<<<< SEARCH|=======|>>>>>>> REPLACE)[ \t]*\r?$", re.MULTILINE)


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

# Laravel Boost ApplicationInfo ({} → e30=; a Boost 1.x tool, unregistered in 2.x, so never fatal),
# DatabaseSchema ({"summary": true}) and the PHP/Laravel/direct-package versions Composer installed
# (the 2.x fallback for ApplicationInfo), each between APP_FACTS_MARK lines. Migrations run against
# the throwaway sandbox database only, exactly as the PHPUnit recipe does.
_VERSIONS_PHP = (
    'require "vendor/autoload.php"; $c = json_decode(file_get_contents("composer.json"), true); $p = [];'
    ' foreach (array_merge(array_keys($c["require"] ?? []), array_keys($c["require-dev"] ?? [])) as $n)'
    ' { if (Composer\\InstalledVersions::isInstalled($n)) { $p[] = ["package_name" => $n,'
    ' "version" => Composer\\InstalledVersions::getPrettyVersion($n)]; } }'
    ' echo json_encode(["php_version" => PHP_VERSION,'
    ' "laravel_version" => Illuminate\\Foundation\\Application::VERSION, "packages" => $p]);'
)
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
        "php artisan boost:execute-tool 'Laravel\\Boost\\Mcp\\Tools\\ApplicationInfo' e30= || true;",
        f"echo '{APP_FACTS_MARK}';",
        "php artisan boost:execute-tool 'Laravel\\Boost\\Mcp\\Tools\\DatabaseSchema' eyJzdW1tYXJ5IjogdHJ1ZX0=;",
        f"echo '{APP_FACTS_MARK}';",
        f"php -r '{_VERSIONS_PHP}' || true;",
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


_RUN_ID = re.compile(r"[0-9a-f]{12}")


def remove_run_resources(run_id: str) -> int:
    """
    Remove every container (force, with its anonymous volumes) and network labelled
    ``nesti.run=<run_id>``: the sandboxes a killed orchestrator run left behind.

    Returns the number of containers removed; raises ValueError for a malformed
    *run_id* (it comes from Redis and must never widen the filter) and Docker errors.
    """
    if not _RUN_ID.fullmatch(run_id or ""):
        raise ValueError(f"malformed run id {run_id!r}")
    client = docker.from_env()
    selector = {"label": f"{run_claims.RUN_LABEL}={run_id}"}
    removed = 0
    for container in client.containers.list(all=True, filters=selector):
        container.remove(force=True, v=True)
        removed += 1
    for network in client.networks.list(filters=selector):
        network.remove()
    return removed


class DockerRunner:
    # The PostgreSQL sidecar; RustRunner overrides these.
    _postgres_image = _POSTGRES_IMAGE
    _role_options = ""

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
        Print Boost's ApplicationInfo (1.x only), its DatabaseSchema summary and the
        Composer-installed versions of the Laravel app at *workspace_path*, each
        segment delimited by APP_FACTS_MARK, after migrating a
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

    def _pg_environment(self, host: str, database: str, username: str, password: str) -> dict[str, str]:
        """The container environment that points the app at the PostgreSQL sidecar."""
        return {
            "DB_CONNECTION": "pgsql", "DB_HOST": host, "DB_PORT": "5432",
            "DB_DATABASE": database, "DB_USERNAME": username, "DB_PASSWORD": password,
        }

    def _run_with_postgres(
        self, workspace_path: str, settings: dict[str, str], *,
        command: list[str] = _TEST_COMMAND, label: str = "phpunit",
        environment: dict[str, str] | None = None,
    ) -> tuple[bool, str]:
        """
        Run *command* (default: the PHPUnit recipe) against a disposable PostgreSQL sidecar.

        A per-run ``nesti-run-<hex>`` network and ``nesti-pg-<hex>`` container
        (``_postgres_image``) hold a non-superuser login role (plus ``_role_options``)
        owning the database *settings* names: phpunit.xml's for PHP, a fixed one for
        Rust.  *command* reaches it through ``_pg_environment``.  Both are removed in
        ``finally`` on every path (Absolute Rule 8). Never raises.
        """
        database, username = settings["DB_DATABASE"], settings["DB_USERNAME"]
        if not all(_PG_IDENTIFIER.fullmatch(name) for name in (database, username)):
            return False, f"phpunit.xml DB_DATABASE/DB_USERNAME must be plain PostgreSQL identifiers: {database!r}, {username!r}."
        host = f"nesti-pg-{secrets.token_hex(6)}"
        password = secrets.token_hex(16)
        network = None
        try:
            network = self.client.networks.create(host.replace("-pg-", "-run-"), driver="bridge",
                                                  labels=run_claims.sandbox_labels())
            sidecar = self.client.containers.run(
                image=self._postgres_image,
                name=host,
                network=network.name,
                labels=run_claims.sandbox_labels(),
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
                "-c", f"CREATE ROLE \"{username}\" LOGIN{self._role_options} PASSWORD '{password}'",
                "-c", f'CREATE DATABASE "{database}" OWNER "{username}"',
            ])
            if created.exit_code != 0:
                msg = "PostgreSQL sidecar setup failed: " + created.output.decode("utf-8", errors="replace")
                logger.error(msg)
                return False, msg
            return self._run(workspace_path, command, self.timeout, label,
                             environment={**(environment or {}),
                                          **self._pg_environment(host, database, username, password)},
                             network=network.name)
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
                labels=run_claims.sandbox_labels(),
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
    def write_files(llm_output: str, workspace_path: str, skeletons: Iterable[str] = (),
                    previous: Iterable[str] = ()) -> tuple[bool, list[str]]:
        """Apply FILE bodies, EDIT pairs and DELETE/KEEP directives inside the workspace.

        Return whether any operations were accepted and their repo-relative
        paths, including deletions and kept paths for test gates and retry
        restoration. Validate the complete response before mutation; invalid
        declarations raise ValueError. A trailing block the output ends in
        before closing it (a reply cut off at the output limit) is dropped with
        a warning; earlier complete blocks still apply.

        EDIT replaces each SEARCH text, which must occur exactly once in the
        file as it stands after the block's earlier pairs; it needs an existing
        file outside the migrations. DELETE is idempotent but never removes
        directories, symlinks, Git metadata or migrations. KEEP retains the
        previous attempt's change to a path in *previous* without touching it.
        A FILE block for a path in *skeletons* (quoted to the coder with method
        bodies elided) raises ValueError; EDIT, DELETE and KEEP stay allowed.
        """
        skeletons = frozenset(skeletons)
        previous = frozenset(Path(p).as_posix() for p in previous)
        matches = list(_FILE_CHANGE_PATTERN.finditer(llm_output))
        uncovered = [header for header in _FILE_CHANGE_HEADER.finditer(llm_output)
                     if not any(match.start() <= header.start() < match.end() for match in matches)]
        # The path of a dropped trailing block the previous attempt changed: kept, never reverted.
        kept_dropped: str | None = None
        if uncovered:
            last = uncovered[-1]
            if len(uncovered) > 1 or any(match.start() > last.start() for match in matches):
                raise ValueError("Malformed FILE/EDIT block or DELETE/KEEP directive.")
            raw = llm_output[last.end():].split("\n", 1)[0].strip()
            kind = last.group(0).lstrip("#").strip().rstrip(":")
            kept_dropped = DockerRunner._drop_trailing(
                kind, Path(raw.replace("\\", "/")).as_posix() if raw else "(no path)", previous)
        if not matches:
            logger.warning("No FILE/EDIT blocks or DELETE/KEEP directives found in LLM output.")
            return False, []

        root = Path(workspace_path).resolve(strict=True)
        # path → (action, target, content); action is "write", "edit", "delete" or "keep".
        operations: dict[str, tuple[str, Path, str]] = {}
        for match in matches:
            action = next(name for name in ("write", "edit", "delete", "keep") if match.group(name) is not None)
            raw = match.group(action).strip()
            relative = Path(raw.replace("\\", "/"))
            if (relative.is_absolute() or not relative.parts
                    or any(part in ("..", ".git") for part in relative.parts)):
                raise ValueError(f"File change path must stay inside the repository: {raw!r}")
            path = relative.as_posix()
            pairs: list[re.Match] = []
            if action == "edit":
                pairs = DockerRunner._edit_pairs(path, match.group("pairs"), match.end() == len(llm_output))
                if not pairs:
                    kept_dropped = DockerRunner._drop_trailing("EDIT", path, previous)
                    continue
            if path in operations:
                raise ValueError(f"Duplicate or conflicting file changes for {path}.")
            if action == "write" and path in skeletons:
                raise ValueError(
                    f"{path} was quoted as a skeleton with method bodies elided, so its FILE block would drop code; "
                    "change it with EDIT, or the next attempt quotes it complete.")
            migration = any(relative.parts[i:i + 2] == ("database", "migrations")
                            for i in range(len(relative.parts) - 1))
            if action == "delete" and migration:
                raise ValueError(f"Migrations cannot be deleted: {path}.")
            if action == "edit" and migration:
                raise ValueError(f"Migrations cannot be edited: {path}; add a new migration instead.")
            if action == "keep" and path not in previous:
                raise ValueError(
                    f"KEEP {path}: not in the previous attempt's change set; use FILE or EDIT to change it.")
            target = root
            for part in relative.parts:
                target /= part
                if target.is_symlink():
                    raise ValueError(f"File changes cannot traverse symlinks: {path}.")
            if target.exists() and not target.is_file():
                raise ValueError(f"File changes require a file, not a directory: {path}.")
            content = match.group("body") if action == "write" else ""
            if action == "edit":
                content = DockerRunner._edited(path, target, pairs)
            operations[path] = (action, target, content)

        if not operations:
            logger.warning("No FILE/EDIT blocks or DELETE/KEEP directives found in LLM output.")
            return False, []
        if kept_dropped is not None and kept_dropped not in operations:
            operations[kept_dropped] = ("keep", root / kept_dropped, "")
        for path in operations:
            if any(parent.as_posix() in operations for parent in Path(path).parents):
                raise ValueError(f"Overlapping file change paths: {path}.")
        for path, (action, target, content) in operations.items():
            if action == "delete":
                target.unlink(missing_ok=True)
                logger.info("Deleted file: %s", path)
            elif action == "write":
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                logger.debug("Wrote %s", path)
            elif action == "edit":
                # read_text() turned CRLF into LF for matching; write the file's own line endings back.
                crlf = b"\r\n" in target.read_bytes()
                target.write_text(content, encoding="utf-8", newline="\r\n" if crlf else None)
                logger.debug("Edited %s", path)
        return True, list(operations)

    @staticmethod
    def _drop_trailing(kind: str, path: str, previous: frozenset[str]) -> str | None:
        """Log the unterminated block the output ends in; *path* when the previous attempt changed it (kept)."""
        kept = path in previous
        logger.warning("Dropped the unterminated trailing %s block for %s (response cut off)%s.", kind, path,
                       "; the previous attempt's change to it is kept" if kept else "")
        return path if kept else None

    @staticmethod
    def _edit_pairs(path: str, region: str, trailing: bool) -> list[re.Match]:
        """The complete SEARCH/REPLACE pairs of one EDIT block; [] for a malformed trailing block (cut off).

        A marker line outside a pair, or inside a pair's SEARCH/REPLACE text (a pair missing its
        '=======' or '>>>>>>> REPLACE' line runs on into the next one), makes the block malformed.
        """
        pairs = list(_EDIT_PAIR.finditer(region))
        problem = "" if pairs else "it has no complete SEARCH/REPLACE pair"
        cursor = 0
        for number, pair in enumerate(pairs, 1):
            inner = _EDIT_MARKER.search(pair.group("search")) or _EDIT_MARKER.search(pair.group("replace"))
            if _EDIT_MARKER.search(region, cursor, pair.start()):
                problem = f"a marker line before pair #{number} sits outside a SEARCH/REPLACE pair"
            elif inner:
                problem = (f"pair #{number} contains a {inner.group(0).strip()!r} line inside its "
                           "SEARCH/REPLACE text")
            if problem:
                break
            cursor = pair.end()
        if not problem and _EDIT_MARKER.search(region, cursor):
            problem = "its last pair is not closed"
        if not problem:
            return pairs
        if trailing:
            return []
        raise ValueError(
            f"Malformed EDIT block for {path}: {problem}; every pair needs exactly one '<<<<<<< SEARCH', "
            "'=======' and '>>>>>>> REPLACE' line, in that order.")

    @staticmethod
    def _edited(path: str, target: Path, pairs: list[re.Match]) -> str:
        """The content of *target* after applying *pairs* in order, each SEARCH matching exactly once."""
        if not target.is_file():
            raise ValueError(f"EDIT {path}: the file does not exist; create it with a FILE block.")
        try:
            content = target.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"EDIT {path}: not a UTF-8 text file; use a FILE block.") from exc
        for number, pair in enumerate(pairs, 1):
            search = pair.group("search").replace("\r\n", "\n")
            if not search:
                raise ValueError(f"EDIT {path}: SEARCH #{number} is empty; it must copy existing lines.")
            count = content.count(search)
            if count != 1:
                first = next((line for line in search.splitlines() if line.strip()), search)
                raise ValueError(
                    f"EDIT {path}: SEARCH #{number} starting {first!r} matches {count} times in the current "
                    "file (after the block's earlier pairs), not exactly once. Copy it verbatim from the "
                    f"Current {path} quote, adding neighbouring lines until it is unique, or emit a FILE block.")
            content = content.replace(search, pair.group("replace").replace("\r\n", "\n"), 1)
        return content
