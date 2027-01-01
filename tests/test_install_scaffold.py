"""
test_install_scaffold.py – install.sh's empty-repository scaffold: the checkout
emptiness rule, the initial commit and its push (shell functions sliced from
install.sh, real Git against temporary bare remotes) and the one-shot
scripts/scaffold_project.py entrypoint with the pipeline tools stubbed.
No network, Docker, Redis, Qdrant or tokens.

Run:  .venv/bin/python tests/test_install_scaffold.py
"""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

_failures = 0
_TMP = tempfile.TemporaryDirectory(prefix="nesti-install-scaffold-")
BASE = Path(_TMP.name)
INSTALLER = (REPO / "install.sh").read_text()
FUNCTIONS = INSTALLER[INSTALLER.index("git_https() {"):INSTALLER.index('if [ "$NESTI_FORGE" = github ]; then\n    GIT_REMOTE=')]
# install.sh's own ERR trap: a false "failed during" line on a successful step is a bug too.
ERR_TRAP = next(line for line in INSTALLER.splitlines() if line.startswith("trap ") and line.endswith(" ERR"))
SUBJECT = "feat: initial Nesti orchestrator setup"

# No configured identity: Git could still guess one from the account name and host name.
_no_identity = BASE / "gitconfig-none"
_no_identity.write_text("[init]\n\tdefaultBranch = master\n")
GIT_ENV = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "EMAIL"))}
GIT_ENV.update({"GIT_CONFIG_GLOBAL": str(_no_identity), "GIT_CONFIG_NOSYSTEM": "1"})


def check(condition, message):
    global _failures
    print(("  ✓ " if condition else "  ✗ ") + message)
    if not condition:
        _failures += 1


def git(cwd, *args, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env=env or GIT_ENV).stdout.strip()


def shell(body, env=None, **variables):
    """Run *body* after install.sh's checkout functions with *variables* set; → CompletedProcess."""
    assignments = "".join("%s=%s\n" % (name, shlex_quote(value)) for name, value in variables.items())
    script = 'set -Eeuo pipefail\nSTEP="project scaffold"\n%s\n%s%s\n%s' % (ERR_TRAP, assignments, FUNCTIONS, body)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env or GIT_ENV)


def shlex_quote(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


def bare_remote(name, readme=False):
    """A bare remote (HEAD → main, like a forge's default branch) without any branch, or with one README.md commit."""
    remote = BASE / ("%s.git" % name)
    git(BASE, "init", "-q", "--bare", "-b", "main", str(remote))
    if readme:
        seed = BASE / ("%s-seed" % name)
        git(BASE, "init", "-q", "-b", "main", str(seed))
        (seed / "README.md").write_text("# project\n")
        git(seed, "add", "README.md")
        git(seed, "-c", "user.name=Owner", "-c", "user.email=owner@example.invalid", "commit", "-q", "-m", "readme")
        git(seed, "push", "-q", str(remote), "main")
    return remote


def scaffolded_clone(remote, name):
    """Clone *remote* and add what the scaffold writes (a backend plus an ignored vendor/)."""
    checkout = BASE / name
    git(BASE, "clone", "-q", str(remote), str(checkout))
    (checkout / "webservice" / "vendor").mkdir(parents=True)
    (checkout / "webservice" / "artisan").write_text("#!/usr/bin/env php\n")
    (checkout / "webservice" / ".gitignore").write_text("/vendor\n")
    (checkout / "webservice" / "vendor" / "autoload.php").write_text("<?php\n")
    return checkout


# ---------------------------------------------------------------------------
print("[1] Empty checkout: nothing besides .git and a README.md file")
cases = {
    "only .git": ({".git/HEAD": "ref: refs/heads/main\n"}, True),
    ".git and README.md": ({".git/HEAD": "x", "README.md": "# p\n"}, True),
    "README.md and another file": ({".git/HEAD": "x", "README.md": "# p\n", "LICENSE": "MIT\n"}, False),
    "a dotfile": ({".git/HEAD": "x", ".gitignore": "/vendor\n"}, False),
    "README.md as a folder": ({".git/HEAD": "x", "README.md/x": ""}, False),
}
for label, (files, expected) in cases.items():
    folder = BASE / ("empty-" + label.replace(" ", "-"))
    for rel, content in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(content)
    result = shell('checkout_empty "$DIR"', DIR=folder)
    check((result.returncode == 0) == expected, "%s → %s" % (label, "empty" if expected else "not empty"))

print("\n[1b] Backend detection: the first Laravel app in the checkout or one of its folders")
check(subprocess.run(["bash", "-n", str(REPO / "install.sh")]).returncode == 0, "bash -n install.sh")
rust_app = '[package]\nname = "app"\n\n[dependencies]\nlaravel-rust = { version = "0.7" }\n'
backends = {
    "empty folder": ({}, None),
    "root Rust app": ({"Cargo.toml": rust_app}, ("rust", "")),
    "Rust app in webservice": ({"README.md": "# p\n", "webservice/Cargo.toml": rust_app}, ("rust", "/webservice")),
    "root PHP app": ({"artisan": "", "composer.json": "{}"}, ("php", "")),
    "PHP app in webservice": ({"frontend/package.json": "{}", "webservice/artisan": ""}, ("php", "/webservice")),
    "unrelated Cargo.toml": ({"Cargo.toml": '[dependencies]\nlaravel-rust-utils = "1"\n'}, None),
}
for label, (files, expected) in backends.items():
    folder = BASE / ("backend " + label)
    folder.mkdir()
    for rel, content in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(content)
    result = shell('if detect_backend "$DIR"; then echo "$NESTI_BACKEND|$BACKEND_DIR"; else echo "none|$NESTI_BACKEND"; fi',
                   DIR=folder, NESTI_BACKEND="kept")
    wanted = "none|kept" if expected is None else "%s|%s%s" % (expected[0], folder, expected[1])
    check(result.returncode == 0 and result.stdout == wanted + "\n" and not result.stderr,
          "%s → %s" % (label, expected[0] if expected else "asked"))

print("\n[1c] Platform API prompts: install.sh's own .env helpers and API loop, without a terminal")
helpers = INSTALLER[INSTALLER.index("# Prints the value of the first KEY="):INSTALLER.index('if [ ! -f "$ENV_FILE" ]')]
api_loop = INSTALLER[INSTALLER.index("for api in "):INSTALLER.index("done\n# Kept:")] + "done\n"
api_loop += INSTALLER[INSTALLER.index("# Kept: current"):INSTALLER.index('\nif [ "$INTERACTIVE" -eq 1 ]; then\n    cat <<')]
clean_env = {key: value for key, value in GIT_ENV.items()
             if not key.startswith(("OPENROUTER_", "ANTHROPIC_", "DEEPSEEK_", "CLOUDFLARE_", "GROQ_", "ZAI_", "OPENAI_",
                                    "NESTI_"))}


def api_step(name, **variables):
    """Run the API questions on a .env without the newer APIs' lines; → (CompletedProcess, changed .env lines)."""
    folder = BASE / name
    folder.mkdir()
    example = (REPO / ".env.example").read_text()
    before = "".join(line for line in example.splitlines(True)
                     if not line.startswith(("CLOUDFLARE_", "GROQ_", "ZAI_", "OPENAI_")))
    (folder / ".env.example").write_text(example)
    (folder / ".env").write_text(before)
    script = ('set -Eeuo pipefail\nENV_FILE=.env INTERACTIVE=0 WINDOWS=0 PRIORITY_NOW="" SELECTED=""\nPYTHON=(%s)\n'
              'die() { echo "$*" >&2; exit 1; }\n%s\n%s' % (shlex_quote(sys.executable), helpers, api_loop))
    result = subprocess.run(["bash", "-c", script], cwd=folder, capture_output=True, text=True,
                            env=dict(clean_env, **variables))
    return result, sorted(set((folder / ".env").read_text().splitlines()) - set(before.splitlines()))


result, changed = api_step("apis-none")
check(result.returncode == 0
      and changed == ["CLOUDFLARE_API_ENABLED=false", "GROQ_API_ENABLED=false", "OPENAI_API_ENABLED=false",
                      "ZAI_API_ENABLED=false"],
      "no Platform API configured: an existing .env only gains the four false enable flags")
cloudflare = {"CLOUDFLARE_API_ENABLED": "true", "CLOUDFLARE_API_KEY": "cf-token", "CLOUDFLARE_MODEL": "@cf/vendor/model-b"}
result, changed = api_step("apis-cloudflare", CLOUDFLARE_ACCOUNT_ID="acct-1", **cloudflare)
check(result.returncode == 0 and changed == [
    "CLOUDFLARE_ACCOUNT_ID=acct-1", "CLOUDFLARE_API_ENABLED=true", "CLOUDFLARE_API_KEY=cf-token",
    "CLOUDFLARE_MODEL=@cf/vendor/model-b", "GROQ_API_ENABLED=false", "NESTI_PROVIDER_PRIORITY=cloudflare",
    "OPENAI_API_ENABLED=false", "ZAI_API_ENABLED=false"],
    "cloudflare from the environment: key, account id, model, flag and priority are saved")
result, _ = api_step("apis-no-account", **cloudflare)
check(result.returncode == 1 and "invalid CLOUDFLARE_ACCOUNT_ID" in result.stderr,
      "cloudflare enabled without an account id stops the installer")
groq = {"GROQ_API_ENABLED": "true", "GROQ_API_KEY": "gq-key"}
result, changed = api_step("apis-groq", GROQ_MODEL="vendor/model-a", **groq)
check(result.returncode == 0 and changed == [
    "CLOUDFLARE_API_ENABLED=false", "GROQ_API_ENABLED=true", "GROQ_API_KEY=gq-key", "GROQ_MODEL=vendor/model-a",
    "NESTI_PROVIDER_PRIORITY=groq", "OPENAI_API_ENABLED=false", "ZAI_API_ENABLED=false"],
    "groq from the environment: key, model, flag and priority are saved")
result, _ = api_step("apis-no-groq-model", **groq)
check(result.returncode == 1 and "invalid GROQ_MODEL" in result.stderr, "groq enabled without a model stops the installer")
zai = {"ZAI_API_ENABLED": "true", "ZAI_API_KEY": "zai-key"}
result, changed = api_step("apis-zai", ZAI_MODEL="vendor/model-a", **zai)
check(result.returncode == 0 and changed == [
    "CLOUDFLARE_API_ENABLED=false", "GROQ_API_ENABLED=false", "NESTI_PROVIDER_PRIORITY=zai", "OPENAI_API_ENABLED=false",
    "ZAI_API_ENABLED=true", "ZAI_API_KEY=zai-key", "ZAI_MODEL=vendor/model-a"],
    "zai from the environment: key, model, flag and priority are saved")
result, _ = api_step("apis-no-zai-model", **zai)
check(result.returncode == 1 and "invalid ZAI_MODEL" in result.stderr, "zai enabled without a model stops the installer")
openai = {"OPENAI_API_ENABLED": "true", "OPENAI_API_KEY": "oa-key"}
result, changed = api_step("apis-openai", OPENAI_MODEL="vendor/model-a", **openai)
check(result.returncode == 0 and changed == [
    "CLOUDFLARE_API_ENABLED=false", "GROQ_API_ENABLED=false", "NESTI_PROVIDER_PRIORITY=openai",
    "OPENAI_API_ENABLED=true", "OPENAI_API_KEY=oa-key", "OPENAI_MODEL=vendor/model-a", "ZAI_API_ENABLED=false"],
    "openai from the environment: key, model, flag and priority are saved")
result, _ = api_step("apis-no-openai-model", **openai)
check(result.returncode == 1 and "invalid OPENAI_MODEL" in result.stderr,
      "openai enabled without a model stops the installer")

# ---------------------------------------------------------------------------
print("\n[2] Initial commit and push to an empty remote")
remote = bare_remote("empty")
checkout = scaffolded_clone(remote, "empty-checkout")
result = shell('scaffold_commit main nesti-bot github.com\nscaffold_push main',
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=remote, GIT_FORGE_URL="", GIT_CREDENTIAL="")
log = git(remote, "log", "main", "--format=%s|%an <%ae>") if result.returncode == 0 else ""
check(result.returncode == 0 and log == "%s|nesti-bot <nesti-bot@users.noreply.github.com>" % SUBJECT
      and "failed during" not in result.stderr,
      "the empty remote gains main with the one initial commit; no git identity → the token owner's noreply identity")
check(git(checkout, "symbolic-ref", "--short", "HEAD") == "main",
      "the unborn local branch (init.defaultBranch master) becomes the configured default branch")
tracked = git(checkout, "ls-files").splitlines()
check(tracked == ["webservice/.gitignore", "webservice/artisan"], "the scaffold's .gitignore keeps vendor/ out of the commit")
check("[user]" not in (checkout / ".git" / "config").read_text() and "[user]" not in _no_identity.read_text(),
      "the fallback identity is never saved to any git config")

remote = bare_remote("guessed")
checkout = scaffolded_clone(remote, "guessed-checkout")
result = shell('scaffold_commit main nesti-bot github.com',
               env=dict(GIT_ENV, GIT_AUTHOR_NAME="Dev", GIT_COMMITTER_NAME="Dev"),
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=remote, GIT_FORGE_URL="", GIT_CREDENTIAL="")
check(result.returncode == 0 and "failed during" not in result.stderr and git(checkout, "log", "--format=%an|%cn|%ae|%ce")
      == "Dev|Dev|nesti-bot@users.noreply.github.com|nesti-bot@users.noreply.github.com",
      "names from GIT_*_NAME, no configured e-mail: the names stay, the noreply e-mail replaces a guessed one")

checkout = scaffolded_clone(bare_remote("email-env"), "email-env-checkout")
result = shell('scaffold_commit main nesti-bot github.com', env=dict(GIT_ENV, EMAIL="dev@example.invalid"),
               PROJECT_CHECKOUT=checkout)
check(result.returncode == 0 and "failed during" not in result.stderr and git(checkout, "log", "--format=%an|%cn|%ae|%ce")
      == "nesti-bot|nesti-bot|dev@example.invalid|dev@example.invalid",
      "an e-mail only in EMAIL counts as configured; only the missing name is filled")

named = BASE / "gitconfig-named"
named.write_text("[init]\n\tdefaultBranch = master\n[user]\n\tname = Configured Dev\n")
checkout = scaffolded_clone(bare_remote("named"), "named-checkout")
result = shell('scaffold_commit main nesti-bot gitlab.example.com', env=dict(GIT_ENV, GIT_CONFIG_GLOBAL=str(named)),
               PROJECT_CHECKOUT=checkout)
check(result.returncode == 0 and "failed during" not in result.stderr and git(checkout, "log", "--format=%an|%cn|%ae|%ce")
      == "Configured Dev|Configured Dev|nesti-bot@users.noreply.gitlab.example.com|nesti-bot@users.noreply.gitlab.example.com",
      "user.name configured, no e-mail: the configured name stays, only the noreply e-mail is added")

checkout = scaffolded_clone(bare_remote("hooked"), "hooked-checkout")
hook = checkout / ".git" / "hooks" / "pre-commit"
hook.write_text("#!/bin/sh\nexit 1\n")
hook.chmod(0o755)
result = shell('scaffold_commit main nesti-bot github.com || echo commit-failed',
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=remote, GIT_FORGE_URL="", GIT_CREDENTIAL="")
check("commit-failed" in result.stdout, "a refused commit (hook) is reported to the caller, which stops with the manual commands")

remote = bare_remote("readme", readme=True)
checkout = scaffolded_clone(remote, "readme-checkout")
own = dict(GIT_ENV, GIT_AUTHOR_NAME="Dev", GIT_AUTHOR_EMAIL="dev@example.invalid",
           GIT_COMMITTER_NAME="Dev", GIT_COMMITTER_EMAIL="dev@example.invalid")
result = shell('scaffold_commit main nesti-bot github.com\nscaffold_push main', env=own,
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=remote, GIT_FORGE_URL="", GIT_CREDENTIAL="")
log = git(remote, "log", "main", "--format=%s|%an").splitlines() if result.returncode == 0 else []
check(log == ["%s|Dev" % SUBJECT, "readme|Owner"],
      "a README-only remote: the commit lands on top of README.md, under the user's own git identity")

# ---------------------------------------------------------------------------
print("\n[3] HTTPS push: the token reaches git through its environment only")
wrapbin = BASE / "wrapbin"
wrapbin.mkdir()
argv_log, env_log = BASE / "git-argv.txt", BASE / "git-env.txt"
real_git = shutil.which("git")
(wrapbin / "git").write_text('#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\nprintf "%%s\\n" "${GIT_CONFIG_VALUE_0-}" >> "%s"\n'
                             'exec "%s" "$@"\n' % (argv_log, env_log, real_git))
(wrapbin / "git").chmod(0o755)
remote = bare_remote("https")
checkout = scaffolded_clone(remote, "https-checkout")
token = "ghp_" + "s" * 36
wrapped = dict(GIT_ENV, PATH="%s:%s" % (wrapbin, GIT_ENV["PATH"]))
result = shell('scaffold_commit main nesti-bot github.com\nscaffold_push main', env=wrapped,
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=remote, GIT_FORGE_URL="file://%s" % BASE,
               GIT_CREDENTIAL="x-access-token:%s" % token)
header = "Authorization: Basic " + base64.b64encode(("x-access-token:%s" % token).encode()).decode()
check(result.returncode == 0 and git(remote, "log", "main", "--format=%s") == SUBJECT,
      "the push goes through git_https and creates main")
check(token not in argv_log.read_text() and header in env_log.read_text().splitlines()
      and token not in (checkout / ".git" / "config").read_text() and token not in result.stdout + result.stderr,
      "the token is only in GIT_CONFIG_VALUE_0: never in argv, .git/config or the output")

# ---------------------------------------------------------------------------
print("\n[4] A failed push warns with the manual command and keeps the commit")
checkout = scaffolded_clone(bare_remote("unreachable"), "unreachable-checkout")
missing = BASE / "no-such-remote.git"
result = shell('scaffold_commit main nesti-bot gitlab.example.com\nscaffold_push main\necho after-push',
               PROJECT_CHECKOUT=checkout, GIT_REMOTE=missing, GIT_FORGE_URL="", GIT_CREDENTIAL="")
check(result.returncode == 0 and "after-push" in result.stdout
      and "Warning: pushing the initial commit failed" in result.stderr
      and "push %s HEAD:refs/heads/main" % missing in result.stderr,
      "exit status 0, the warning names the manual push command")
check(git(checkout, "log", "--format=%s|%ae") == "%s|nesti-bot@users.noreply.gitlab.example.com" % SUBJECT,
      "the local commit stays")

# ---------------------------------------------------------------------------
print("\n[5] scripts/scaffold_project.py: the pipeline's scaffold tools, cleanup on failure")
from scripts import scaffold_project as sp  # noqa: E402


def fake_bootstrap(repo_path, domain_focused=False):
    Path(repo_path).mkdir(parents=True)
    (Path(repo_path) / "artisan").write_text("")
    return {"success": True, "result": {"reason": "skeleton"}}


def fake_starter(repo_path, backend_dir, spa_dir, auth_profile=None):
    (Path(repo_path) / spa_dir).mkdir()
    return {"success": True, "result": {"reason": "starter"}}


def run_scaffold(root, mode, argv=(), starter=fake_starter, backend="php"):
    root.mkdir(parents=True, exist_ok=True)
    profile = {"standard": True}
    with mock.patch.dict(os.environ, {"NESTI_PROJECT_PATH": str(root), "NESTI_APP_MODE": mode, "NESTI_BACKEND": backend}), \
            mock.patch.object(sp, "tool_laravel_bootstrap", side_effect=fake_bootstrap) as bootstrap, \
            mock.patch.object(sp, "tool_starter_kit", side_effect=starter) as kit, \
            mock.patch.object(sp.auth_profile, "resolve", return_value=profile):
        code = sp.main(list(argv))
    return code, bootstrap, kit, profile


root = BASE / "spa-project"
code, bootstrap, kit, profile = run_scaffold(root, "spa", ["--domain-focused"])
check(code == 0 and bootstrap.call_args == mock.call(str(root / "webservice"), domain_focused=True)
      and kit.call_args == mock.call(str(root), "webservice", "frontend", profile),
      "spa mode: webservice/ with the chosen variant, then the starter kit in frontend/ with its auth profile")
root = BASE / "api-project"
code, bootstrap, kit, _ = run_scaffold(root, "api")
check(code == 0 and bootstrap.call_args.kwargs == {"domain_focused": False} and not kit.called
      and sorted(p.name for p in root.iterdir()) == ["webservice"], "api mode: the default blank project, no SPA")
root = BASE / "rust-project"
for backend, argv in (("rust", ["--domain-focused"]), ("go", [])):
    code, bootstrap, _, _ = run_scaffold(root, "api", argv, backend=backend)
    check(code == 1 and not bootstrap.called and list(root.iterdir()) == [],
          "NESTI_BACKEND=%s %s is refused before anything is created" % (backend, " ".join(argv)))
code, bootstrap, _, _ = run_scaffold(root, "api", backend="rust")
check(code == 0 and bootstrap.call_args == mock.call(str(root / "webservice"), domain_focused=False),
      "a Rust backend goes through the same bootstrap tool")
root = BASE / "failed-project"
code, _, _, _ = run_scaffold(root, "spa", starter=lambda *a, **k: (fake_starter(*a, **k), {"success": False, "error": "x"})[1])
check(code == 1 and list(root.iterdir()) == [], "a failed starter kit removes webservice/ and frontend/, so a re-run retries")
root = BASE / "existing-project"
(root / "webservice").mkdir(parents=True)
(root / "webservice" / "keep.txt").write_text("mine")
code, bootstrap, _, _ = run_scaffold(root, "spa")
check(code == 1 and not bootstrap.called and (root / "webservice" / "keep.txt").read_text() == "mine",
      "an existing webservice/ is refused and left untouched")

# ---------------------------------------------------------------------------
print("\n[6] compose run --no-deps: no Redis or Qdrant needed")
root = BASE / "no-services"
(root / "webservice").mkdir(parents=True)
child_env = {key: value for key, value in os.environ.items() if key not in ("REDIS_URL", "QDRANT_URL")}
child_env.update({"NESTI_PROJECT_PATH": str(root), "NESTI_APP_MODE": "spa", "PYTHONPATH": str(REPO)})
started = time.monotonic()
result = subprocess.run([sys.executable, "-m", "scripts.scaffold_project"], cwd=REPO, env=child_env,
                        capture_output=True, text=True, timeout=120)
elapsed = time.monotonic() - started
check(result.returncode == 1 and "webservice/ already exists" in result.stderr and elapsed < 30,
      "imports and main() finish with nesti-redis/nesti-qdrant unresolvable (%.1fs)" % elapsed)

print("\n%s" % ("All checks passed." if not _failures else "%d check(s) FAILED." % _failures))
_TMP.cleanup()
sys.exit(1 if _failures else 0)
