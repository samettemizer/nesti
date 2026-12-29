"""
test_projects.py – host-side `nesti /project` (scripts/nesti_projects.py) in a temporary
Nesti root: the projects registry, the in-place .env rewrite, edit validation, the
guarded switch (claims via a fake `docker exec nesti-redis`, recreate via a fake
Compose) and the launcher routing. Never the checkout's .env or state/.

Run:  .venv/bin/python tests/test_projects.py
"""

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import nesti_projects as npj  # noqa: E402

_failures = 0
_TMP = tempfile.TemporaryDirectory(prefix="nesti-projects-test-")
BASE = Path(_TMP.name)
ROOT = BASE / "nesti"
(ROOT / "state").mkdir(parents=True)
SHOP, API = BASE / "shop", BASE / "api"
SHOP.mkdir()
API.mkdir()
REGISTRY = ROOT / "state" / "projects.json"
ENV_FILE = ROOT / ".env"
GITHUB_TOKEN = "ghp-SENTINEL-github-token-0123"
ENV_TEXT = """# Nesti settings – comments and order stay
NESTI_FORGE=github

# GitHub
NESTI_GITHUB_URL=https://github.com
NESTI_GITHUB_API_URL=https://api.github.com
NESTI_GITHUB_REPOSITORY=Acme/Shop
NESTI_GITHUB_TOKEN=%s
NESTI_GITHUB_DEFAULT_BRANCH=main
NESTI_GITLAB_URL=https://gitlab.example.com
NESTI_GITLAB_TOKEN=
NESTI_GITLAB_REPOSITORY=owner/your-repo
NESTI_GITLAB_USE_SSH=true
NESTI_GITLAB_REPO_SSH=git@gitlab.example.com:owner/your-repo.git
NESTI_GITLAB_REPO_HTTPS=https://gitlab.example.com/owner/your-repo.git
NESTI_GIT_AUTHOR_NAME='Nesti developer'
export LOG_LEVEL=INFO  # trailing comment
NESTI_PROJECT_PATH=%s
NESTI_APP_MODE=spa
""" % (GITHUB_TOKEN, SHOP)
SHOP_ID, API_ID, GONE_ID = "github.com/acme/shop", "gitlab.example.com/acme/api", "github.com/acme/gone"
UP = ["docker", "compose", "up", "-d", "--no-build", "--force-recreate", "nesti-orchestrator", "nesti-mcp", "nesti-stats"]
BUILD = ["docker", "compose", "--profile", "rust", "build", "nesti-sandbox-rust"]


def check(condition, message):
    global _failures
    print(("  ✓ " if condition else "  ✗ ") + message)
    if not condition:
        _failures += 1


class FakeDocker:
    """Records argv; answers `redis-cli --scan` from ``claims`` and Compose with ``up_exit`` / ``build_exit``."""

    def __init__(self, claims=(), redis_exit=0, up_exit=0, claims_after_up=(), build_exit=0, claims_after_build=(),
                 during_build=lambda: None):
        self.calls, self.claims, self.redis_exit, self.up_exit = [], list(claims), redis_exit, up_exit
        self.claims_after_up = list(claims_after_up)
        self.build_exit, self.claims_after_build, self.env_at_build = build_exit, list(claims_after_build), None
        self.during_build = during_build

    def __call__(self, argv, cwd=None, env=None, timeout=None, stream=False, merge_output=False):
        self.calls.append((list(argv), cwd))
        if argv[:4] == ["docker", "exec", "nesti-redis", "redis-cli"]:
            if self.redis_exit:
                return self.redis_exit, "Error response from daemon: No such container: nesti-redis"
            prefix = argv[-1][:-1]
            return 0, "".join(key + "\n" for key in self.claims if key.startswith(prefix))
        if "build" in argv:
            self.env_at_build = env_text()
            self.claims += self.claims_after_build
            self.during_build()
            return self.build_exit, ""
        if "up" in argv:
            self.claims += self.claims_after_up
            return self.up_exit, ""
        return 0, ""

    def ups(self):
        return [(argv, cwd) for argv, cwd in self.calls if "up" in argv]

    def builds(self):
        return [(argv, cwd) for argv, cwd in self.calls if "build" in argv]

    def scans(self):
        return [argv[-1] for argv, _ in self.calls if "redis-cli" in argv]


class Terminal(io.StringIO):
    def isatty(self):
        return True


def run(*argv, docker=None, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
            mock.patch("sys.stdin", stdin or io.StringIO()):
        code = npj.main(list(argv), root=str(ROOT), runner=docker or FakeDocker(), compose=["docker", "compose"])
    return code, out.getvalue(), err.getvalue()


def registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8"))["projects"]


def env_text():
    return ENV_FILE.read_text(encoding="utf-8")


def reset(projects=None):
    """The .env above and a registry holding the shop (current), an API and a vanished project."""
    ENV_FILE.write_text(ENV_TEXT, encoding="utf-8")
    os.chmod(str(ENV_FILE), 0o600)
    base = {"branch": "main", "app_mode": "spa", "frontend": "primevue", "last_orchestrated": None}
    npj.save(str(REGISTRY), {"version": 1, "projects": projects if projects is not None else {
        SHOP_ID: dict(base, forge="github", url="https://github.com", api_url="https://api.github.com",
                      repository="Acme/Shop", path=str(SHOP), last_orchestrated="2026-12-17T08:00:00Z"),
        API_ID: dict(base, forge="gitlab", url="https://gitlab.example.com", repository="acme/api", path=str(API),
                     app_mode="api", last_orchestrated="2026-12-18T09:30:00Z"),
        GONE_ID: dict(base, forge="github", url="https://github.com", api_url="https://api.github.com",
                      repository="acme/gone", path=str(BASE / "gone")),
    }})


# ── registry ──────────────────────────────────────────────────────────────
print("\n── registry ──")
ENV_FILE.write_text(ENV_TEXT, encoding="utf-8")
code, out, err = run("list")
saved = REGISTRY.read_text(encoding="utf-8")
check(code == 0 and list(registry()) == [SHOP_ID] and SHOP_ID + "  CURRENT  never orchestrated" in out,
      "list adds the .env project, keyed by the lower-case forge identity, with a CURRENT badge")
check(GITHUB_TOKEN not in saved + out + err and "token" not in json.dumps(registry()),
      "no token reaches projects.json or the listing")
check(stat.S_IMODE(os.stat(str(REGISTRY)).st_mode) == 0o644 and sorted(os.listdir(str(ROOT / "state"))) == ["projects.json"],
      "the registry is replaced atomically: mode 0644, no temp file left behind")
entry = npj.record(str(REGISTRY), npj._env(str(ROOT)), orchestrated=True)
stamp = entry["last_orchestrated"]
run("list")
check(stamp and registry()[SHOP_ID]["last_orchestrated"] == stamp,
      "an orchestrated claim sets last orchestrated; a menu refresh keeps it")
check(npj.from_env({"NESTI_GITLAB_URL": "https://gitlab.example.com/", "NESTI_GITLAB_REPOSITORY": "grp/sub/app"})
      == {"forge": "gitlab", "url": "https://gitlab.example.com", "repository": "grp/sub/app", "branch": "main",
          "path": "", "backend": "php", "app_mode": "spa", "frontend": "primevue"}
      and npj.from_env({"NESTI_FORGE": "bitbucket", "NESTI_GITHUB_REPOSITORY": "a/b"}) is None
      and npj.from_env({"NESTI_FORGE": "gitlab", "NESTI_GITLAB_REPOSITORY": "a/b"}) is None,
      "from_env follows forge.py's defaults (unset forge = gitlab) and refuses an incomplete project")
check(npj.from_env({"NESTI_GITHUB_REPOSITORY": "a/b", "NESTI_FORGE": "github", "NESTI_BACKEND": " Rust "})["backend"] == "rust",
      "from_env reads NESTI_BACKEND as the orchestrator does (trimmed, any case)")
check(not npj.token_set({"NESTI_GITLAB_TOKEN": "your_gitlab_personal_access_token_here"}, "gitlab")
      and not npj.token_set({"NESTI_GITLAB_TOKEN": "  "}, "gitlab") and npj.token_set({"NESTI_GITHUB_TOKEN": "x"}, "github"),
      "a placeholder or blank token counts as not set")

reset()
code, out, _ = run("list")
lines = out.splitlines()
check(code == 0 and [line.split("  ")[0] for line in lines] == [API_ID, SHOP_ID, GONE_ID]
      and lines[1].startswith(SHOP_ID + "  CURRENT  last orchestrated 2026-12-17 08:00 UTC")
      and lines[2] == GONE_ID + "  NotFound  never orchestrated" and "CURRENT" not in lines[0],
      "most recently orchestrated first, never orchestrated last; NotFound for a missing folder")
code, out, _ = run("list", "--json")
rows = {row["identity"]: row for row in json.loads(out)}
check(rows[SHOP_ID]["current"] and rows[SHOP_ID]["token_set"] and not rows[API_ID]["token_set"]
      and rows[GONE_ID]["missing"] and GITHUB_TOKEN not in out,
      "--json rows carry current, missing and token_set, never a token")
check("backend" not in json.dumps(registry()[API_ID]) and rows[API_ID]["backend"] == "php"
      and "  backend:        php\n" in run("show", API_ID)[1],
      "an entry recorded before the backend setting reads as php")
code, out, _ = run("show", "GitHub.com/Acme/Shop")
check(code == 0 and "token:          set (NESTI_GITHUB_TOKEN)" in out and "local path:     %s\n" % SHOP in out
      and GITHUB_TOKEN not in out,
      "show prints the settings and only whether the forge token is set")
code, out, _ = run("show", API_ID)
check("token:          not set (NESTI_GITLAB_TOKEN)" in out and "app mode:       api" in out, "show of a GitLab project")
code, _, err = run("show", "github.com/nobody/here")
check(code == 2 and "unknown project" in err, "an unknown project is a usage error")
REGISTRY.write_text('{"version": 9, "projects": {}}', encoding="utf-8")
code, _, err = run("list")
check(code == 1 and "not a version 1 projects registry" in err, "a foreign registry version is refused, not overwritten")

# ── edits ─────────────────────────────────────────────────────────────────
print("\n── edits ──")
a_file = BASE / "a-file"
a_file.write_text("")
link = BASE / "link"
link.symlink_to(API)
invalid = [
    (API_ID, "forge", "bitbucket"), (API_ID, "repository", "noslash"), (SHOP_ID, "repository", "a/b/c"),
    (API_ID, "url", "ftp://gitlab.example.com"), (API_ID, "url", "https://$HOST"), (API_ID, "branch", "-x"),
    (API_ID, "path", "relative/dir"), (API_ID, "path", str(BASE / "missing")), (API_ID, "path", str(a_file)),
    (API_ID, "path", str(link)), (API_ID, "app_mode", "web"), (API_ID, "frontend", "svelte"),
    (API_ID, "branch", "ma'in"), (API_ID, "token", "x"), (API_ID, "backend", "go"),
]
for project, field, value in invalid:
    reset()
    before = (env_text(), REGISTRY.read_bytes())
    code, _, err = run("set", project, field, value)
    check(code == 2 and (env_text(), REGISTRY.read_bytes()) == before,
          "invalid %s %r is rejected (exit 2) and changes nothing" % (field, value))
reset(dict(json.loads(REGISTRY.read_text())["projects"], **{"gitlab.example.com/grp/sub/app": {
    "forge": "gitlab", "url": "https://gitlab.example.com", "repository": "grp/sub/app", "branch": "main",
    "path": str(API), "app_mode": "spa", "frontend": "primevue", "last_orchestrated": None}}))
code, _, err = run("set", "gitlab.example.com/grp/sub/app", "forge", "github")
check(code == 2 and "change the repository first" in err, "a forge change keeps the repository rule of the new forge")

reset()
before_env = env_text()
docker = FakeDocker()
code, out, _ = run("set", API_ID, "branch", "develop", docker=docker)
check(code == 0 and registry()[API_ID]["branch"] == "develop" and env_text() == before_env and not docker.calls,
      "editing another project changes only the registry: .env untouched, nothing recreated")
code, _, _ = run("set", API_ID, "repository", "acme/api-v2")
moved = registry()
check(code == 0 and API_ID not in moved and moved["gitlab.example.com/acme/api-v2"]["last_orchestrated"]
      == "2026-12-18T09:30:00Z",
      "a repository edit re-keys the project and keeps its last orchestration")
code, _, err = run("set", "gitlab.example.com/acme/api-v2", "url", "https://GitHub.com")
check(code == 0 and "github.com/acme/api-v2" in registry(), "a server URL edit re-keys by the new host")
code, _, err = run("set", "github.com/acme/api-v2", "forge", "github")
check(code == 0 and registry()["github.com/acme/api-v2"]["api_url"] == "https://api.github.com",
      "a forge edit resets the server to the forge's default (GitHub: api.github.com)")
code, _, err = run("set", "github.com/acme/api-v2", "repository", "acme/shop")
check(code == 2 and "already a project" in err, "an edit onto another project's identity is refused")
code, _, _ = run("set", GONE_ID, "url", "https://github.example.com/")
check(code == 0 and registry()["github.example.com/acme/gone"]["api_url"] == "https://github.example.com/api/v3",
      "a GitHub Enterprise server URL derives its /api/v3 API URL")

reset()
docker = FakeDocker()
code, out, err = run("set", SHOP_ID, "path", str(API) + "/", "--yes", docker=docker)
expected = (ENV_TEXT.replace("NESTI_PROJECT_PATH=%s" % SHOP, "NESTI_PROJECT_PATH=%s" % API)
            + "NESTI_BACKEND=php\nNESTI_FRONTEND=primevue\n")
check(code == 0 and env_text() == expected and stat.S_IMODE(os.stat(str(ENV_FILE)).st_mode) == 0o600,
      "editing the current project rewrites its .env key in place, appends a missing key, keeps comments and mode")
check(docker.scans() == ["nesti:claim:github.com/acme/shop:*"] and docker.ups() == [(UP, str(ROOT))]
      and registry()[SHOP_ID]["path"] == str(API),
      "then the guarded recreate: claims checked, the three .env containers recreated from the Nesti root")
reset()
docker = FakeDocker(claims=["nesti:claim:github.com/acme/shop:11", "nesti:claim:gitlab.example.com/acme/api:3"])
before = (env_text(), REGISTRY.read_bytes())
code, _, err = run("set", SHOP_ID, "branch", "develop", "--yes", docker=docker)
check(code == 1 and "issue #11" in err and "#3" not in err and (env_text(), REGISTRY.read_bytes()) == before
      and not docker.ups(),
      "editing the current project is refused while the orchestrator holds one of its claims")

# ── switch ────────────────────────────────────────────────────────────────
print("\n── switch ──")
reset()
docker = FakeDocker()
code, out, err = run("switch", API_ID, "--yes", docker=docker)
env = npj._env(str(ROOT))
check(code == 0 and env["NESTI_FORGE"] == "gitlab" and env["NESTI_GITLAB_URL"] == "https://gitlab.example.com"
      and env["NESTI_GITLAB_REPOSITORY"] == "acme/api"
      and env["NESTI_GITLAB_REPO_HTTPS"] == "https://gitlab.example.com/acme/api.git"
      and env["NESTI_GITLAB_REPO_SSH"] == "git@gitlab.example.com:acme/api.git"
      and env["NESTI_PROJECT_PATH"] == str(API) and env["NESTI_APP_MODE"] == "api",
      "switch writes the project's forge, repository, clone URLs, path and mode into .env")
check(env["NESTI_GITHUB_REPOSITORY"] == "Acme/Shop" and env["NESTI_GITHUB_TOKEN"] == GITHUB_TOKEN
      and env["NESTI_GITLAB_USE_SSH"] == "true" and env["NESTI_GIT_AUTHOR_NAME"] == "Nesti developer"
      and "# Nesti settings – comments and order stay\n" in env_text(),
      "the other forge's keys, tokens, server settings and comments stay as they were")
check(docker.ups() == [(UP, str(ROOT))] and not docker.builds()
      and docker.scans() == ["nesti:claim:github.com/acme/shop:*"] * 2
      and "NESTI_GITLAB_TOKEN is not set" in err and "Nesti now works on %s" % API_ID in out,
      "the switch checks the old project's claims, recreates, re-checks and warns about the missing token")
code, out, _ = run("list")
check([line for line in out.splitlines() if "CURRENT" in line][0].startswith(API_ID),
      "after the switch the target is the CURRENT project")
docker = FakeDocker()
code, out, _ = run("switch", API_ID, docker=docker)
check(code == 0 and "already the current project" in out and not docker.calls, "switching to the current project is a no-op")

for label, project, docker, needle in (
        ("a NotFound target", GONE_ID, FakeDocker(), "does not exist"),
        ("a running issue of the current project", API_ID, FakeDocker(claims=["nesti:claim:github.com/acme/shop:7"]),
         "issue #7"),
        ("an unreachable Redis", API_ID, FakeDocker(redis_exit=1), "cannot check")):
    reset()
    before = (env_text(), REGISTRY.read_bytes())
    code, _, err = run("switch", project, "--yes", docker=docker)
    check(code == 1 and needle in err and (env_text(), REGISTRY.read_bytes()) == before and not docker.ups(),
          "a switch is refused for %s and changes nothing" % label)
reset()
before = env_text()
code, _, err = run("switch", API_ID)
check(code == 2 and "--yes" in err and env_text() == before, "without a terminal a switch needs --yes")
code, _, err = run("switch", API_ID, stdin=Terminal("n\n"))
check(code == 1 and "cancelled" in err and env_text() == before, "answering no on a terminal changes nothing")
code, _, _ = run("switch", API_ID, stdin=Terminal("y\n"))
check(code == 0 and npj._env(str(ROOT))["NESTI_FORGE"] == "gitlab", "answering yes switches")
reset()
docker = FakeDocker(claims_after_up=["nesti:claim:github.com/acme/shop:12"])
code, _, err = run("switch", API_ID, "--yes", docker=docker)
check(code == 0 and "issue #12 of github.com/acme/shop was claimed during the switch" in err,
      "a claim taken between the check and the recreate is reported with how to release it")
reset()
code, _, err = run("switch", API_ID, "--yes", docker=FakeDocker(up_exit=1))
check(code == 1 and "docker compose up failed" in err and npj._env(str(ROOT))["NESTI_FORGE"] == "gitlab",
      "a failed recreate is an error naming the .env already written")

# ── Rust backend ──────────────────────────────────────────────────────────
print("\n── Rust backend ──")
for label, args in (("switching to a Rust project", ("switch", API_ID)),
                    ("setting the current project's backend to rust", ("set", SHOP_ID, "backend", "rust"))):
    reset()
    if args[0] == "switch":
        code, _, _ = run("set", API_ID, "backend", "rust")
        check(code == 0 and registry()[API_ID]["backend"] == "rust", "set backend rust is saved for another project")
    before = (env_text(), REGISTRY.read_bytes())
    docker = FakeDocker()
    code, _, _ = run(*args, "--yes", docker=docker)
    check(code == 0 and docker.builds() == [(BUILD, str(ROOT))] and docker.env_at_build == before[0]
          and docker.ups() == [(UP, str(ROOT))] and docker.calls.index((BUILD, str(ROOT))) < docker.calls.index((UP, str(ROOT)))
          and npj._env(str(ROOT))["NESTI_BACKEND"] == "rust",
          "%s builds its sandbox image, then writes .env and recreates" % label)
    for reason, docker, needle in (
            ("a failed build", FakeDocker(build_exit=1), "building nesti-sandbox-rust failed"),
            ("an issue claimed during the build", FakeDocker(claims_after_build=["nesti:claim:%s:9" % SHOP_ID]),
             "issue #9")):
        ENV_FILE.write_text(before[0], encoding="utf-8")
        REGISTRY.write_bytes(before[1])
        code, _, err = run(*args, "--yes", docker=docker)
        check(code == 1 and needle in err and (env_text(), REGISTRY.read_bytes()) == before and docker.builds()
              and not docker.ups(), "%s is refused after %s and changes nothing" % (label, reason))


def other_terminal():
    """While the image builds: an issue is claimed and finished, and another terminal edits both projects."""
    npj.record(str(REGISTRY), npj._env(str(ROOT)), orchestrated=True)
    for project in (API_ID, SHOP_ID):
        check(run("set", project, "branch", "develop", "--yes")[0] == 0, "(edit of %s during the build)" % project)


def renamed_meanwhile():
    check(run("set", SHOP_ID, "repository", "acme/shop-v2", "--yes")[0] == 0, "(current project renamed during the build)")


for args, branch_key in ((("switch", API_ID), "NESTI_GITLAB_DEFAULT_BRANCH"),
                         (("set", SHOP_ID, "backend", "rust"), "NESTI_GITHUB_DEFAULT_BRANCH")):
    reset()
    run("set", API_ID, "backend", "rust")
    docker = FakeDocker(during_build=other_terminal)
    code, _, _ = run(*args, "--yes", docker=docker)
    env, saved = npj._env(str(ROOT)), registry()
    check(code == 0 and env["NESTI_BACKEND"] == "rust" and env[branch_key] == "develop"
          and saved[API_ID]["branch"] == saved[SHOP_ID]["branch"] == "develop"
          and saved[SHOP_ID]["last_orchestrated"] > "2026-12-17T08:00:00Z",
          "%s keeps the claim and the edits recorded during its image build, in the registry and .env" % args[0])
    reset()
    run("set", API_ID, "backend", "rust")
    docker = FakeDocker(during_build=renamed_meanwhile)
    code, _, err = run(*args, "--yes", docker=docker)
    check(code == 1 and "changed during the build" in err and not docker.ups()
          and npj._env(str(ROOT))["NESTI_GITHUB_REPOSITORY"] == "acme/shop-v2" and "github.com/acme/shop-v2" in registry(),
          "%s is refused when the current project changed during its image build" % args[0])


class EditingTerminal(Terminal):
    """Another terminal sets the target's backend to rust while the question is open."""

    def readline(self, *args):
        run("set", API_ID, "backend", "rust")
        return super().readline(*args)


reset()
before, docker = env_text(), FakeDocker()
code, _, err = run("switch", API_ID, docker=docker, stdin=EditingTerminal("y\n"))
check(code == 1 and "backend of %s changed meanwhile" % API_ID in err and env_text() == before
      and registry()[API_ID]["backend"] == "rust" and not docker.builds() and not docker.ups(),
      "a switch never writes rust into .env without having built its image")

# ── Windows paths ─────────────────────────────────────────────────────────
print("\n── Windows paths ──")
with mock.patch.object(npj, "WINDOWS", True):
    check(npj.host_path("/run/desktop/mnt/host/c/Users/me/shop") == "C:/Users/me/shop"
          and npj.env_path("D:/work/shop") == "/run/desktop/mnt/host/d/work/shop",
          "Docker Desktop's NESTI_PROJECT_PATH maps to and from a drive path, as install.sh writes it")
check(npj.host_path("/run/desktop/mnt/host/c/x") == "/run/desktop/mnt/host/c/x" and npj.env_path("/srv/x") == "/srv/x",
      "other systems keep paths unchanged")

# ── launcher ──────────────────────────────────────────────────────────────
print("\n── launcher ──")
home = BASE / "launcher"
(home / "scripts").mkdir(parents=True)
for name in ("nesti", "nesti_projects.py", "nesti_plugins.py"):
    shutil.copyfile(str(REPO / "scripts" / name), str(home / "scripts" / name))
(home / ".env").write_text(ENV_TEXT, encoding="utf-8")
fake_bin = BASE / "bin"
fake_bin.mkdir()
(fake_bin / "docker").write_text('#!/bin/sh\ncase "$1" in inspect) echo true ;; *) echo "docker $*" ;; esac\n')
(fake_bin / "docker").chmod(0o755)
(fake_bin / "python3").symlink_to(sys.executable)
launcher_env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
launcher_env.update(PATH="%s:/usr/bin:/bin" % fake_bin, NESTI_NO_UPDATE_CHECK="1")
result = subprocess.run(["sh", str(home / "scripts" / "nesti"), "/project", "list"], env=launcher_env,
                        stdin=subprocess.DEVNULL, capture_output=True, text=True)
check(result.returncode == 0 and result.stdout.startswith(SHOP_ID + "  CURRENT") and "docker exec" not in result.stdout
      and (home / "state" / "projects.json").is_file(),
      "nesti /project runs the host script on its own checkout, never docker exec")

print("\n%s" % ("All project checks passed." if not _failures else "%d project check(s) FAILED." % _failures))
sys.exit(1 if _failures else 0)
