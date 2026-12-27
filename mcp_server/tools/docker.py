"""mcp_server/tools/docker.py – sandbox test tools exposed over MCP.

One tool per test layer (PHPUnit or cargo test, Vitest, Playwright) plus the stack detector
that says which layers apply to a workspace.  ``detect_stack`` lives here
rather than in a module of its own because it exists to answer exactly one
question: which sandbox image should run next.

Note: this module is named ``docker`` inside the ``mcp_server.tools`` package;
Python 3 absolute imports guarantee the underlying ``graph/tools.py`` still
resolves the top-level ``docker`` SDK package correctly.
"""

from mcp_server.server import app
from graph.tools import (
    tool_detect_stack,
    tool_docker_run_tests,
    tool_vitest_run_tests,
    tool_playwright_run_tests,
    tool_openapi_export,
    tool_laravel_bootstrap,
)


@app.tool()
def detect_stack(
    workspace_path: str,
    written_files: list[str] | None = None,
    backend_dir: str = ".",
    frontend_dir: str = "",
) -> dict:
    """
    Detect which test layers apply to the code at workspace_path.
    Returns stack ("php" or, under NESTI_BACKEND=rust, "rust" | "vue" | "react" | "fullstack" |
    "unknown"), has_vue, has_php (False for a Rust backend),
    the list of SPA component files found (vue_files: .vue, or .tsx/.jsx under
    NESTI_FRONTEND=react-mantine), the Laravel markers is_laravel and
    has_api_routes, and three gates for the change: run_phpunit,
    run_openapi and run_frontend (Vitest → Playwright).
    Pass written_files (the paths the coder just wrote) so the gates follow
    the change: a backend change skips the frontend layers, a frontend-only
    change skips PHPUnit, and only an /api change runs OpenAPI. For a Rust
    backend run_phpunit means cargo test and run_openapi is always False. Omitting
    written_files yields the conservative answer: every layer the repository
    supports runs.
    Call this first to decide which of the run tools below to use.
    backend_dir '.' = repository root; frontend_dir '' = no SPA, else e.g.
    '.frontend' or 'frontend'.
    """
    return tool_detect_stack(workspace_path, written_files, backend_dir, frontend_dir)


@app.tool()
def docker_run_phpunit(workspace_path: str) -> dict:
    """
    Run the backend tests in the sandbox against the code at workspace_path.
    PHP: composer install, then PHPUnit. Laravel for Rust: cargo fmt (rewrites
    files), clippy, then cargo test.
    Returns passed: bool and output: str.
    """
    return tool_docker_run_tests(workspace_path)


@app.tool()
def docker_run_vitest(workspace_path: str) -> dict:
    """
    Run Vitest component tests in the Node sandbox against workspace_path.
    Installs npm dependencies first, then runs vitest.
    Returns passed: bool and output: str.
    """
    return tool_vitest_run_tests(workspace_path)


@app.tool()
def docker_run_playwright(workspace_path: str) -> dict:
    """
    Run Playwright E2E tests against the SPA at workspace_path in a headless
    Chromium sandbox. Installs dependencies, builds the SPA and serves it via
    the webServer entry in playwright.config.js; the Laravel API does not run,
    so specs stub every request.
    Returns passed: bool and output: str.
    """
    return tool_playwright_run_tests(workspace_path)


@app.tool()
def openapi_export(workspace_path: str) -> dict:
    """
    Export and verify the OpenAPI document for the Laravel app at workspace_path.
    Runs `php artisan scramble:export --path=openapi.json` plus
    `php artisan route:list --json` in the PHP sandbox and compares the two.
    Returns passed: bool, output: str, paths: list[str], and undocumented:
    list[str]. passed is False when any route under /api is missing from the
    exported document. A Laravel for Rust app has no export: success=False.
    """
    return tool_openapi_export(workspace_path)


@app.tool()
def laravel_bootstrap(repo_path: str, spa_path: str = "", domain_focused: bool = False) -> dict:
    """
    Ensure repo_path is a Laravel 13 API with Scramble.
    Three outcomes: a greenfield directory (no artisan, no composer.json) is
    scaffolded as an API-only Laravel app — Sanctum, Scramble and
    spatie/laravel-permission, no SPA and no frontend assets under resources/
    (mode "scaffold"); an existing Laravel app (artisan present) is topped up
    with only the missing configs and Scramble wiring (mode "top-up"); a
    non-Laravel PHP project (composer.json without artisan) is refused with
    success=False rather than scaffolded over.
    NESTI_BACKEND=rust, or an existing Laravel for Rust app, works the same way
    with the API-only Rust skeleton, without Scramble and domain_focused.
    Returns created: bool, mode: str, reason: str, and output: str.
    domain_focused (scaffold only) also adds stemizer/laravel-domain-repositories
    and moves User to app/Domains/User with an auto-bound repository pair.
    spa_path (separated layout, repo_path = the Laravel API folder) tops up
    that SPA folder with the Vitest/Playwright configs and package.json keys.
    The SPA starter kit is not exposed over MCP.
    """
    return tool_laravel_bootstrap(repo_path, spa_path, domain_focused)
