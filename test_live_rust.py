"""
test_live_rust.py – real-container proof of the Laravel for Rust + SPA pipeline.

OPT-IN, like test_live_laravel.py: needs Docker, outbound network and the images

    docker compose build nesti-sandbox-node nesti-sandbox-e2e
    docker compose --profile rust build nesti-sandbox-rust

What it proves, in order:
  1. an empty webservice/ becomes the API-only Laravel for Rust scaffold
  2. cargo fmt + clippy + test go green on the PostgreSQL sidecar
  3. the starter kit: its Rust tests, Vitest and Playwright (NESTI_FRONTEND's SPA) all green
  4. a wrong assertion is red and names its test; an unused variable is red from clippy;
     a badly formatted file is formatted
  5. sources older than the sandbox image are really compiled (never the image's own build)
  6. no container or network survives, and every backend file belongs to the caller

Run:  python test_live_rust.py [--keep]
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

os.environ["NESTI_BACKEND"] = "rust"

import docker  # noqa: E402

from frontend_runner import FrontendRunner  # noqa: E402
from graph.tools import tool_docker_run_tests, tool_laravel_bootstrap, tool_starter_kit  # noqa: E402
from test_live_laravel import _BROWSER_RUN, _OUTPUT_TAIL, StepFailed, _fail, _record, _summary  # noqa: E402

_STARTER_TESTS = ("tests/auth_api.rs", "tests/users_api.rs", "tests/seeders.rs")


def _sandbox_leftovers(client: docker.DockerClient) -> set[str]:
    """Names of every sidecar container and run network that exists now."""
    names = {c.name for c in client.containers.list(all=True)} | {n.name for n in client.networks.list()}
    return {name for name in names if name.startswith(("nesti-pg-", "nesti-run-"))}


def _cargo(step: str, app: Path) -> tuple[bool, str]:
    """Run the backend layer; an infrastructure error fails *step*."""
    result = tool_docker_run_tests(str(app))
    if not result["success"]:
        _fail(step, result["error"][-_OUTPUT_TAIL:])
    return result["result"]["passed"], result["result"]["output"]


def _green(step: str, app: Path) -> str:
    """The backend layer's output; fails *step* when it is red."""
    passed, output = _cargo(step, app)
    if not passed:
        _fail(step, output[-_OUTPUT_TAIL:])
    return output


def _red(step: str, app: Path, expected: str) -> None:
    """Fail *step* unless the backend layer is red and its output holds *expected*."""
    passed, output = _cargo(step, app)
    if passed or expected not in output:
        _fail(step, f"{'green' if passed else 'red'}, expected red with {expected!r}:\n{output[-_OUTPUT_TAIL:]}")


def step_bootstrap(app: Path) -> None:
    step = "1. greenfield bootstrap"
    result = tool_laravel_bootstrap(str(app))
    if not result["success"]:
        _fail(step, result["error"][-_OUTPUT_TAIL:])
    missing = [name for name in ("Cargo.toml", "Cargo.lock", "src/app.rs", "README.md") if not (app / name).is_file()]
    unwanted = [name for name in ("package.json", "resources/js", "target") if (app / name).exists()]
    if missing or unwanted:
        _fail(step, f"missing {missing}, unwanted {unwanted}")
    _record(step, True, result["result"]["reason"])


def step_scaffold_tests(app: Path) -> None:
    step = "2. cargo fmt + clippy + test on the scaffold"
    started = time.monotonic()
    _green(step, app)
    _record(step, True, f"{time.monotonic() - started:.0f}s")


def step_starter_kit(repo: Path, app: Path) -> None:
    step = "3a. starter kit: backend"
    result = tool_starter_kit(str(repo), app.name, "frontend")
    if not result["success"]:
        _fail(step, result["error"][-_OUTPUT_TAIL:])
    if not result["result"]["backend"]:
        _fail(step, f"the backend was left alone: {result['result']['reason']}")
    output = _green(step, app)
    missing = [name for name in _STARTER_TESTS if f"Running {name}" not in output]
    if missing:
        _fail(step, f"{missing} did not run:\n{output[-_OUTPUT_TAIL:]}")
    _record(step, True, result["result"]["reason"])

    spa = str(repo / "frontend")
    passed, output = FrontendRunner().run_vitest(spa)
    if not passed:
        _fail("3b. starter kit: Vitest", output[-_OUTPUT_TAIL:])
    _record("3b. starter kit: Vitest", True)
    passed, output = FrontendRunner().run_playwright(spa)
    if not passed or not _BROWSER_RUN.search(output):
        _fail("3c. starter kit: Playwright", output[-_OUTPUT_TAIL:])
    _record("3c. starter kit: Playwright", True, _BROWSER_RUN.search(output).group(0))


def step_gate(app: Path) -> None:
    home, web = app / "tests/home.rs", app / "src/routes/web.rs"
    test, route = home.read_text(encoding="utf-8"), web.read_text(encoding="utf-8")

    step = "4a. a wrong assertion is red"
    home.write_text(test.replace('"ok"', '"wrong"'), encoding="utf-8")
    _red(step, app, "test the_home_route_answers_with_json ... FAILED")
    _record(step, True)
    home.write_text(test, encoding="utf-8")

    step = "4b. an unused variable is red"
    web.write_text(route.replace("    route.get(", "    let unused = 1;\n    route.get(", 1), encoding="utf-8")
    _red(step, app, "unused variable: `unused`")
    _record(step, True)

    step = "4c. a badly formatted file is formatted"
    web.write_text(route.replace("    route.fallback(", "          route.fallback("), encoding="utf-8")
    _green(step, app)
    if web.read_text(encoding="utf-8") != route:
        _fail(step, web.read_text(encoding="utf-8"))
    _record(step, True)


def step_old_sources(app: Path) -> None:
    """Cargo compares file times: sources older than the image must not reuse the skeleton's binaries."""
    step = "5. sources older than the image are compiled"
    web = app / "src/routes/web.rs"
    route = web.read_text(encoding="utf-8")
    web.write_text(route.replace('"ok"', '"broken"'), encoding="utf-8")
    old = time.time() - 365 * 86400
    for path in app.rglob("*"):
        os.utime(path, (old, old))
    _red(step, app, "test the_home_route_answers_with_json ... FAILED")
    web.write_text(route, encoding="utf-8")
    _record(step, True)


def step_clean(app: Path, client: docker.DockerClient, before: set[str]) -> None:
    step = "6. nothing left behind"
    left = _sandbox_leftovers(client) - before
    foreign = [str(path) for path in app.rglob("*") if path.lstat().st_uid != os.getuid()]
    if left or foreign:
        _fail(step, f"containers/networks {sorted(left)}, files of another user {foreign[:5]}")
    _record(step, True)


def _remove_workspace(repo: Path, client: docker.DockerClient) -> None:
    """Delete *repo*; the Node and E2E sandboxes ran as root, so a container empties the folder first."""
    container = None
    try:
        container = client.containers.run(
            os.environ.get("DOCKER_SANDBOX_NODE_IMAGE", "nesti-sandbox-node"),
            ["find", "/workspace", "-mindepth", "1", "-delete"],
            volumes={str(repo): {"bind": "/workspace", "mode": "rw"}}, network_disabled=True, detach=True,
        )
        container.wait(timeout=300)
    except Exception as exc:  # pylint: disable=broad-except
        print(f"\ncleanup container failed: {exc}")
    finally:
        if container is not None:
            container.remove(force=True, v=True)
    shutil.rmtree(repo, ignore_errors=True)
    if repo.exists():
        print(f"\nroot-owned leftovers in {repo}; remove them with:\n"
              f"  docker run --rm -v /tmp:/hosttmp alpine rm -rf /hosttmp/{repo.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", action="store_true", help="keep the temporary workspace for inspection")
    args = parser.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(levelname)s %(name)s – %(message)s")

    repo = Path(tempfile.mkdtemp(prefix="nesti-live-rust-"))
    app = repo / "webservice"
    print(f"workspace: {repo}")
    client = docker.from_env()
    before = _sandbox_leftovers(client)
    try:
        step_bootstrap(app)
        step_scaffold_tests(app)
        step_starter_kit(repo, app)
        step_gate(app)
        step_old_sources(app)
        step_clean(app, client, before)
    except StepFailed:
        pass
    finally:
        exit_code = _summary()
        if args.keep:
            print(f"\nworkspace kept at {repo}")
        else:
            _remove_workspace(repo, client)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
