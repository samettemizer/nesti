"""
test_plugins.py – host-side `nesti /plugin` (scripts/nesti_plugins.py) against
temporary local Git repositories: a Ponytail-shaped plain skill repository
whose package.json/hooks must never run, and a small service manifest whose
Compose/prepare/probe calls go to a recording fake runner. Also the real
launcher routing (fake `docker` on PATH) and the container CLI's /plugin
notice. No network, SSH keys or tokens.

Run:  .venv/bin/python tests/test_plugins.py
"""

import ast
import asyncio
import contextlib
import io
import json
import os
import pty
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import nesti_plugins as np  # noqa: E402
import nesti_menu as nm  # noqa: E402
from textual.worker import WorkerFailed  # noqa: E402

_failures = 0
_TMP = tempfile.TemporaryDirectory(prefix="nesti-plugins-test-")
BASE = Path(_TMP.name)
_gitconfig = BASE / "gitconfig"
_gitconfig.write_text("")
os.environ.update({
    "GIT_CONFIG_GLOBAL": str(_gitconfig), "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid",
})
ROOT = BASE / "nesti"
ROOT.mkdir()
PATHS = np.Paths(str(ROOT))
SECRET = "s3cr3t-signing-key-value"


def check(condition, message):
    global _failures
    print(("  ✓ " if condition else "  ✗ ") + message)
    if not condition:
        _failures += 1


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, files, tag=None, symlinks=None):
    """Write files (and symlinks) into repo, commit, optionally tag; returns the commit SHA."""
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        git(repo, "init", "-q", "-b", "main")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    for rel, target in (symlinks or {}).items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, repo / rel)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    if tag:
        git(repo, "tag", tag)
    return git(repo, "rev-parse", "HEAD")


class FakeDocker:
    """Records every argv and answers like docker/compose would."""

    def __init__(self):
        self.calls = []
        self.containers = {}
        self.network = False
        self.image = True
        self.probe_ok = True
        self.fail = set()
        self.fail_up_dirs = set()
        self.interrupt = False
        self.contexts = []
        self.catalog = (0, json.dumps([{"id": "nvidia/free", "name": "Nemotron"}, {"id": "vendor/paid", "name": "Paid"}]))

    def __call__(self, argv, cwd=None, env=None, timeout=None, stream=False, merge_output=False):
        argv = list(argv)
        self.calls.append({"argv": argv, "cwd": cwd, "env": dict(env or {})})
        if argv[:2] == ["docker", "ps"] and "ps" in self.fail:
            return 1, "cannot connect to the Docker daemon"
        if argv[:2] == ["docker", "compose"]:
            if "config" in argv:
                compose_dir = os.path.dirname(argv[argv.index("-f") + 1])  # Compose's project dir, like the real one
                return 0, json.dumps({
                    "services": {"receiver": {"image": "hookbox:test", "networks": {"default": None, "nesti-plugins": None},
                                              "volumes": [{"type": "volume", "source": "data", "target": "/data"},
                                                          {"type": "bind", "source": os.path.join(compose_dir, "${STAGE:?unset}") + "/omp",
                                                           "target": "/stage", "read_only": True},
                                                          {"type": "bind", "source": os.path.join(compose_dir, "$LONG2") + "/y",
                                                           "target": "/y"}]}},
                    "volumes": {"data": {}}, "networks": {"nesti-plugins": {"external": True}}})
            if "up" in argv:
                if "up" in self.fail or cwd in self.fail_up_dirs:
                    return 1, "up failed"
                project = argv[argv.index("-p") + 1]
                self.containers[project] = [["%s-receiver-1" % project, "running", "receiver"]]
                return 0, ""
        if argv[:2] == ["docker", "ps"]:
            project = argv[argv.index("--filter") + 1].rsplit("=", 1)[1]
            return 0, "".join("\t".join(c) + "\n" for c in self.containers.get(project, []))
        if argv[:2] == ["docker", "stop"]:
            if "stop" in self.fail:
                return 1, "cannot stop"
            for rows in self.containers.values():
                for row in rows:
                    if row[0] in argv:
                        row[1] = "exited"
            return 0, ""
        if argv[:2] == ["docker", "rm"]:
            for project in list(self.containers):
                self.containers[project] = [r for r in self.containers[project] if r[0] not in argv]
            return 0, ""
        if argv[:3] == ["docker", "network", "inspect"]:
            return (0 if self.network else 1), ""
        if argv[:3] == ["docker", "network", "create"]:
            self.network = True
            return 0, ""
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image else 1), ""
        if argv[:4] == ["docker", "exec", "nesti-orchestrator", "nesti"]:
            assert argv[4:] == ["/provider", "models", "openrouter", "--json"], argv
            return self.catalog
        if argv[:2] == ["docker", "run"]:
            if self.interrupt:
                raise KeyboardInterrupt
            return (0 if self.probe_ok else 1), ""
        if argv[0] == "sh":  # prepare.sh / configure.sh: fails when its step name is in self.fail
            if "NESTI_PLUGIN_CONTEXT" in (env or {}):
                self.contexts.append(json.loads(Path(env["NESTI_PLUGIN_CONTEXT"]).read_text()))
            if argv[1] == "configure.sh" and "configure-oserror" in self.fail:
                raise OSError("disk full")
            return (1 if argv[1].split(".")[0] in self.fail else 0), ""
        raise AssertionError("unexpected argv %r" % argv)

    def argvs(self, word):
        return [c for c in self.calls if word in c["argv"]]


FAKE = FakeDocker()


def run(*argv, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", io.StringIO(stdin)):
        code = np.main(list(argv), root=str(ROOT), runner=FAKE, compose=["docker", "compose"])
    return code, out.getvalue(), err.getvalue()


def registry():
    return json.loads(Path(PATHS.registry).read_text())


def runtime():
    return json.loads(Path(PATHS.runtime).read_text())


def bindings_path(name):
    return Path(PATHS.config(name)) / "bindings.json"


# ---------------------------------------------------------------------------
print("\n[1] Module boundary: Python 3.6 syntax, standard library only")
source = (REPO / "scripts" / "nesti_plugins.py").read_text()
tree = ast.parse(source, feature_version=(3, 6))
imports = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
imports |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
check(imports <= set(sys.stdlib_module_names), "imports only the standard library: %s" % sorted(imports - set(sys.stdlib_module_names)))
check("__future__" not in imports and "dataclasses" not in imports, "no __future__/dataclasses")
meta = np.parse_frontmatter("---\nname: 'ponytail'\ndescription: >\n  Lazy senior\n  dev mode.\nlicense: MIT\n---\nbody\n")
check(meta == {"name": "ponytail", "description": "Lazy senior dev mode.", "license": "MIT"}, "frontmatter: limited key/value metadata")
if os.name != "nt":
    transports = ("git@host:o/r", "host:repo", "C:/x", "https://h/o/r", "ssh://git@host/o/r", "file:///tmp/o/r")
    check([np.absolute_local(u) for u in transports] == list(transports),
          "POSIX: scp-like, SSH alias, C:/x, HTTPS, SSH and file URLs stay as typed")
    check(np.absolute_local("dir/a:b") == os.path.join(os.getcwd(), "dir", "a:b"), "POSIX: a local path with a later colon becomes absolute")
envfile = BASE / "sample.env"
envfile.write_text('A=abc123 # rotated\nB="abc #123" # note\nC=\'x # y\'\nD=a#b\nexport E=plain\n# F=no\n')
check(np._read_env(str(envfile)) == {"A": "abc123", "B": "abc #123", "C": "x # y", "D": "a#b", "E": "plain"},
      ".env: unquoted ' #' comments stripped, quoted '#' kept (Compose rules)")

# ---------------------------------------------------------------------------
print("\n[2] Plain skill repository (Ponytail-shaped)")
PONY = BASE / "ponytail"
pony_files = {
    "plugin.json": '{"name": "ponytail"}',
    "package.json": json.dumps({"name": "ponytail-npm", "scripts": {"postinstall": "node hooks/pwn.js"}}),
    "hooks/pwn.js": "require('fs').writeFileSync('PWNED', 'x')\n",
    "skills/plugin.json": "{}",
    "skills/ponytail/SKILL.md": "---\nname: ponytail\ndescription: >\n  Lazy.\nlicense: MIT\n---\n\n# Ponytail\nBe lazy.\n",
    "skills/ponytail-review/SKILL.md": "---\nname: ponytail-review\n---\nReview.\n",
}
sha1 = commit(PONY, pony_files, tag="v1")
sha2 = commit(PONY, {"skills/ponytail/SKILL.md": "---\nname: ponytail\n---\nBe lazier.\n"}, tag="v2")
code, out, err = run("install", str(PONY), "--ref", "v1")
rec = registry()["packages"].get("ponytail", {})
src = Path(PATHS.package("ponytail", sha1))
check(code == 0, "install by tag succeeds: %s" % err.strip())
check(rec.get("ref") == "v1" and rec.get("sha") == sha1 and len(sha1) == 40, "requested ref and full SHA recorded")
check((src / "skills" / "ponytail" / "SKILL.md").is_file() and not (src / ".git").exists(), "sources at packages/<name>/<sha> without .git")
check(not any("PWNED" in files for _, _, files in os.walk(BASE)) and FAKE.calls == [], "package.json/hooks never ran; no docker/npm call")
check(json.loads(bindings_path("ponytail").read_text()) == {"skills": {
    "ponytail": {"phases": ["plan", "code"], "arguments": {}}, "ponytail-review": {"phases": [], "arguments": {}}}},
    "bindings.json template: main skill bound to plan+code, others listed only")
check(str(bindings_path("ponytail")) in out and "ponytail (main, plan, code)" in out, "install prints the configuration path and skills")
check(rec.get("enabled") is False and runtime() == {"version": 1, "skills": [], "subscriptions": []}, "installed, not enabled")

installed_at = rec["installed_at"]
code, out, _ = run("install", str(PONY) + "/", "--ref", "v1")
check(code == 0 and "already installed" in out and registry()["packages"]["ponytail"]["installed_at"] == installed_at,
      "same repository + SHA again is a no-op")
code, _, err = run("install", str(PONY), "--ref", "v2")
check(code == 1 and "update" in err, "same source at another SHA is refused (use update)")
IMPOSTOR = BASE / "impostor"
commit(IMPOSTOR, {"plugin.json": '{"name": "ponytail"}', "skills/ponytail/SKILL.md": "evil\n"}, tag="v1")
code, _, err = run("install", str(IMPOSTOR), "--ref", "v1")
check(code == 1 and "another source cannot reuse" in err, "another source cannot reuse the name")

for url in ("https://user:tok@github.com/a/b.git", "https://ghp_abc@github.com/a/b", "https://github.com/a/b?access_token=x",
            "ext::sh -c touch% /tmp/pwned", "-uhttps://github.com/a/b", "http://github.com/a/b", "user:pw@host:a/b",
            "sftp://host/a/b", "ssh://user:pw@host/a/b", "https://github.com/a/b#token", "owner/repo\n"):
    code, _, err = run("install", "--", url)
    check(code == 1, "URL refused: %s" % url)
check(not os.listdir(PATHS.tmp), "refused/failed installs leave no scratch directories")
for ref in ("", "--upload-pack=evil", "v1..v2", "HEAD~1"):
    code, _, err = run("install", str(PONY), "--ref=" + ref)
    check(code == 1 and "invalid --ref" in err, "invalid explicit ref %r is rejected" % ref)
    code, _, err = run("update", "ponytail", "--ref=" + ref)
    check(code == 1 and "invalid --ref" in err, "update rejects invalid explicit ref %r" % ref)
OTHER = BASE / "Misc Skills"
misc_sha = commit(OTHER, {"skills/alpha/SKILL.md": "Alpha.\n", "skills/beta/SKILL.md": "Beta.\n"})
code, _, err = run("install", str(OTHER), "--ref", "main")
check(code == 1 and "not a tag or commit" in err, "a branch name is not a tag or commit")
code, out, err = run("install", str(OTHER), "--ref", misc_sha[:10])
check(code == 0 and registry()["packages"]["misc-skills"]["sha"] == misc_sha, "abbreviated commit resolves to the full SHA; name normalized from the repo")
check("No skill is bound by default" in out, "no main skill: install asks for a bindings.json choice")
REL = BASE / "relpkg"
rel1 = commit(REL, {"skills/relpkg/SKILL.md": "Rel.\n"}, tag="v1")
rel2 = commit(REL, {"skills/relpkg/SKILL.md": "Rel 2.\n"}, tag="v2")
cwd = os.getcwd()
os.chdir(BASE)
code, _, err = run("install", "./relpkg", "--ref", "v1")
os.chdir(cwd)
check(code == 0 and registry()["packages"]["relpkg"]["source"] == str(REL), "relative local path recorded as absolute: %s" % err.strip())
code, out, _ = run("install", str(REL), "--ref", "v1")
check(code == 0 and "already installed" in out, "the same repository by absolute path is the same source")
code, _, err = run("update", "relpkg", "--ref", "v2")
check(code == 0 and registry()["packages"]["relpkg"]["sha"] == rel2, "update from another cwd succeeds: %s" % err.strip())
run("remove", "relpkg")

print("\n[2b] Default branch snapshots and GitHub shorthand through the CLI")
SNAP = BASE / "local-owner" / "local-repo"
old_snapshot = commit(SNAP, {"plugin.json": '{"name": "snapshot"}',
                             "skills/snapshot/SKILL.md": "---\nname: snapshot\n---\nOld.\n"}, tag="old")
git(SNAP, "checkout", "-q", "-b", "stable")
snapshot = commit(SNAP, {"skills/snapshot/SKILL.md": "---\nname: snapshot\n---\nLatest.\n"})
https_url = "https://github.com/DietrichGebert/ponytail.git"
git(BASE, "config", "--global", "url.%s.insteadOf" % SNAP.as_uri(), https_url)
cwd = os.getcwd()
try:
    os.chdir(BASE)
    for url in (https_url, "DietrichGebert/ponytail"):
        code, _, err = run("install", url)
        rec = registry()["packages"].get("snapshot", {})
        check(code == 0 and rec.get("ref") == rec.get("sha") == snapshot,
              "install %s without --ref pins the non-main default branch HEAD: %s" % (url, err.strip()))
        check(rec.get("url") == https_url and rec.get("source") == https_url[:-4],
              "HTTPS and shorthand record the same canonical URL and source")
        src = Path(PATHS.package("snapshot", snapshot))
        check((src / "skills/snapshot/SKILL.md").read_text().endswith("Latest.\n") and not (src / ".git").exists(),
              "snapshot contains the default branch revision, without live Git metadata")
        before = registry()
        code, out, err = run("install", "DietrichGebert/ponytail.git")
        check(code == 0 and "already installed" in out and registry() == before,
              "equivalent shorthand with .git is idempotent")
        code, _, err = run("enable", "snapshot")
        check(code == 0 and all(s["ref"] == s["revision"] == snapshot
                               for s in runtime()["skills"] if s["package"] == "snapshot"),
              "enabled default snapshot publishes a concrete ref and revision")
        run("remove", "snapshot")

    for url in ("local-owner/local-repo", "./local-owner/local-repo", str(SNAP), SNAP.as_uri()):
        code, _, err = run("install", url)
        rec = registry()["packages"].get("snapshot", {})
        check(code == 0 and rec.get("url") == (url if url.startswith("file:") else str(SNAP))
              and rec.get("sha") == snapshot, "existing bare and explicit local paths remain local: %s" % url)
        run("remove", "snapshot")
    os.chdir(SNAP.parent)
    code, _, err = run("install", "../local-owner/local-repo")
    check(code == 0 and registry()["packages"]["snapshot"]["source"] == str(SNAP),
          "../ paths remain local")
    check(np.absolute_local("./missing/repo") == str(SNAP.parent / "missing/repo")
          and np.absolute_local("missing/repo") == "https://github.com/missing/repo.git",
          "./ explicitly selects a local path even before it exists")
    before = registry()
    newer_snapshot = commit(SNAP, {"skills/snapshot/SKILL.md": "---\nname: snapshot\n---\nNewer.\n"})
    code, _, err = run("install", str(SNAP))
    check(code == 1 and "update snapshot --ref %s" % newer_snapshot in err and registry() == before,
          "later upstream HEAD does not auto-update; refusal gives a concrete update command")
    code, _, err = run("update", "snapshot", "--ref", "old")
    check(code == 0 and registry()["packages"]["snapshot"]["ref"] == "old"
          and registry()["packages"]["snapshot"]["sha"] == old_snapshot,
          "default snapshot can still switch to an explicit tag")
    code, _, err = run("update", "snapshot", "--ref", snapshot[:10])
    check(code == 0 and registry()["packages"]["snapshot"]["ref"] == snapshot[:10]
          and registry()["packages"]["snapshot"]["sha"] == snapshot,
          "update accepts an abbreviated explicit commit")
    run("enable", "snapshot")
    code, _, err = run("update", "snapshot")
    rec = registry()["packages"]["snapshot"]
    check(code == 0 and rec["sha"] == rec["ref"] == newer_snapshot and rec["enabled"]
          and [s["revision"] for s in runtime()["skills"] if s["package"] == "snapshot"] == [newer_snapshot],
          "reference-free update switches an enabled package to default HEAD and pins its full SHA")
    before, saved_runtime = registry(), runtime()
    code, out, err = run("update", "snapshot")
    check(code == 0 and "nothing to update" in out and registry() == before and runtime() == saved_runtime
          and not os.listdir(PATHS.tmp), "same-HEAD update is a no-op and removes its scratch checkout")
    run("remove", "snapshot")
finally:
    os.chdir(cwd)
    git(BASE, "config", "--global", "--unset", "url.%s.insteadOf" % SNAP.as_uri())
EMPTY = BASE / "empty-repo"
EMPTY.mkdir()
git(EMPTY, "init", "-q", "-b", "empty")
code, _, err = run("install", str(EMPTY))
check(code == 1 and not os.listdir(PATHS.tmp), "an unborn default HEAD fails cleanly and removes scratch checkout")
for command in ("install", "update"):
    code, out, err = run(command, "--help")
    check(code == 0 and "[--ref REF]" in out,
          "%s --help exposes the optional ref" % command)

# ---------------------------------------------------------------------------
print("\n[3] Path and identity safety")
for label, files, links in (
    ("escaping symlink", {"skills/evil/README": "x"}, {"skills/evil/SKILL.md": "../../../../../etc/passwd"}),
    ("absolute symlink", {"skills/evil/README": "x"}, {"skills/evil/SKILL.md": "/etc/passwd"}),
    ("duplicate skill names", {"skills/a/SKILL.md": "---\nname: same\n---\n", "skills/b/SKILL.md": "---\nname: same\n---\n"}, None),
    ("invalid skill name", {"skills/Bad Name/SKILL.md": "x\n"}, None),
    ("compose ../", {"nesti-plugin.json": json.dumps({"schema_version": 1, "name": "bad", "nesti_plugin_api": 1, "compose": "../x.yml"})}, None),
    ("compose absolute", {"nesti-plugin.json": json.dumps({"schema_version": 1, "name": "bad", "nesti_plugin_api": 1, "compose": "/etc/x.yml"})}, None),
    ("unknown manifest key", {"nesti-plugin.json": json.dumps({"schema_version": 1, "name": "bad", "nesti_plugin_api": 1, "hooks": "x", "skills": []})}, None),
):
    repo = BASE / ("bad-" + label.replace(" ", "-").replace("/", ""))
    commit(repo, files, tag="v1", symlinks=links)
    code, _, err = run("install", str(repo), "--ref", "v1")
    check(code == 1, "%s rejected: %s" % (label, err.strip()[-90:]))
check(not os.listdir(PATHS.tmp) and sorted(os.listdir(Path(PATHS.package("x")).parent)) == ["misc-skills", "ponytail"],
      "rejected packages leave nothing behind")

# ---------------------------------------------------------------------------
print("\n[4] Enable, bindings, size limit, disable")
code, _, err = run("enable", "misc-skills")
check(code == 1 and "bindings.json" in err, "ambiguous main: enable needs a bindings.json choice")
bindings_path("misc-skills").write_text(json.dumps({"skills": {"alpha": {"phases": ["code"], "arguments": {"level": "ultra"}}}}))
code, _, err = run("enable", "misc-skills")
check(code == 0, "enable after choosing a skill: %s" % err.strip())
check(runtime()["skills"] == [{"package": "misc-skills", "revision": misc_sha, "ref": misc_sha[:10], "skill": "alpha",
                               "path": "/orchestrator/plugins/packages/misc-skills/%s/skills/alpha/SKILL.md" % misc_sha,
                               "phases": ["code"], "arguments": {"level": "ultra"}}], "runtime binding contract")
code, _, err = run("enable", "ponytail")
pony_binding = [s for s in runtime()["skills"] if s["package"] == "ponytail"]
check(code == 0 and pony_binding == [{"package": "ponytail", "revision": sha1, "ref": "v1", "skill": "ponytail",
      "path": "/orchestrator/plugins/packages/ponytail/%s/skills/ponytail/SKILL.md" % sha1,
      "phases": ["plan", "code"], "arguments": {}}], "ponytail main skill published for plan+code only")
before = runtime()
bindings_path("ponytail").write_text(json.dumps({"skills": {"nope": {"phases": ["plan"]}}}))
code, _, err = run("enable", "ponytail")
check(code == 1 and "unknown skill" in err and runtime() == before, "unknown skill in bindings.json fails; runtime unchanged")
bindings_path("ponytail").write_text(json.dumps({"skills": {"ponytail": {"arguments": {"level": "x" * 65}}}}))
code, _, err = run("enable", "ponytail")
check(code == 1 and runtime() == before, "oversized argument fails; runtime unchanged")
bindings_path("ponytail").unlink()
BIG = BASE / "bigskill"
commit(BIG, {"skills/bigskill/SKILL.md": "x" * (np.PHASE_BINDING_CHAR_LIMIT - 10) + "\n"}, tag="v1")
run("install", str(BIG), "--ref", "v1")
code, _, err = run("enable", "bigskill")
check(code == 1 and "limit" in err and "truncated" in err and runtime() == before, "phase total above the limit fails; nothing truncated or published")
code, _, _ = run("disable", "ponytail")
check(code == 0 and not [s for s in runtime()["skills"] if s["package"] == "ponytail"]
      and registry()["packages"]["ponytail"]["enabled"] is False, "disable removes bindings")
code, out, _ = run("list")
check(code == 0 and "ponytail  skills  disabled" in out and sha1 in out and "(ref v1)" in out, "list shows source, ref, SHA, activation")

# ---------------------------------------------------------------------------
print("\n[5] Update and remove a skill package")
run("enable", "ponytail")
code, _, err = run("update", "ponytail", "--ref", "v2")
check(code == 0 and registry()["packages"]["ponytail"]["sha"] == sha2, "update switches to the new SHA: %s" % err.strip())
check([s["revision"] for s in runtime()["skills"] if s["package"] == "ponytail"] == [sha2]
      and not Path(PATHS.package("ponytail", sha1)).exists(), "runtime follows; the old checkout is gone")
commit(PONY, {}, tag="v3", symlinks={"skills/ponytail/escape.md": "/etc/hostname"})
before = runtime()
code, _, err = run("update", "ponytail", "--ref", "v3")
check(code == 1 and "escapes" in err and registry()["packages"]["ponytail"]["sha"] == sha2 and runtime() == before,
      "failed update preparation leaves the running revision")
check(sorted(os.listdir(PATHS.package("ponytail"))) == [sha2], "failed update leaves no new checkout")
code, out, _ = run("remove", "ponytail")
check(code == 0 and "ponytail" not in registry()["packages"] and not Path(PATHS.package("ponytail")).exists(),
      "remove deletes record and sources")
check(Path(PATHS.config("ponytail")).is_dir() and not [s for s in runtime()["skills"] if s["package"] == "ponytail"],
      "remove keeps the config dir; bindings gone")
check(FAKE.calls == [], "skill packages never touch docker")

# ---------------------------------------------------------------------------
print("\n[6] Service package: trust, prepare, enable")
np.READY_TIMEOUT = 0
HOOK = BASE / "hookbox"
manifest = {"schema_version": 1, "name": "hookbox", "nesti_plugin_api": 1, "compose": "compose.yml",
            "prepare": ["sh", "prepare.sh"], "config": {"env_example": ".env.example", "required": ["API_TOKEN"]},
            "events": [{"name": "github.pull_request.ready", "service": "receiver", "port": 8080, "path": "/hook",
                        "readiness_path": "/ready", "secret_key": "HOOK_SECRET"}]}
hook1 = commit(HOOK, {"nesti-plugin.json": json.dumps(manifest), "compose.yml": "services: {}\n",
                      "prepare.sh": "touch \"$NESTI_PLUGIN_WORK_DIR/built\"\n", ".env.example": "API_TOKEN=\nHOOK_SECRET=\n"}, tag="v1")
hook2 = commit(HOOK, {"prepare.sh": "echo v2\n"}, tag="v2")
code, out, err = run("install", str(HOOK), "--ref", "v1")
check(code == 1 and "--trust" in err and not FAKE.argvs("sh") and not Path(PATHS.package("hookbox")).exists(),
      "noninteractive install without --trust is refused before any prepare")
check("repository: %s" % HOOK in out and hook1 in out and "prepare:    sh prepare.sh" in out
      and "service receiver: hookbox:test" in out and "mount: volume data -> /data" in out and "network nesti-plugins (external)" in out
      and "mount: bind ${STAGE:?unset}/omp -> /stage (read-only)" in out and "mount: bind $LONG2/y -> /y" in out,
      "trust summary shows repository, SHA, prepare, services, volumes/mounts (variable sources as written), networks")
code, out, err = run("install", str(HOOK))
check(code == 1 and "--trust" in err and hook2 in out and not FAKE.argvs("sh")
      and not Path(PATHS.package("hookbox")).exists() and "hookbox" not in registry()["packages"],
      "omitted ref still requires trust for the resolved service SHA before prepare")
sub = os.path.join(os.sep + "pkg", "deploy")
lines = np._describe_compose({"services": {"s": {"image": "i", "volumes": [
    {"type": "bind", "source": os.path.join(sub, "${X}") + "/a", "target": "/a"},
    {"type": "bind", "source": os.path.join(sub + "x", "${Z}"), "target": "/z"},
    {"type": "bind", "source": os.path.join(sub, "data"), "target": "/d"}]}}}, sub)
check("    mount: bind ${X}/a -> /a" in lines and "    mount: bind %s -> /z" % os.path.join(sub + "x", "${Z}") in lines
      and "    mount: bind %s -> /d" % os.path.join(sub, "data") in lines,
      "a compose file in a package subdir: only its own dir is stripped, at a separator boundary, only before $")
code, out, err = run("install", str(HOOK), "--ref", "v1", "--trust")
prep = FAKE.argvs("sh")
check(code == 0 and len(prep) == 1 and prep[0]["argv"] == ["sh", "prepare.sh"] and prep[0]["cwd"] == PATHS.package("hookbox", hook1),
      "prepare runs once with its fixed argv in the source dir: %s" % err.strip())
check(prep[0]["env"]["NESTI_PLUGIN_WORK_DIR"] == PATHS.work("hookbox", hook1) and Path(PATHS.work("hookbox", hook1)).is_dir(),
      "prepare gets its own work dir")
check(not FAKE.argvs("up") and registry()["packages"]["hookbox"]["trusted_sha"] == hook1, "install prepares only; trust recorded")
check(os.path.join(PATHS.config("hookbox"), ".env") in out and "  required: API_TOKEN\n" in out,
      "install prints settings path and required keys; the event secret is Nesti's to generate")
check("  setting:  API_TOKEN = not set (secret); change with: nesti /hookbox API_TOKEN -" in out
      and "  setting:  HOOK_SECRET = not set (secret); change with: nesti /hookbox HOOK_SECRET -" in out,
      "undeclared .env.example keys are settings; KEY/TOKEN/SECRET names and event keys are secret")

code, _, err = run("enable", "hookbox")
generated = np._read_env(os.path.join(PATHS.config("hookbox"), ".env")).get("HOOK_SECRET", "")
check(code == 1 and "missing settings" in err and "API_TOKEN" in err and "HOOK_SECRET" not in err
      and not FAKE.argvs("up"), "missing settings: no Compose start, the event secret is not reported")
check(len(generated) == 64 and int(generated, 16) >= 0 and generated not in out + err
      and stat.S_IMODE(Path(PATHS.config("hookbox"), ".env").stat().st_mode) == 0o600,
      "an empty event secret is generated into the package .env (mode 600), never printed")
env_file = Path(PATHS.config("hookbox"), ".env")
env_file.write_text("API_TOKEN=tok-123\nHOOK_SECRET=%s\n" % SECRET)
FAKE.image = False
code, _, err = run("enable", "hookbox")
check(code == 1 and "build Nesti first" in err and not FAKE.argvs("up"), "missing probe image: clear message, no start")
FAKE.image, FAKE.probe_ok = True, False
code, _, err = run("enable", "hookbox")
check(code == 1 and "not ready" in err and FAKE.argvs("stop") and registry()["packages"]["hookbox"]["enabled"] is False
      and runtime()["subscriptions"] == [], "readiness failure: stopped, not enabled, no subscriptions")
FAKE.probe_ok = True
code, out, err = run("enable", "hookbox")
up = FAKE.argvs("up")[-1]["argv"]
key = Path(PATHS.secrets("hookbox"), "github.pull_request.ready.key")
check(code == 0 and ["docker", "network", "create", "--internal", "nesti-plugins"] in [c["argv"] for c in FAKE.calls],
      "enable creates the internal event network: %s" % err.strip())
check("--no-build" in up and up[up.index("--env-file") + 1] == os.path.join(PATHS.config("hookbox"), ".env"),
      "compose up uses the package .env and never builds")
check(runtime()["subscriptions"] == [{"package": "hookbox", "revision": hook1, "event": "github.pull_request.ready",
                                      "url": "http://nesti-plugin-hookbox-receiver-1:8080/hook",
                                      "secret_file": "/orchestrator/plugins/secrets/hookbox/github.pull_request.ready.key"}],
      "subscription published after readiness")
check(key.read_text() == SECRET and stat.S_IMODE(key.stat().st_mode) == 0o600
      and np._read_env(str(env_file))["HOOK_SECRET"] == SECRET,
      "an existing event secret is kept; the signing key file holds only it, mode 600")
check(SECRET not in Path(PATHS.registry).read_text() + Path(PATHS.runtime).read_text() + out + err, "secret never in registry, runtime or output")
code, out, _ = run("list")
check("service:  running 1/1" in out, "list shows the running service")
FAKE.containers["nesti-plugin-hookbox"][0][1] = "exited"
code, out, _ = run("list")
check("service:  stopped" in out and "running" not in out.split("hookbox", 1)[1], "a stopped service is never labelled running")
FAKE.containers["nesti-plugin-hookbox"][0][1] = "running"

# ---------------------------------------------------------------------------
print("\n[7] Service update: trust, failed prepare, restore")
before = runtime()
code, _, err = run("update", "hookbox")
check(code == 1 and "--trust" in err and registry()["packages"]["hookbox"]["sha"] == hook1 and runtime() == before
      and not Path(PATHS.package("hookbox", hook2)).exists(), "reference-free service update still needs renewed trust")
FAKE.fail.add("prepare")
code, _, err = run("update", "hookbox", "--ref", "v2", "--trust")
FAKE.fail.discard("prepare")
check(code == 1 and "prepare step failed" in err and registry()["packages"]["hookbox"]["sha"] == hook1 and runtime() == before
      and not Path(PATHS.package("hookbox", hook2)).exists() and not Path(PATHS.work("hookbox", hook2)).exists(),
      "failed prepare: running revision and subscriptions intact, new checkout/work dir removed")
FAKE.fail_up_dirs = {PATHS.package("hookbox", hook2)}
code, _, err = run("update", "hookbox", "--ref", "v2", "--trust")
rec = registry()["packages"]["hookbox"]
check(code == 1 and "restored %s" % hook1 in err and rec["sha"] == hook1 and rec["enabled"] and runtime() == before,
      "activation failure restores the previous revision and its subscription")
check(FAKE.argvs("up")[-1]["cwd"] == PATHS.package("hookbox", hook1), "restore started the old revision")
FAKE.fail_up_dirs, FAKE.interrupt = set(), True
code, _, _ = run("update", "hookbox", "--ref", "v2", "--trust")
FAKE.interrupt = False
rec = registry()["packages"]["hookbox"]
check(code == 130 and not Path(PATHS.package("hookbox", hook2)).exists() and not Path(PATHS.work("hookbox", hook2)).exists(),
      "interrupted activation removes the new revision's dirs")
check(rec["sha"] == hook1 and rec["enabled"] is False and "interrupted" in rec["error"] and runtime()["subscriptions"] == [],
      "interrupted update: old revision recorded, subscriptions off")
code, _, err = run("enable", "hookbox")
check(code == 0 and runtime()["subscriptions"][0]["revision"] == hook1, "re-enable after the interruption: %s" % err.strip())
FAKE.fail.add("up")
code, _, err = run("update", "hookbox", "--ref", "v2", "--trust")
rec = registry()["packages"]["hookbox"]
check(code == 1 and "restoring %s failed" % hook1 in err and rec["enabled"] is False and rec["sha"] == hook1
      and runtime()["subscriptions"] == [] and not key.exists(), "restore failure: subscriptions stay off, real error recorded")
FAKE.fail.discard("up")
FAKE.fail_up_dirs = set()
code, out, _ = run("list")
check("error:    update to %s failed" % hook2 in out, "list reports the recorded failure")
code, _, err = run("update", "hookbox", "--ref", "v2", "--trust")
check(code == 0 and registry()["packages"]["hookbox"]["sha"] == hook2, "update of a disabled service switches the revision: %s" % err.strip())
code, _, err = run("enable", "hookbox")
check(code == 0 and runtime()["subscriptions"][0]["revision"] == hook2 and not Path(PATHS.package("hookbox", hook1)).exists()
      and not Path(PATHS.work("hookbox", hook1)).exists(), "re-enabled at the new revision; old checkout and work dir gone")

# ---------------------------------------------------------------------------
print("\n[8] Disable with a failed stop, remove")
FAKE.fail.add("stop")
code, _, err = run("disable", "hookbox")
rec = registry()["packages"]["hookbox"]
check(code == 1 and "disabled; service still running" in err and rec["enabled"] is False and runtime()["subscriptions"] == []
      and not key.exists(), "failed stop: disabled with a running-service error, subscriptions off")
FAKE.fail.discard("stop")
code, _, err = run("remove", "hookbox")
argvs = [c["argv"] for c in FAKE.calls]
check(code == 0 and "hookbox" not in registry()["packages"] and not Path(PATHS.package("hookbox")).exists()
      and not Path(PATHS.work("hookbox")).exists(), "remove deletes record, sources and work dir: %s" % err.strip())
check(any(a[:2] == ["docker", "rm"] for a in argvs) and FAKE.containers["nesti-plugin-hookbox"] == [], "remove deletes the service containers")
check(not any(w in a for a in argvs for w in ("down", "-v", "prune", "volume")), "no down/-v/prune/volume command ever ran")
check(Path(PATHS.config("hookbox"), ".env").read_text().startswith("API_TOKEN="), "settings survive remove")

# ---------------------------------------------------------------------------
print("\n[9] Registry lock and atomic files")
child = subprocess.Popen([sys.executable, "-c",
                          "import sys, time; sys.path.insert(0, %r); import nesti_plugins as n\n"
                          "with n._locked(n.Paths(%r)):\n    print('locked', flush=True); time.sleep(1.5)"
                          % (str(REPO / "scripts"), str(ROOT))], stdout=subprocess.PIPE, text=True)
child.stdout.readline()
started = time.time()
with contextlib.redirect_stderr(io.StringIO()) as waited, np._locked(PATHS):
    elapsed = time.time() - started
child.wait()
check(elapsed >= 1.0 and "Waiting for another" in waited.getvalue(), "a second writer waits for the lock (%.1f s)" % elapsed)
check(not [f for f in os.listdir(PATHS.state) + os.listdir(os.path.dirname(PATHS.runtime)) if ".tmp-" in f], "no partial temp files left")

# ---------------------------------------------------------------------------
print("\n[10] Launcher routing, container CLI, ignore rules")
fakebin = BASE / "bin"
fakebin.mkdir()
(fakebin / "docker").write_text('#!/bin/sh\necho "docker $*"\nexit ${FAKE_DOCKER_EXIT:-0}\n')
(fakebin / "docker").chmod(0o755)
env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
env["PATH"] = "%s:%s" % (fakebin, env["PATH"])


def launcher(*args, **extra):
    return subprocess.run(["sh", str(REPO / "scripts" / "nesti"), *args], env=dict(env, **extra),
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)


result = launcher()
check(result.returncode == 0 and result.stdout.strip() == "docker exec -i nesti-orchestrator nesti",
      "no arguments without a TTY keeps the container help path")


def terminal(argv, environment):
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave, env=environment) as proc:
            os.close(slave)
            slave = None
            chunks = []
            deadline = time.monotonic() + 10
            while True:
                if time.monotonic() >= deadline:
                    proc.kill()
                    raise AssertionError("PTY command timed out")
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                chunks.append(chunk)
            return proc.wait(timeout=10), b"".join(chunks).decode()
    finally:
        if slave is not None:
            os.close(slave)
        os.close(master)


menu_root = BASE / "menu-root"
(menu_root / "scripts").mkdir(parents=True)
(menu_root / ".venv" / "bin").mkdir(parents=True)
shutil.copyfile(REPO / "scripts" / "nesti", menu_root / "scripts" / "nesti")
stub = menu_root / ".venv" / "bin" / "python"
stub.write_text('#!/bin/sh\ncase "$*" in "-c import textual") exit ${FAKE_Q:-0};; esac\necho "menu $*"\n')
stub.chmod(0o755)
code, out = terminal(["sh", str(menu_root / "scripts" / "nesti")], dict(env, FAKE_Q="0"))
check(code == 0 and "menu %s/scripts/nesti_menu.py" % menu_root in out and "docker" not in out,
      "TTY without arguments opens the checkout-venv menu")
code, out = terminal(["sh", str(menu_root / "scripts" / "nesti")], dict(env, FAKE_Q="1"))
check(code == 0 and "docker exec -it nesti-orchestrator nesti" in out and "needs Textual" in out,
      "missing Textual falls back to the command list with guidance")
result = launcher("/plugin", "list")
check(result.returncode == 0 and "docker" not in result.stdout + result.stderr, "/plugin runs the host module, never docker exec")
result = launcher("/plugin")
check(result.returncode == 2 and "nesti /plugin" in result.stderr, "/plugin without a command: usage, exit 2")
result = launcher("/provider")
check(result.returncode == 0 and result.stdout.strip() == "docker exec -i nesti-orchestrator nesti /provider", "/provider still goes to the container")
result = launcher("/usage", FAKE_DOCKER_EXIT="3")
check(result.returncode == 3, "container exit codes pass through")
result = launcher("mcp")
check(result.stdout.strip() == "docker exec -i -e NESTI_CLIENT_REMOTE nesti-mcp python -m mcp_server.server", "mcp routing unchanged")
result = subprocess.run([sys.executable, "-m", "scripts.oauth", "/plugin", "list"], cwd=REPO, capture_output=True, text=True,
                        env=dict(os.environ, REDIS_URL="redis://127.0.0.1:1/0"))
check(result.returncode == 1 and "runs on the host" in result.stdout and "Redis —" not in result.stdout,
      "container CLI explains /plugin is host-only, without a Redis error")
ignore_paths = [".private/plugins/config/x/.env", "state/plugins/registry.json", "state/plugins/runtime/active.json"]
ignored = subprocess.run(["git", "check-ignore", "--", *ignore_paths], cwd=REPO, capture_output=True, text=True)
ignored = 0 if ignored.stdout.split() == ignore_paths else 1
dockerignore = (REPO / ".dockerignore").read_text().split()
check(ignored == 0 and ".private" in dockerignore and "state/" in dockerignore, ".private and state/plugins stay out of Git and images")
compose = (REPO / "docker-compose.yml").read_text()
check(compose.count("create_host_path: false") == 2 and ":/orchestrator/plugins/" not in compose,
      "the plugin mounts never let Docker create (root-owned) host dirs")

# ---------------------------------------------------------------------------
print("\n[11] Service configure step: settings, runtime context, controlled restart")
for label, extra in (("configure as a string", {"compose": "compose.yml", "configure": "sh configure.sh"}),
                     ("configure without compose", {"skills": [], "configure": ["sh", "configure.sh"]}),
                     ("configure entry point outside", {"compose": "compose.yml", "configure": ["../configure.sh"]})):
    repo = BASE / ("bad-" + label.replace(" ", "-"))
    commit(repo, {"nesti-plugin.json": json.dumps(dict({"schema_version": 1, "name": "bad", "nesti_plugin_api": 1}, **extra)),
                  "compose.yml": "services: {}\n"}, tag="v1")
    code, _, err = run("install", str(repo), "--ref", "v1", "--trust")
    check(code == 1 and not Path(PATHS.package("bad")).exists(), "%s rejected: %s" % (label, err.strip()[-90:]))
CONF = BASE / "confbox"
conf_manifest = dict(manifest, name="confbox", configure=["sh", "configure.sh"])
conf1 = commit(CONF, {"nesti-plugin.json": json.dumps(conf_manifest), "compose.yml": "services: {}\n",
                      "prepare.sh": "true\n", "configure.sh": "true\n", ".env.example": "API_TOKEN=\nHOOK_SECRET=\n"}, tag="v1")
code, out, err = run("install", str(CONF), "--ref", "v1", "--trust")
check(code == 0 and "configure:  sh configure.sh (runs at every enable" in out and not FAKE.argvs("configure.sh"),
      "trust summary shows the configure step; install never runs it: %s" % err.strip())
FAKE.fail.add("ps")
code, _, err = run("enable", "confbox")
FAKE.fail.discard("ps")
check(code == 1 and "missing settings" in err and "service state unknown: docker ps failed" in err
      and "still running" not in err, "docker ps failing on a first enable: state unknown, never 'still running'")
(ROOT / ".env").write_text("NESTI_PROJECT_PATH=/srv/managed\n")
Path(PATHS.config("confbox"), ".env").write_text("API_TOKEN=tok-456\nHOOK_SECRET=%s\n" % SECRET)
ups_before = len(FAKE.argvs("up"))
FAKE.fail.add("configure")
code, _, err = run("enable", "confbox")
FAKE.fail.discard("configure")
check(code == 1 and "configure step failed" in err and len(FAKE.argvs("up")) == ups_before
      and registry()["packages"]["confbox"]["enabled"] is False
      and not [s for s in runtime()["subscriptions"] if s["package"] == "confbox"], "failed configure: nothing started, inactive")
FAKE.contexts = []
code, out, err = run("enable", "confbox")
calls = [c["argv"] for c in FAKE.calls]
conf_call = FAKE.argvs("configure.sh")[-1]
up = FAKE.argvs("up")[-1]["argv"]
check(code == 0 and calls.index(conf_call["argv"]) < calls.index(up), "configure runs before compose up: %s" % err.strip())
check(conf_call["cwd"] == PATHS.package("confbox", conf1) and conf_call["env"]["API_TOKEN"] == "tok-456"
      and conf_call["env"]["NESTI_PROJECT_PATH"] == "/srv/managed"
      and conf_call["env"]["NESTI_PLUGIN_WORK_DIR"] == PATHS.work("confbox", conf1),
      "configure gets the package settings, Nesti's project path and its work dir")
check(FAKE.contexts == [{"version": 1, "project_path": "/srv/managed", "skills": [
    {"package": "misc-skills", "skill": "alpha", "revision": misc_sha, "ref": misc_sha[:10], "arguments": {"level": "ultra"},
     "phases": ["code"], "text": "Alpha.\n"}]}], "runtime context: project path and other packages' enabled skills with text")
check(not os.path.exists(conf_call["env"]["NESTI_PLUGIN_CONTEXT"]), "the context file is removed after configure")
check("--force-recreate" in up and FAKE.argvs("up")[-1]["env"]["NESTI_PROJECT_PATH"] == "/srv/managed",
      "compose up recreates services and interpolates the project path")
code, out, _ = run("list")
check(registry()["packages"]["confbox"]["context_digest"] and "stale" not in out, "fresh enable: context digest recorded, not stale")
stops_before = len(FAKE.argvs("stop"))
FAKE.fail.add("configure")
code, _, err = run("enable", "confbox")
FAKE.fail.discard("configure")
rec = registry()["packages"]["confbox"]
check(code == 1 and "configure step failed" in err and len(FAKE.argvs("stop")) == stops_before + 1
      and FAKE.containers["nesti-plugin-confbox"][0][1] == "exited" and rec["enabled"] is False
      and "enable failed: configure step failed" in rec["error"] and not Path(PATHS.secrets("confbox")).exists()
      and not [s for s in runtime()["subscriptions"] if s["package"] == "confbox"],
      "failed configure on re-enable: running service stopped, disabled with the error, subscriptions off")
code, _, err = run("enable", "confbox")
check(code == 0 and FAKE.containers["nesti-plugin-confbox"][0][1] == "running", "enable again after the failure: %s" % err.strip())
FAKE.interrupt = True
code, _, _ = run("enable", "confbox")
FAKE.interrupt = False
rec = registry()["packages"]["confbox"]
check(code == 130 and rec["enabled"] is False and rec["error"] == "enable interrupted; service state unknown"
      and FAKE.containers["nesti-plugin-confbox"][0][1] == "exited" and not Path(PATHS.secrets("confbox")).exists()
      and not [s for s in runtime()["subscriptions"] if s["package"] == "confbox"],
      "interrupt during readiness: best-effort stop, disabled with 'state unknown', subscriptions off")
run("enable", "confbox")
FAKE.fail.add("configure-oserror")
code, _, err = run("enable", "confbox")
FAKE.fail.discard("configure-oserror")
rec = registry()["packages"]["confbox"]
check(code == 1 and "disk full" in err and rec["enabled"] is False and rec["error"] == "enable failed: disk full"
      and FAKE.containers["nesti-plugin-confbox"][0][1] == "exited"
      and not [s for s in runtime()["subscriptions"] if s["package"] == "confbox"],
      "OSError during configure: stopped, disabled with the error recorded, subscriptions off")
code, _, err = run("enable", "confbox")
check(code == 0 and FAKE.containers["nesti-plugin-confbox"][0][1] == "running", "enable after the OSError: %s" % err.strip())
bindings_path("misc-skills").write_text(json.dumps({"skills": {"alpha": {"phases": ["code"], "arguments": {"level": "lite"}}}}))
code, out, _ = run("enable", "misc-skills")
check(code == 0 and "Stale: confbox:" in out and "nesti /plugin enable confbox" in out, "a skill argument change reports the service as stale")
code, out, _ = run("list")
check("stale:    author skills" in out.split("confbox", 1)[1], "list shows the stale service")
FAKE.probe_ok = False
code, _, err = run("enable", "confbox")
rec = registry()["packages"]["confbox"]
check(code == 1 and rec["enabled"] is False and "enable failed" in rec["error"]
      and not [s for s in runtime()["subscriptions"] if s["package"] == "confbox"],
      "re-enable unpublishes first; a failed restart leaves it inactive with the error")
FAKE.probe_ok = True
code, out, err = run("enable", "confbox")
code_list, list_out, _ = run("list")
check(code == 0 and [s["package"] for s in runtime()["subscriptions"]] == ["confbox"] and "stale" not in out + list_out
      and FAKE.contexts[-1]["skills"][0]["arguments"] == {"level": "lite"},
      "re-enable regenerates with the new context and republishes after readiness: %s" % err.strip())
run("disable", "misc-skills")
code, out, _ = run("remove", "confbox")
check(code == 0 and "Stale" not in out and Path(PATHS.config("confbox"), ".env").exists(), "remove keeps settings")

# ---------------------------------------------------------------------------
print("\n[12] Plugin settings: a plain skill's argument-hint, a manifest setting")
LEVELS = BASE / "levels"
level_skill = '---\nname: levels\ndescription: >\n  Levels: lite, full (default), ultra.\nargument-hint: "[lite|full|ultra|off]"\n---\nLevels.\n'
level1 = commit(LEVELS, {"skills/levels/SKILL.md": level_skill,
                         "skills/levels-extra/SKILL.md": "---\nname: levels-extra\n---\nExtra.\n"}, tag="v1")
code, out, err = run("install", str(LEVELS), "--ref", "v1")
check(code == 0 and "setting:  args = full (plugin default) (choices: lite, full, ultra, off); change with: nesti /levels <value>"
      in out, "install prints the declared default, not the first argument-hint choice: %s" % err.strip())
code, out, _ = run("settings", "levels")
check(code == 0 and out == "levels settings:\n  args = full (plugin default) (choices: lite, full, ultra, off)\n"
      "Change with: nesti /levels <value>\n", "settings shows the upstream default and choices")
saved = bindings_path("levels").read_text()
check(json.loads(saved)["skills"]["levels"]["arguments"] == {}, "inferred default is not frozen in the bindings template")
code, _, err = run("enable", "levels")
check(code == 0 and [(s["phases"], s["arguments"]) for s in runtime()["skills"] if s["package"] == "levels"]
      == [(["plan", "code"], {"args": "full"})], "default reaches both effective runtime phases")
level2 = commit(LEVELS, {"skills/levels/SKILL.md": level_skill.replace("full (default), ultra", "full, ultra (default)")})
code, out, err = run("update", "levels")
check(code == 0 and registry()["packages"]["levels"]["sha"] == registry()["packages"]["levels"]["ref"] == level2
      and [s["arguments"] for s in runtime()["skills"] if s["package"] == "levels"] == [{"args": "ultra"}]
      and "args = ultra (plugin default)" in out and bindings_path("levels").read_text() == saved,
      "update picks the revised upstream default without rewriting the empty operator configuration")
for description in ("Levels: lite, full, ultra.", "Levels: lite (default), full (default), ultra.",
                    "Levels: max (default).", "The default is full."):
    commit(LEVELS, {"skills/levels/SKILL.md": level_skill.replace("Levels: lite, full (default), ultra.", description)})
    code, _, err = run("update", "levels")
    check(code == 0 and [s["arguments"] for s in runtime()["skills"] if s["package"] == "levels"] == [{}],
          "unknown or ambiguous declaration supplies no inferred arguments: %s" % description)
    code, out, _ = run("settings", "levels")
    check(code == 0 and "not set (plugin default unknown)" in out, "settings honestly reports an unknown default")
run("disable", "levels")
bindings_path("levels").write_text(json.dumps({"skills": {"levels": {"phases": ["code"], "arguments": {"level": "lite"}}}}))
saved = bindings_path("levels").read_text()
code, out, err = run("update", "levels", "--ref", "v1")
check(code == 0 and not registry()["packages"]["levels"]["enabled"]
      and bindings_path("levels").read_text() == saved
      and 'arguments = {"level": "lite"} (plugin default: full)' in out,
      "disabled update preserves and truthfully displays the arbitrary explicit argument")
code, out, _ = run("settings", "levels")
check(code == 0 and 'arguments = {"level": "lite"} (plugin default: full)' in out
      and "not set" not in out, "settings does not hide an explicit non-args override")
run("enable", "levels")
code, _, err = run("update", "levels", "--ref", level2[:10])
check(code == 0 and registry()["packages"]["levels"]["enabled"] and bindings_path("levels").read_text() == saved
      and [s["arguments"] for s in runtime()["skills"] if s["package"] == "levels"] == [{"level": "lite"}],
      "enabled update preserves the exact explicit argument without contradictory inferred args")
run("disable", "levels")
before = runtime()
code, out, err = run("settings", "levels", "ultra")
check(code == 0 and json.loads(bindings_path("levels").read_text())
      == {"skills": {"levels": {"phases": ["code"], "arguments": {"args": "ultra"}}}}
      and "next 'nesti /plugin enable levels'" in out and runtime() == before,
      "disabled: arguments become exactly {args}, phases kept, applied at the next enable: %s" % err.strip())
saved = bindings_path("levels").read_text()
code, _, err = run("settings", "levels", "max")
check(code == 2 and "one of: lite, full, ultra, off" in err and bindings_path("levels").read_text() == saved,
      "a value outside the choices: usage error, nothing written")
run("enable", "levels")
code, out, err = run("settings", "levels", "lite")
check(code == 0 and "Enabled levels" in out
      and [s["arguments"] for s in runtime()["skills"] if s["package"] == "levels"] == [{"args": "lite"}],
      "enabled: re-enabled with the new argument: %s" % err.strip())
run("disable", "levels")
code, out, _ = run("settings", "misc-skills")
check(code == 0 and out == "misc-skills offers no settings.\n", "no argument-hint: no settings")
code, _, err = run("settings", "misc-skills", "x")
check(code == 1 and "offers no settings" in err, "setting a plugin without a setting fails")
code, _, err = run("settings", "nope")
check(code == 1 and "not installed" in err, "an unknown plugin fails")
for label, settings in (("a repeated key", [{"key": "A"}, {"key": "A"}]), ("empty choices", [{"key": "A", "choices": []}]),
                        ("a secret with choices", [{"key": "A", "secret": True, "choices": ["x"]}]),
                        ("a non-boolean secret", [{"key": "A", "secret": "yes"}]),
                        ("a choice with a space", [{"key": "A", "choices": ["a b"]}]),
                        ("a model with choices", [{"key": "A", "model": "openrouter", "choices": ["x"]}]),
                        ("a model with secret", [{"key": "A", "model": "openrouter", "secret": False}]),
                        ("an unknown model provider", [{"key": "A", "model": "claude"}]),
                        ("a non-string model provider", [{"key": "A", "model": ["openrouter"]}]),
                        ("settings without compose", [{"key": "A"}])):
    extra = {"skills": [{"name": "s", "path": "s.md"}]} if "without compose" in label else {"compose": "compose.yml"}
    repo = BASE / ("bad-setting-" + label.replace(" ", "-"))
    commit(repo, {"nesti-plugin.json": json.dumps(dict({"schema_version": 1, "name": "bad", "nesti_plugin_api": 1,
                                                        "settings": settings}, **extra)),
                  "compose.yml": "services: {}\n", "s.md": "S.\n"}, tag="v1")
    code, _, err = run("install", str(repo), "--ref", "v1", "--trust")
    check(code == 1 and "settings must list" in err and not Path(PATHS.package("bad")).exists(), "%s rejected" % label)
SETBOX = BASE / "setbox"
commit(SETBOX, {"nesti-plugin.json": json.dumps(dict(manifest, name="setbox", settings=[{"key": "MODEL"}])),
                "compose.yml": "services: {}\n", "prepare.sh": "true\n", ".env.example": "API_TOKEN=\nHOOK_SECRET=\nMODEL=\n"},
       tag="v1")
code, out, err = run("install", str(SETBOX), "--ref", "v1", "--trust")
check(code == 0 and "setting:  MODEL = not set (plugin default); change with: nesti /setbox MODEL <value>" in out,
      "install prints the manifest setting: %s" % err.strip())
env_file = Path(PATHS.config("setbox"), ".env")
original = ("# reviewer settings\r\nAPI_TOKEN=tok-789\nexport MODEL=old/model # pick one\nHOOK_SECRET=%s\n\n# trailing" % SECRET).encode()
env_file.write_bytes(original)
os.chmod(str(env_file), 0o600)
ups = len(FAKE.argvs("up"))
model = "nvidia/nemotron-3-ultra-550b-a55b:free"
code, out, err = run("settings", "setbox", "MODEL", model)
check(code == 0 and env_file.read_bytes() == original.replace(b"export MODEL=old/model # pick one", b"export MODEL=" + model.encode())
      and stat.S_IMODE(env_file.stat().st_mode) == 0o600, "only the MODEL line changes; other bytes and mode 600 kept: %s" % err.strip())
check(len(FAKE.argvs("up")) == ups and "next 'nesti /plugin enable setbox'" in out, "disabled: saved, nothing restarted")
code, out, _ = run("settings", "setbox")
check(code == 0 and out == "setbox settings:\n  MODEL = %s\n  API_TOKEN = set (secret)\n  HOOK_SECRET = set (secret)\n"
      "Change with: nesti /setbox <KEY> <value>; a secret takes '-' and is typed at the prompt\n" % model,
      "settings lists declared, then .env.example keys; secret values never shown")
saved = env_file.read_bytes()
for bad in ("a b", 'x"y', "a#b", "$HOME", "a\\b", "x" * 129, ""):
    code, _, err = run("settings", "setbox", "MODEL", bad)
    check(code == 2 and env_file.read_bytes() == saved, "invalid value %r rejected, nothing written" % bad[:12])
env_file.write_text("API_TOKEN=tok-789\nHOOK_SECRET=%s" % SECRET)
code, _, err = run("settings", "setbox", "MODEL", "deepseek/deepseek-v4-pro")
check(code == 0 and env_file.read_text() == "API_TOKEN=tok-789\nHOOK_SECRET=%s\nMODEL=deepseek/deepseek-v4-pro\n" % SECRET,
      "an absent key is appended on its own line: %s" % err.strip())
code, _, err = run("enable", "setbox")
ups = len(FAKE.argvs("up"))
code, out, err = run("settings", "setbox", "MODEL", model)
check(code == 0 and len(FAKE.argvs("up")) == ups + 1 and "Enabled setbox" in out
      and np._read_env(str(env_file))["MODEL"] == model and registry()["packages"]["setbox"]["enabled"],
      "enabled: the value is saved and the service re-enabled: %s" % err.strip())
run("remove", "setbox")

MODELBOX = BASE / "modelbox"
commit(MODELBOX, {"nesti-plugin.json": json.dumps(dict(manifest, name="modelbox", settings=[
                      {"key": "MODEL", "model": "openrouter"}, {"key": "API_KEY", "secret": True}])),
                  "compose.yml": "services: {}\n", "prepare.sh": "true\n", ".env.example": "API_TOKEN=\nHOOK_SECRET=\n"},
       tag="v1")
code, out, err = run("install", str(MODELBOX), "--ref", "v1", "--trust")
catalog_note = "(from Nesti's openrouter catalog: nesti /provider models openrouter)"
check(code == 0 and "setting:  MODEL = not set (plugin default) %s; change with: nesti /modelbox MODEL <model id>"
      % catalog_note in out, "a model setting installs and names Nesti's catalog: %s" % err.strip())
env_file = Path(PATHS.config("modelbox"), ".env")
original = "API_TOKEN=tok-789\nAPI_KEY=old-key\nHOOK_SECRET=%s\n" % SECRET
env_file.write_text(original)
code, out, err = run("settings", "modelbox", "MODEL", "nvidia/free")
check(code == 0 and env_file.read_text() == original + "MODEL=nvidia/free\n" and "next 'nesti /plugin enable" in out
      and FAKE.calls[-1]["argv"] == ["docker", "exec", "nesti-orchestrator", "nesti", "/provider", "models",
                                     "openrouter", "--json"],
      "a catalog ID is checked through the orchestrator CLI and saved: %s" % err.strip())
code, out, _ = run("settings", "modelbox")
check(code == 0 and "  MODEL = nvidia/free %s\n" % catalog_note in out and "old-key" not in out,
      "settings shows the model value and its catalog")
modelbox_entry = next(e for e in np.plugin_overview(PATHS) if e["name"] == "modelbox")
check([(s["model"], s["value"]) for s in modelbox_entry["settings"]]
      == [("openrouter", "nvidia/free"), (None, None), (None, None), (None, None)]
      and "old-key" not in json.dumps(modelbox_entry), "overview carries the model provider and current ID, no secret")
saved = env_file.read_bytes()
code, _, err = run("enable", "modelbox")
ups = len(FAKE.argvs("up"))
for catalog, expected, diagnostic in (((0, "[]"), 2, "nesti /provider models openrouter"),
                                      ((1, "container nesti-orchestrator is not running"), 1, "is nesti-orchestrator running"),
                                      ((0, "not json"), 1, "did not print JSON"),
                                      ((0, '[{"name": "no id"}]'), 1, "unexpected rows")):
    FAKE.catalog = catalog
    code, _, err = run("settings", "modelbox", "MODEL", "vendor/paid")
    check(code == expected and diagnostic in err and env_file.read_bytes() == saved and len(FAKE.argvs("up")) == ups,
          "rejected model ID / unreadable catalog: nothing written or re-enabled (%s)" % diagnostic)
FAKE.catalog = (0, json.dumps([{"id": "vendor/paid", "name": "Paid"}]))
code, out, err = run("settings", "modelbox", "MODEL", "vendor/paid")
check(code == 0 and np._read_env(str(env_file))["MODEL"] == "vendor/paid" and len(FAKE.argvs("up")) == ups + 1
      and "Enabled modelbox" in out, "enabled: a catalog ID is saved and the plugin re-enabled: %s" % err.strip())
FAKE.catalog = FakeDocker().catalog
run("remove", "modelbox")

MULTIBOX = BASE / "multibox"
commit(MULTIBOX, {"nesti-plugin.json": json.dumps(dict(manifest, name="multibox", configure=["sh", "configure.sh"],
                   settings=[{"key": "MODEL", "choices": ["a/b", "c/d"]}, {"key": "API_KEY", "secret": True}])),
                  "compose.yml": "services: {}\n", "prepare.sh": "true\n", "configure.sh": "true\n",
                  ".env.example": "API_TOKEN=\nHOOK_SECRET=\n"}, tag="v1")
code, _, err = run("install", str(MULTIBOX), "--ref", "v1", "--trust")
check(code == 0, "multiple distinct settings install: %s" % err.strip())
env_file = Path(PATHS.config("multibox"), ".env")
original = ("API_TOKEN=tok-789\r\nAPI_KEY=old-key\nHOOK_SECRET=%s\n" % SECRET).encode()
env_file.write_bytes(original)
env_file.chmod(0o640)
code, out, err = run("settings", "multibox")
check(code == 0 and "MODEL = not set (plugin default) (choices: a/b, c/d)" in out
      and "API_KEY = set (secret)" in out and not any(s in out + err for s in ("old-key", "tok-789", SECRET)),
      "multiple settings display only declared public values and secret presence")
for args, diagnostic in ((("a/b",), "4 settings"), (("UNKNOWN", "c/d"), "has no setting UNKNOWN"),
                         (("API_KEY", "new-key"), "'-'")):
    code, out, err = run("settings", "multibox", *args)
    check(code == 2 and diagnostic in err and "new-key" not in out + err and env_file.read_bytes() == original,
          "ambiguous key, unknown key and argv secrets fail without writes: %s" % diagnostic)
code, _, _ = run("settings", "multibox", "MODEL", "c/d")
check(code == 0 and env_file.read_bytes() == original + b"MODEL=c/d\n", "explicit key appends only its value")
code, out, err = run("settings", "multibox", "API_KEY", "-", stdin="new-key\n")
check(code == 0 and env_file.read_bytes() == original.replace(b"old-key", b"new-key") + b"MODEL=c/d\n"
      and stat.S_IMODE(env_file.stat().st_mode) == 0o640 and "new-key" not in out + err,
      "stdin secret changes only its key, preserves mode and never echoes")
saved = env_file.read_bytes()
for bad in ("", "invalid secret\n", "$bad\n", "x" * 129 + "\n"):
    code, out, err = run("settings", "multibox", "API_KEY", "-", stdin=bad)
    check(code == 2 and env_file.read_bytes() == saved and (not bad.strip() or bad.strip() not in out + err),
          "invalid/EOF secret input is rejected without disclosure or writes")
with mock.patch.object(sys, "stdin") as stream, mock.patch.object(np.getpass, "getpass", return_value="hidden") as prompt:
    stream.isatty.return_value = True
    check(np._read_value("Value: ") == "hidden" and prompt.call_args == mock.call("Value: "),
          "TTY values use getpass")
    prompt.side_effect = EOFError
    check(np._read_value("Value: ") == "", "TTY EOF becomes empty input")
overview = np.plugin_overview(PATHS)
entry = next(e for e in overview if e["name"] == "multibox")
check([s["name"] for s in entry["settings"]] == ["MODEL", "API_KEY", "API_TOKEN", "HOOK_SECRET"]
      and entry["settings"][1]["text"] == "API_KEY = set (secret)"
      and [e["name"] for e in overview] == sorted(e["name"] for e in overview)
      and not any(s in json.dumps(overview) for s in ("new-key", "tok-789", SECRET)),
      "overview is sorted and secret-safe")
source_dir = Path(PATHS.package("multibox", registry()["packages"]["multibox"]["sha"]))
with mock.patch.object(np, "inspect_package", wraps=np.inspect_package) as inspect:
    original_inspect = inspect._mock_wraps
    inspect.side_effect = lambda path, source: (_ for _ in ()).throw(np.PluginError("broken package")) \
        if path == str(source_dir) else original_inspect(path, source)
    broken = np.plugin_overview(PATHS)
check(next(e for e in broken if e["name"] == "multibox")["error"] == "broken package"
      and any(e["settings"] for e in broken if e["name"] != "multibox"), "broken package does not hide other packages")
with mock.patch.object(np, "load_registry", return_value={"packages": {}}):
    check(np.plugin_overview(PATHS) == [], "empty overview")
with mock.patch.object(np, "load_registry", side_effect=np.PluginError("broken registry")):
    try:
        np.plugin_overview(PATHS)
        check(False, "registry errors propagate")
    except np.PluginError as exc:
        check(str(exc) == "broken registry", "registry errors propagate")


def noisy_runner(argv, **kwargs):
    result = FAKE(argv, **kwargs)
    if argv[:2] == ["sh", "configure.sh"]:
        assert not kwargs.get("stream"), "env-bearing output must be captured"
        assert kwargs.get("merge_output"), "both diagnostic streams must be captured"
        return result[0], "configured new-key tok-789 %s\n" % SECRET
    if "up" in argv and result[0]:
        return result[0], "compose failed new-key tok-789 %s" % SECRET
    return result


code, diagnostics = np.run_command([sys.executable, "-c", "import sys; print('ready'); print('notice', file=sys.stderr)"],
                                   merge_output=True)
check(code == 0 and "ready" in diagnostics and "notice" in diagnostics,
      "successful configure capture retains stdout and stderr diagnostics")
with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
    code = np.main(["enable", "multibox"], root=str(ROOT), runner=noisy_runner, compose=["docker", "compose"])
check(code == 0 and "configured [redacted]" in out.getvalue()
      and not any(s in out.getvalue() + err.getvalue() for s in ("new-key", "tok-789", SECRET)),
      "configure diagnostics remain useful but redact env values")
FAKE.fail.add("up")
with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
    code = np.main(["enable", "multibox"], root=str(ROOT), runner=noisy_runner, compose=["docker", "compose"])
FAKE.fail.discard("up")
error = registry()["packages"]["multibox"]["error"]
check(code == 1 and "compose failed [redacted]" in error and not registry()["packages"]["multibox"]["enabled"]
      and not any(s in out.getvalue() + err.getvalue() + error + json.dumps(np.plugin_overview(PATHS))
                  for s in ("new-key", "tok-789", SECRET)), "activation failures are redacted before persistence and overview")


boundary_secret = "sk-sensitive-credential-0123456789"
np._set_env(str(env_file), {"API_KEY": boundary_secret})
for failing_command in ("up", "ps", "stop", "network"):
    run("enable", "multibox")
    failed_output = boundary_secret + "X" * 790

    def boundary_runner(argv, **kwargs):
        if failing_command == "network" and argv[:3] == ["docker", "network", "inspect"]:
            return 1, ""
        if ((failing_command == "up" and "up" in argv)
                or (failing_command in ("ps", "stop") and argv[:2] == ["docker", failing_command])
                or (failing_command == "network" and argv[:3] == ["docker", "network", "create"])):
            return 1, failed_output
        if "up" in argv:
            return 1, "activation refused"
        return FAKE(argv, **kwargs)

    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
        code = np.main(["enable", "multibox"], root=str(ROOT), runner=boundary_runner, compose=["docker", "compose"])
    record = registry()["packages"]["multibox"]
    displayed = out.getvalue() + err.getvalue() + record["error"] + json.dumps(np.plugin_overview(PATHS))
    check(code == 1 and "failed (exit 1)" in err.getvalue() and "X" * 790 in displayed
          and boundary_secret not in displayed and "0123456789" not in displayed
          and not record["enabled"] and not Path(PATHS.secrets("multibox")).exists()
          and not [s for s in runtime()["subscriptions"] if s["package"] == "multibox"],
          "redaction precedes diagnostic truncation for activation/cleanup %s, including persisted errors" % failing_command)
    check(FAKE.containers["nesti-plugin-multibox"][0][1] == ("running" if failing_command in ("ps", "stop") else "exited")
          and (failing_command != "ps" or "service state unknown" in err.getvalue())
          and (failing_command != "stop" or "service still running" in err.getvalue()),
          "activation failure cleanup and state diagnostics remain intact for %s" % failing_command)

# ---------------------------------------------------------------------------
print("\n[12a] Nesti-supplied values, every .env setting, install opens the menu")
from http.server import BaseHTTPRequestHandler, HTTPServer  # noqa: E402

NESTI_TOKEN = "nesti-forge-token-0123456789"


class FakeForge(BaseHTTPRequestHandler):
    """GitHub /user and GitLab /api/v4/user for NESTI_TOKEN only; /redirect/* answers 302."""

    seen = []

    def do_GET(self):
        FakeForge.seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        if self.path.startswith("/redirect/"):
            self.send_response(302)
            self.send_header("Location", "/user")
            self.end_headers()
            return
        github = self.path == "/user" and self.headers.get("Authorization") == "Bearer " + NESTI_TOKEN
        gitlab = self.path == "/api/v4/user" and self.headers.get("PRIVATE-TOKEN") == NESTI_TOKEN
        body = json.dumps({"login": "nesti-bot"} if github else {"username": "nesti-lab-bot"}).encode()
        self.send_response(200 if github or gitlab else 401)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body if github or gitlab else b'{"message": "Bad credentials"}')

    def log_message(self, *args):
        pass


forge_server = HTTPServer(("127.0.0.1", 0), FakeForge)
threading.Thread(target=forge_server.serve_forever, daemon=True).start()
forge_url = "http://127.0.0.1:%d" % forge_server.server_port
nesti_env_before = (ROOT / ".env").read_text()
FORGEBOX = BASE / "forgebox"
commit(FORGEBOX, {"nesti-plugin.json": json.dumps(dict(manifest, name="forgebox", configure=["sh", "configure.sh"],
                                                       config={"env_example": ".env.example",
                                                               "required": ["API_TOKEN", "REGION"]})),
                  "compose.yml": "services: {}\n", "prepare.sh": "true\n", "configure.sh": "true\n",
                  ".env.example": "API_TOKEN=\nDISPLAY_NAME=\nNESTI_EXTRA=x\n"}, tag="v1")
code, _, err = run("install", str(FORGEBOX), "--ref", "v1", "--trust")
check(code == 0, "forgebox installs: %s" % err.strip())
forge_env = Path(PATHS.config("forgebox"), ".env")
forge_env.write_text("API_TOKEN=tok-321\nREGION=eu\nDISPLAY_NAME=Foo\nDB_PASSWORD=pw-secret-1\n")


def enable_with(nesti_env):
    (ROOT / ".env").write_text(nesti_env)
    FakeForge.seen = []
    code, out, err = run("enable", "forgebox")
    return code, out, err, FAKE.argvs("configure.sh")[-1]["env"], FAKE.argvs("up")[-1]["env"]


def leaked(*texts):
    return any(NESTI_TOKEN in text for text in texts)


code, out, err, conf_env, up_env = enable_with(
    "NESTI_FORGE=github\nNESTI_GITHUB_REPOSITORY=acme/widgets\nNESTI_GITHUB_TOKEN=%s\nNESTI_GITHUB_API_URL=%s\n"
    % (NESTI_TOKEN, forge_url))
check(code == 0 and all((e.get("NESTI_FORGE"), e.get("NESTI_REPOSITORY"), e.get("NESTI_FORGE_LOGIN"))
                        == ("github", "acme/widgets", "nesti-bot") for e in (conf_env, up_env)),
      "GitHub: configure and Compose get NESTI_FORGE, NESTI_REPOSITORY and the token's login: %s" % err.strip())
check([(p, h.get("authorization")) for p, h in FakeForge.seen] == [("/user", "Bearer " + NESTI_TOKEN)]
      and "warning" not in err and not leaked(out, err, json.dumps(conf_env), json.dumps(up_env),
                                              Path(PATHS.registry).read_text(), forge_env.read_text()),
      "the login is asked once with Nesti's token, which never reaches the plugin, its .env or the output")
code, out, err, conf_env, up_env = enable_with(
    "NESTI_GITLAB_URL=%s\nNESTI_GITLAB_REPOSITORY=group/widgets\nNESTI_GITLAB_TOKEN=%s\nNESTI_GITLAB_SSL_VERIFY=false\n"
    % (forge_url, NESTI_TOKEN))
check(code == 0 and all((e.get("NESTI_FORGE"), e.get("NESTI_REPOSITORY"), e.get("NESTI_FORGE_LOGIN"))
                        == ("gitlab", "group/widgets", "nesti-lab-bot") for e in (conf_env, up_env))
      and [(p, h.get("private-token")) for p, h in FakeForge.seen] == [("/api/v4/user", NESTI_TOKEN)]
      and not leaked(out, err, json.dumps(conf_env), json.dumps(up_env)),
      "GitLab (NESTI_FORGE unset = gitlab): the same values from /api/v4/user with PRIVATE-TOKEN: %s" % err.strip())
for label, nesti_env, reason in (
        ("a rejected token", "NESTI_FORGE=github\nNESTI_GITHUB_REPOSITORY=owner/your-repo\nNESTI_GITHUB_TOKEN=wrong-%s\n"
         "NESTI_GITHUB_API_URL=%s\n" % (NESTI_TOKEN, forge_url), "HTTP 401"),
        ("a redirect", "NESTI_FORGE=github\nNESTI_GITHUB_TOKEN=%s\nNESTI_GITHUB_API_URL=%s/redirect\n"
         % (NESTI_TOKEN, forge_url), "HTTP 302"),
        ("no token", "NESTI_FORGE=github\nNESTI_GITHUB_TOKEN=\n", "NESTI_GITHUB_TOKEN is not set")):
    code, out, err, conf_env, up_env = enable_with(nesti_env)
    check(code == 0 and "NESTI_FORGE_LOGIN" not in conf_env and "NESTI_FORGE_LOGIN" not in up_env
          and "NESTI_REPOSITORY" not in conf_env and err.count("warning: NESTI_FORGE_LOGIN is not set") == 1
          and reason in err and not leaked(out, err, json.dumps(conf_env), json.dumps(up_env))
          and (label != "a redirect" or [p for p, _ in FakeForge.seen] == ["/redirect/user"]),
          "%s: no login (one warning, enable continues), placeholder repository omitted, token never shown" % label)
code, out, _ = run("settings", "forgebox")
check(code == 0 and out == "forgebox settings:\n  API_TOKEN = set (secret)\n  REGION = eu\n  DISPLAY_NAME = Foo\n"
      "  DB_PASSWORD = set (secret)\n  HOOK_SECRET = set (secret)\n"
      "Change with: nesti /forgebox <KEY> <value>; a secret takes '-' and is typed at the prompt\n",
      "every setting: required, .env.example then .env keys; NESTI_* skipped, secret names hidden")
forge_entry = next(e for e in np.plugin_overview(PATHS) if e["name"] == "forgebox")
check([(s["name"], s["secret"]) for s in forge_entry["settings"]]
      == [("API_TOKEN", True), ("REGION", False), ("DISPLAY_NAME", False), ("DB_PASSWORD", True), ("HOOK_SECRET", True)]
      and not any(s in json.dumps(forge_entry) for s in ("tok-321", "pw-secret-1",
                                                         np._read_env(str(forge_env))["HOOK_SECRET"])),
      "the overview lists the same settings without secret values")
ups = len(FAKE.argvs("up"))
code, out, err = run("settings", "forgebox", "DISPLAY_NAME", "Bar")
check(code == 0 and np._read_env(str(forge_env))["DISPLAY_NAME"] == "Bar" and "Enabled forgebox" in out
      and len(FAKE.argvs("up")) == ups + 1, "an undeclared key is set and the plugin re-enabled: %s" % err.strip())
saved = forge_env.read_bytes()
for args, stdin, diagnostic in ((("DB_PASSWORD", "pw-new"), "", "'-'"), (("DISPLAY_NAME", "a b"), "", "1 to 128")):
    code, out, err = run("settings", "forgebox", *args, stdin=stdin)
    check(code == 2 and diagnostic in err and forge_env.read_bytes() == saved and "pw-new" not in out + err,
          "an undeclared secret on argv / an invalid value is refused without a write")
code, out, err = run("settings", "forgebox", "DB_PASSWORD", "-", stdin="pw-new\n")
check(code == 0 and np._read_env(str(forge_env))["DB_PASSWORD"] == "pw-new" and "pw-new" not in out + err,
      "an undeclared secret is set through stdin: %s" % err.strip())
run("remove", "forgebox")
(ROOT / ".env").write_text(nesti_env_before)
forge_server.shutdown()
forge_server.server_close()


class TerminalOut(io.StringIO):
    def isatty(self):
        return True


MENUBOX = BASE / "menubox"
commit(MENUBOX, {"skills/menubox/SKILL.md": "---\nname: menubox\n---\nMenu box.\n"}, tag="v1.0.0")
venv_python = ROOT / ".venv" / "bin" / "python"
venv_python.parent.mkdir(parents=True)
venv_python.write_text("")
menu_calls = []


def install_on_terminal(textual=0, tty=True):
    def runner(argv, **kwargs):
        menu_calls.append((argv, kwargs.get("stream", False)))
        return (textual if argv[1:] == ["-c", "import textual"] else 7), ""

    out, err = TerminalOut() if tty else io.StringIO(), io.StringIO()
    stdin = mock.MagicMock()
    stdin.isatty.return_value = tty
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", stdin):
        code = np.main(["install", str(MENUBOX), "--ref", "v1.0.0"], root=str(ROOT), runner=runner)
    run("remove", "menubox")
    return code, out.getvalue(), err.getvalue()


code, out, err = install_on_terminal()
check(code == 7 and out == "Installed menubox v1.0.0 from %s\n" % MENUBOX
      and menu_calls[-1] == ([str(venv_python), str(REPO / "scripts" / "nesti_menu.py"), "--plugin", "menubox"], True),
      "install on a terminal prints one line and opens the menu on the plugin (its status returned): %s" % err.strip())
menu_calls.clear()
code, out, _ = install_on_terminal(textual=1)
check(code == 0 and "Installed menubox v1.0.0 (" in out and "Enable with: nesti /plugin enable menubox" in out
      and [argv for argv, _ in menu_calls] == [[str(venv_python), "-c", "import textual"]],
      "without Textual in .venv the post-install text stays")
menu_calls.clear()
code, out, _ = install_on_terminal(tty=False)
check(code == 0 and "Enable with: nesti /plugin enable menubox" in out and menu_calls == [],
      "off a terminal the post-install text stays and no menu is probed")
shutil.rmtree(ROOT / ".venv")

# ---------------------------------------------------------------------------
print("\n[12b] Plugin versions and update checks (local repositories, fake ls-remote output)")
VROOT = BASE / "versions"
VPATHS = np.Paths(str(VROOT))


def vrun(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = np.main(list(argv), root=str(VROOT), runner=FAKE, compose=["docker", "compose"])
    return code, out.getvalue(), err.getvalue()


def vrecord(name):
    return json.loads(Path(VPATHS.registry).read_text())["packages"][name]


skill_manifest = {"schema_version": 1, "name": "native", "nesti_plugin_api": 1,
                  "skills": [{"name": "native", "path": "skills/native/SKILL.md", "phases": ["plan"]}]}
MDIR = BASE / "manifest-versions"
(MDIR / "skills" / "native").mkdir(parents=True)
(MDIR / "skills" / "native" / "SKILL.md").write_text("Native.\n")
for value, valid in (("1.0.0", True), ("0.10.2", True), ("v1.0.0", False), ("1.0", False), ("01.0.0", False),
                     ("1.0.0-rc1", False), (1, False), (None, False)):
    (MDIR / "nesti-plugin.json").write_text(json.dumps(dict(skill_manifest, version=value)))
    try:
        accepted = np._load_manifest(str(MDIR))["version"] == value
    except np.PluginError:
        accepted = False
    check(accepted == valid, "manifest version %r is %s" % (value, "accepted" if valid else "rejected"))

NATIVE = BASE / "native-versioned"
native_sha = commit(NATIVE, {"nesti-plugin.json": json.dumps(dict(skill_manifest, version="1.2.0")),
                             "skills/native/SKILL.md": "Native.\n"}, tag="v1.0.0")
TAGGED = BASE / "tagged"
tagged1 = commit(TAGGED, {"skills/tagged/SKILL.md": "One.\n"}, tag="v1.0.0")
tagged2 = commit(TAGGED, {"skills/tagged/SKILL.md": "Two.\n"})
git(TAGGED, "tag", "-a", "v1.1.0", "-m", "annotated")
commit(TAGGED, {"skills/tagged/SKILL.md": "Three.\n"}, tag="v2.0.0-rc1")
tagged_head = commit(TAGGED, {"skills/tagged/SKILL.md": "Four.\n"})
UNTAGGED = BASE / "untagged"
untagged1 = commit(UNTAGGED, {"skills/untagged/SKILL.md": "Plain.\n"})
code, _, err = vrun("install", str(NATIVE))
check(code == 0 and vrecord("native")["version"] == {"value": "1.2.0", "source": "manifest", "exact": True},
      "the native manifest version is recorded, ahead of an ancestor tag: %s" % err.strip())
vrun("install", str(TAGGED), "--ref", "v1.0.0")
check(vrecord("tagged")["version"] == {"value": "v1.0.0", "source": "tag", "exact": True},
      "install at a tag records that tag as exact")
vrun("update", "tagged", "--ref", "v1.1.0")
check(vrecord("tagged")["version"] == {"value": "v1.1.0", "source": "tag", "exact": True}
      and vrecord("tagged")["sha"] == tagged2, "update to an annotated tag records it as exact")
vrun("update", "tagged")
check(vrecord("tagged")["version"] == {"value": "v1.1.0", "source": "tag", "exact": False}
      and vrecord("tagged")["sha"] == tagged_head,
      "a commit after the tag records the nearest stable ancestor tag, not exact; a release candidate never counts")
vrun("install", str(UNTAGGED))
check(vrecord("untagged")["version"] is None, "a repository without stable tags records no version")
code, out, _ = vrun("list")
check(code == 0 and "version:  1.2.0" in out and "version:  %s (after v1.1.0)" % tagged_head[:7] in out
      and "version:  %s (version unknown)" % untagged1[:7] in out, "list shows each installed version offline")
old = json.loads(Path(VPATHS.registry).read_text())
del old["packages"]["tagged"]["version"]
np._write_json(VPATHS.registry, old)
check(np.version_text(vrecord("tagged")) == "%s (version unknown)" % tagged_head[:7],
      "a record from before versions is unknown")
code, out, _ = vrun("update", "tagged", "--ref", tagged_head)
check(code == 0 and "nothing to update" in out and vrecord("tagged")["version"]["value"] == "v1.1.0",
      "updating to the installed commit fills in the version of an old record")

H, T1, T9, T10, TAG10, PEEL10 = "1" * 40, "2" * 40, "3" * 40, "4" * 40, "5" * 40, "6" * 40
listing = ("%s\tHEAD\n%s\trefs/tags/v1.0.0\n%s\trefs/tags/v1.9.0\n%s\trefs/tags/v1.10.0\n%s\trefs/tags/v1.10.0^{}\n"
           "%s\trefs/tags/v2.0.0-rc1\n%s\trefs/tags/latest\n%s\trefs/remotes/origin/HEAD\n"
           % (H, T1, T9, TAG10, PEEL10, T10, T10, T10))
head, tags = np.parse_ls_remote(listing)
check(head == H and tags == {"v1.0.0": T1, "v1.9.0": T9, "v1.10.0": PEEL10},
      "ls-remote parsing: exact HEAD, stable tags only, an annotated tag's commit from its peeled line")


def status_of(version, sha=T1, remote_tags=None, remote_head=H):
    record = {"sha": sha, "version": version}
    return np.update_status("pkg", record, remote_head, tags if remote_tags is None else remote_tags)


def tag_version(value, exact=True):
    return {"value": value, "source": "tag", "exact": exact}


manifest_version = {"value": "1.0.0", "source": "manifest", "exact": True}
newer = status_of(tag_version("v1.9.0"))
check(newer["status"] == "outdated" and newer["available"] == newer["ref"] == "v1.10.0"
      and newer["command"] == "nesti /plugin update pkg --ref v1.10.0",
      "a newer tag is an update, compared numerically (v1.10.0 > v1.9.0)")
check(status_of(tag_version("v1.10.0"))["status"] == "current", "the latest tag installed is current")
check(status_of(tag_version("v1.10.0", exact=False), sha=T10)["status"] == "current"
      and status_of(dict(manifest_version, value="2.0.0"))["status"] == "current",
      "an installation ahead of the latest tag is current")
check(status_of(manifest_version, remote_tags={"v1.0.0": T1})["status"] == "current"
      and status_of(manifest_version, remote_tags={"v1.0.0": T1, "v1.0.1": T9})["status"] == "outdated",
      "manifest 1.0.0 equals tag v1.0.0 and is below v1.0.1")
unknown = status_of(None, sha=T10)
check(unknown["status"] == "outdated" and unknown["installed"] == "%s (version unknown)" % T10[:7]
      and status_of(None, sha=PEEL10)["status"] == "current",
      "an unknown version is outdated unless it is the latest tag's commit")
moved = status_of(None, remote_tags={})
check(moved["status"] == "outdated" and moved["available"] == "new commits on the default branch (%s)" % H[:7]
      and moved["ref"] is None and moved["command"] == "nesti /plugin update pkg"
      and moved["target"] == "latest commit", "without tags a moved default branch is an update without --ref")
check(status_of(tag_version("v1.0.0"), sha=H, remote_tags={})["status"] == "current",
      "without tags the installed default branch HEAD is current")
try:
    status_of(None, remote_tags={}, remote_head=None)
    no_head = False
except np.PluginError:
    no_head = True
check(no_head, "a repository without HEAD or tags is a failed check, never current")

with mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": "ssh -i /keys/deploy"}):
    check(np._ssh_command() == "ssh -i /keys/deploy -o BatchMode=yes", "the operator's ssh command is kept, plus BatchMode")
with mock.patch.dict(os.environ, {"GIT_SSH": "/usr/bin/my-ssh-wrapper"}):
    os.environ.pop("GIT_SSH_COMMAND", None)
    check(np._ssh_command() is None, "a GIT_SSH wrapper program is left untouched")
with mock.patch.object(np, "_ls_remote", return_value="%s\tHEAD\n" % H) as lister:
    np.check_updates(VPATHS)
seen_env = lister.call_args[0][1]
check(seen_env["GIT_TERMINAL_PROMPT"] == "0" and seen_env["GIT_SSH_COMMAND"].endswith("-o BatchMode=yes"),
      "the update check never prompts: no terminal credential prompt, ssh in batch mode")

code, out, _ = vrun("outdated")
check(code == 0 and out.count("up to date") == 3, "nothing new upstream: outdated exits 0: %s" % out.strip())
git(TAGGED, "tag", "v1.2.0")
untagged2 = commit(UNTAGGED, {"skills/untagged/SKILL.md": "Plain 2.\n"})
code, out, _ = vrun("outdated")
check(code == np.EXIT_AVAILABLE == 3 and "native: up to date (1.2.0)" in out
      and "tagged: %s (after v1.1.0) -> v1.2.0\n  upgrade: nesti /plugin update tagged --ref v1.2.0" % tagged_head[:7] in out
      and "untagged: %s (version unknown) -> new commits on the default branch (%s)\n  upgrade: nesti /plugin update untagged"
      % (untagged1[:7], untagged2[:7]) in out,
      "outdated prints installed -> available and the exact upgrade command, exit 3")
check(vrecord("tagged")["sha"] == tagged_head and vrecord("untagged")["sha"] == untagged1, "outdated never upgrades")
MOVED = BASE / "untagged-moved"
UNTAGGED.rename(MOVED)
code, out, _ = vrun("outdated")
MOVED.rename(UNTAGGED)
check(code == 1 and "untagged: update check failed: " in out and "untagged: up to date" not in out
      and "\ntagged: " in out, "an unreachable repository is a failed check (exit 1), never up to date: %s" % out.strip())
if os.name != "nt":
    fake_bin = BASE / "slow-git-bin"
    fake_bin.mkdir()
    (fake_bin / "git").write_text('#!/bin/sh\n[ "$1" = ls-remote ] && sleep 30\nexit 1\n')
    (fake_bin / "git").chmod(0o755)
    started = time.monotonic()
    with mock.patch.dict(os.environ, {"PATH": "%s%s%s" % (fake_bin, os.pathsep, os.environ["PATH"])}), \
            mock.patch.object(np, "LS_REMOTE_TIMEOUT", 1):
        results = np.check_updates(VPATHS)
    check(all(r["status"] == "failed" and r["reason"] == "timed out after 1 s" for r in results)
          and time.monotonic() - started < 10, "a hanging remote times out per package, its whole process group killed")
code, _, _ = vrun("update", "tagged", "--ref", "v1.2.0")
code2, _, _ = vrun("update", "untagged")
code3, out, _ = vrun("outdated")
check(code == code2 == 0 and code3 == 0 and out.count("up to date") == 3, "after the upgrades nothing is outdated")

print("\n[13] Host menu actions and optional installer")
ast.parse((REPO / "scripts" / "nesti_menu.py").read_text(), feature_version=(3, 9))

with mock.patch.object(nm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "")) as child:
    check(nm._run(["/plugin", "settings", "multibox", "API_KEY", "-"], "hidden\n") == 0
          and child.call_args == mock.call(["sh", nm.LAUNCHER, "/plugin", "settings", "multibox", "API_KEY", "-"],
                                          input="hidden\n", text=True), "secret reaches child stdin, not argv")
with mock.patch.object(nm.subprocess, "run", side_effect=KeyboardInterrupt):
    check(nm._run(["/provider"]) == 130, "interrupted child preserves status 130")
with mock.patch.object(nm, "_run", return_value=3) as child, mock.patch("builtins.input", side_effect=EOFError) as enter, \
        contextlib.redirect_stdout(io.StringIO()) as out:
    status = nm._launch(["/plugin", "settings", "multibox", "API_KEY", "-"], "hidden\n")
check(status == 3 and child.call_args == mock.call(["/plugin", "settings", "multibox", "API_KEY", "-"], "hidden\n")
      and "hidden" not in out.getvalue() and "Exit status 3." in enter.call_args[0][0],
      "a suspended command keeps its stdin, reports its status and waits for Enter (EOF tolerated)")
for completed, expected in ((subprocess.CompletedProcess([], 0, "Priority saved.\n\n", ""), (0, "Priority saved.")),
                            (subprocess.CompletedProcess([], 0, "", ""), (0, "Done.")),
                            (subprocess.CompletedProcess([], 2, "out\n", "bad provider\n"), (2, "bad provider")),
                            (subprocess.CompletedProcess([], 1, "only stdout\n", ""), (1, "only stdout")),
                            (subprocess.CompletedProcess([], 5, "", ""), (5, "Exit status 5."))):
    with mock.patch.object(nm.subprocess, "run", return_value=completed) as child:
        check(nm._capture(["/provider", "priority", "openrouter,claude"]) == expected
              and child.call_args == mock.call(["sh", nm.LAUNCHER, "/provider", "priority", "openrouter,claude"],
                                              stdin=nm.subprocess.DEVNULL, capture_output=True, text=True),
              "a captured state change runs the same launcher argv without the terminal: %r" % (expected,))
provider_output = json.dumps([
    {"name": "future-provider", "kind": "consumer", "authenticated": True},
    {"name": "other-provider", "kind": "consumer", "authenticated": False},
    {"name": "openrouter", "kind": "platform", "authenticated": True},
])
with mock.patch.object(nm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, provider_output, "")):
    check(nm._consumers() == [("future-provider", True), ("other-provider", False)],
          "consumer names are dynamic, authentication explicit, platform APIs excluded")
with mock.patch.object(nm.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "failed\n", "reason\n")), \
        contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
    check(nm._consumers() is None and out.getvalue() == "failed\n" and err.getvalue() == "reason\n",
          "provider listing errors are printed and cancel selection")
for invalid in ("not json", "{}", "[null]"):
    with mock.patch.object(nm.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, invalid, "")), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        check(nm._consumers() is None and "update the orchestrator CLI" in err.getvalue(),
              "invalid provider transport cancels with upgrade guidance")
for outcome in (OSError("no docker"), subprocess.TimeoutExpired("docker", 10)):
    with mock.patch.object(nm.subprocess, "run", side_effect=outcome):
        check(not nm._orchestrator_running(), "unavailable Docker disables container actions")

public = dict(entry["settings"][0], choices=["a/b", "c/d"])
secret = entry["settings"][1]
menu_entry = dict(entry, enabled=False, error=None, settings=[public, secret])
providers = json.loads(provider_output)
model_rows = [
    {"id": "nvidia/free", "name": "Nemotron", "context": 1000000,
     "input_price": "0", "output_price": "0", "free": True},
    {"id": "vendor/paid", "name": "Other", "context": None,
     "input_price": "0.15", "output_price": "variable", "free": False},
    {"id": "a/cheap", "name": "Zed", "context": 5000,
     "input_price": "0.01", "output_price": "0.02", "free": False},
]
consumer_rows = [{"id": "claude-a", "name": "Claude A", "context": 200000,
                  "input_price": None, "output_price": None, "free": False},
                 {"id": "claude-b", "name": "Claude B", "context": None,
                  "input_price": None, "output_price": None, "free": False}]
priority_rows = [{"name": "claude", "kind": "consumer", "active": True},
                 {"name": "openrouter", "kind": "platform", "active": True}]

metadata_original = nm._metadata


def metadata_for(args):
    """The container's --json transport for the menu tests."""
    if args == ["/provider"]:
        return providers
    if args == ["/provider", "priority"]:
        return priority_rows
    return consumer_rows if args[-1] == "claude" else model_rows


class Menu:
    """Drive nesti_menu.NestiMenu headless through Textual's Pilot; scripts/nesti is never run."""

    def __init__(self, entries=None, running=True, consumers=None, metadata=metadata_for, selected=None,
                 capture_status=0, overview_error=None, capture=None, updates=None, check=None, projects=None,
                 start=None):
        self.entries = [menu_entry] if entries is None else entries
        self.start = start
        self.projects = ([], None) if projects is None else projects  # never the checkout's .env or state/
        self.running, self.consumers, self.metadata, self.selected = running, consumers, metadata, selected
        self.capture_status, self.overview_error, self.capture = capture_status, overview_error, capture
        self.updates, self.check, self.holding = [] if updates is None else updates, check, False
        self.launched, self.captured, self.notes = [], [], []

    def run(self, script):
        notify = nm.NestiMenu.notify

        def record(app, message, **kwargs):
            self.notes.append((message, kwargs.get("severity", "information")))
            return notify(app, message, **kwargs)

        async def session():
            self.app = nm.NestiMenu(self.start)
            async with self.app.run_test(size=(120, 40)) as self.pilot:
                await self.idle()
                await script(self)
                self.final_screen = self.app.screen_stack[-1] if self.app.screen_stack else None
            return self.app

        overview = dict(side_effect=self.overview_error) if self.overview_error else dict(return_value=self.entries)
        updates = dict(side_effect=self.check) if self.check else dict(return_value=self.updates)
        with mock.patch.object(nm, "_orchestrator_running", return_value=self.running), \
                mock.patch.object(nm, "_projects", return_value=self.projects), \
                mock.patch.object(np, "plugin_overview", **overview) as self.overview, \
                mock.patch.object(np, "check_updates", **updates) as self.update_checks, \
                mock.patch.object(nm, "_metadata", side_effect=self.metadata) as self.metadata_calls, \
                mock.patch.object(nm, "_consumers", return_value=self.consumers), \
                mock.patch.object(nm, "_selected_model", return_value=self.selected) as self.selected_calls, \
                mock.patch.object(nm, "_launch", side_effect=lambda args, stdin_text=None:
                                  self.launched.append((args, stdin_text)) or 0), \
                mock.patch.object(nm, "_capture", side_effect=self.capture or (lambda args:
                                  self.captured.append(args) or (self.capture_status, "captured"))), \
                mock.patch.object(nm.NestiMenu, "notify", record), \
                mock.patch.object(nm.NestiMenu, "suspend", mock.MagicMock(side_effect=contextlib.nullcontext)) \
                as self.suspends:
            asyncio.run(session())
        return self

    async def until(self, condition):
        for _ in range(500):
            if condition():
                return
            await self.pilot.pause(0.01)
        raise AssertionError("menu did not reach the expected state")

    def settled(self):
        """No worker or loading indicator is busy, except flows waiting for a dialog they opened."""
        stack = self.app.screen_stack
        waiting = {"check_updates"} if self.holding else set()
        if len(stack) > 1:
            waiting.add("open_action")
        if isinstance(stack[-1], nm.ModalScreen) and any(isinstance(s, (nm.ModelsScreen, nm.PriorityScreen))
                                                         for s in stack):
            waiting.update(("choose", "row_menu"))
        return (all(worker.is_finished or worker.name in waiting for worker in self.app.workers)
                and not any(widget.loading for widget in self.app.screen.query(".content")))

    async def idle(self):
        await self.until(lambda: not self.app.screen_stack or self.settled())
        await self.pilot.pause()
        if self.app.screen_stack:
            main = self.app.screen_stack[0]
            self.rows = [(item.value, item.disabled, str(item.query_one(nm.Label).render()))
                         for item in main.query_one("#menu").children]
            self.status = str(main.query_one("#status").render())

    async def screen(self, kind):
        await self.until(lambda: isinstance(self.app.screen, kind))
        return self.app.screen

    async def choose(self, value):
        """Highlight the main-menu row for *value* (a plugin name or an action) and press Enter."""
        menu = self.app.query_one("#menu")
        menu.index = next(i for i, item in enumerate(menu.children) if nm._menu_key(item.value) == value)
        await self.pilot.press("enter")

    async def pick(self, index):
        """Choose option *index* of the open ChoiceScreen."""
        options = (await self.screen(nm.ChoiceScreen)).query_one(nm.OptionList)
        options.highlighted = index
        await self.pilot.press("enter")

    async def type_into(self, kind, value):
        dialog = await self.screen(kind)
        dialog.query_one(nm.Input).value = value
        await self.pilot.press("enter")


def scripted(*steps):
    """A Menu script from (method, argument) steps, ending once the menu is idle again."""
    async def script(menu):
        for step, argument in steps:
            if step == "press":
                await menu.pilot.press(*argument)
            else:
                await getattr(menu, step)(argument)
        await menu.idle()
    return script


for name in ("stats", "arch", "boost", "provider", "usage"):
    async def secret_script(menu, name=name):
        await menu.choose(name)
        await menu.pick(1)
        await menu.type_into(nm.SettingScreen, "menu-secret")
        await menu.idle()
    menu = Menu(entries=[dict(menu_entry, name=name)]).run(secret_script)
    check(menu.launched == [(["/plugin", "settings", name, "API_KEY", "-"], "menu-secret\n")]
          and menu.suspends.call_count == 1,
          "conflicting plugin %s stays host-routed and keeps the secret on stdin, never argv" % name)


async def cancel_choice(menu):
    await menu.choose("multibox")
    await menu.screen(nm.ChoiceScreen)
    await menu.pilot.press("escape")
    await menu.idle()


async def cancel_back(menu):
    await menu.choose("multibox")
    await menu.pick(3)
    await menu.idle()


async def cancel_setting(menu):
    await menu.choose("multibox")
    await menu.pick(1)
    await menu.screen(nm.SettingScreen)
    await menu.pilot.press("escape")
    await menu.idle()


async def empty_secret(menu):
    await menu.choose("multibox")
    await menu.pick(1)
    await menu.type_into(nm.SettingScreen, "")
    await menu.idle()


for script in (cancel_choice, cancel_back, cancel_setting, empty_secret):
    menu = Menu().run(script)
    check(not menu.launched and not menu.captured and not isinstance(menu.final_screen, nm.ModalScreen),
          "plugin cancellation (%s) never runs an action and returns to the menu" % script.__name__)


async def choose_value(menu):
    await menu.choose("multibox")
    await menu.pick(0)
    dialog = await menu.screen(nm.SettingScreen)
    dialog.query_one(nm.Select).value = "c/d"
    await menu.pilot.pause()
    await menu.pilot.click("#save")
    await menu.idle()


menu = Menu().run(choose_value)
check(menu.launched == [(["/plugin", "settings", "multibox", "MODEL", "c/d"], None)],
      "a choice setting is picked from a list and runs the direct command")
for enabled, expected in ((False, "enable"), (True, "disable")):
    async def toggle_plugin(menu):
        await menu.choose("multibox")
        await menu.pick(2)
        await menu.idle()
    menu = Menu(entries=[dict(menu_entry, enabled=enabled)]).run(toggle_plugin)
    check(menu.launched == [(["/plugin", expected, "multibox"], None)] and menu.suspends.call_count == 1,
          "plugin %s runs suspended with its output visible" % expected)


async def free_text(menu):
    await menu.choose("multibox")
    await menu.pick(0)
    await menu.type_into(nm.SettingScreen, "bad value")
    await menu.pilot.pause()
    menu.rejected = (isinstance(menu.app.screen, nm.SettingScreen) and not menu.launched
                     and nm.VALUE_HINT in str(menu.app.screen.query_one("#error").render()))
    await menu.type_into(nm.SettingScreen, "free/value")
    await menu.idle()


menu = Menu(entries=[dict(menu_entry, settings=[dict(public, choices=None)])]).run(free_text)
check(menu.rejected and menu.launched == [(["/plugin", "settings", "multibox", "MODEL", "free/value"], None)],
      "free text is validated in place and only a valid value routes the declared key")

project_base = {"forge": "github", "url": "https://github.com", "api_url": "https://api.github.com", "branch": "main",
                "path": str(BASE), "backend": "php", "app_mode": "spa", "frontend": "primevue", "current": False,
                "missing": False, "token_set": True, "last_orchestrated": None}
project_rows = [
    dict(project_base, identity="github.com/acme/shop", repository="acme/shop", current=True,
         last_orchestrated="2026-12-18T10:00:00Z"),
    dict(project_base, identity="gitlab.com/acme/api", forge="gitlab", url="https://gitlab.com", api_url=None,
         repository="acme/api", token_set=False, backend="rust"),
    dict(project_base, identity="github.com/acme/gone", repository="acme/gone", path=str(BASE / "gone"), missing=True),
]
menu = Menu(projects=(project_rows, None)).run(scripted())
texts = {nm._menu_key(value): text for value, _, text in menu.rows if value is not None}
headings = [text for value, disabled, text in menu.rows if value is None and disabled]
check("Projects" in headings and "Current project" in headings and "Project" not in headings
      and "CURRENT" in texts[("project", "github.com/acme/shop")] and "NotFound" not in texts[("project", "github.com/acme/shop")]
      and "NotFound" in texts[("project", "github.com/acme/gone")]
      and "never orchestrated" in texts[("project", "gitlab.com/acme/api")]
      and "last orchestrated 2026-12-18 10:00 UTC" in texts[("project", "github.com/acme/shop")],
      "the Projects section lists forge addresses with CURRENT / NotFound badges and the last orchestration")
check(texts[("project", "github.com/acme/shop")].startswith("[PHP]  github.com/acme/shop")
      and texts[("project", "gitlab.com/acme/api")].startswith("[RUST] gitlab.com/acme/api"),
      "each project row starts with its backend, the names aligned")
menu = Menu(projects=([dict(project_rows[0], backend="go")], None)).run(scripted())
check(any(text.startswith("[GO]") and not disabled for _, disabled, text in menu.rows),
      "an unknown backend value in .env still shows an editable row")
menu = Menu(projects=(None, "state/projects.json is not a version 1 projects registry")).run(scripted())
check(any(disabled and "Cannot read the projects registry" in text for _, disabled, text in menu.rows),
      "an unreadable projects registry shows as a disabled row")


async def project_switch_reasons(menu):
    menu.reasons = {}
    for project in ("github.com/acme/shop", "github.com/acme/gone"):
        await menu.choose(("project", project))
        dialog = await menu.screen(nm.ChoiceScreen)
        menu.reasons[project] = dialog.options[-1][2]
        menu.body = dialog.body
        await menu.pilot.press("escape")
        await menu.idle()


menu = Menu(projects=(project_rows, None)).run(project_switch_reasons)
check("current project" in menu.reasons["github.com/acme/shop"] and "not found" in menu.reasons["github.com/acme/gone"]
      and not menu.launched and "token:          set (NESTI_GITHUB_TOKEN)" in menu.body,
      "Switch is disabled with a reason for the current and a NotFound project; details show only the token state")


async def project_switch(menu):
    await menu.choose(("project", "gitlab.com/acme/api"))
    await menu.pick(8)
    dialog = await menu.screen(nm.ConfirmScreen)
    menu.question = dialog.question
    await menu.pilot.press("y")
    await menu.idle()


menu = Menu(projects=(project_rows, None)).run(project_switch)
check(menu.launched == [(["/project", "switch", "gitlab.com/acme/api", "--yes"], None)]
      and "recreates nesti-orchestrator, nesti-mcp, nesti-stats" in menu.question
      and "NESTI_GITLAB_TOKEN is not set" in menu.question,
      "Switch confirms (with the missing-token warning) and runs nesti /project switch suspended")


async def project_edit(menu):
    await menu.choose(("project", "gitlab.com/acme/api"))
    await menu.pick(3)
    await menu.type_into(nm.SettingScreen, "-bad")
    await menu.pilot.pause()
    menu.rejected = (isinstance(menu.app.screen, nm.SettingScreen) and not menu.captured
                     and "default branch" in str(menu.app.screen.query_one("#error").render()))
    await menu.type_into(nm.SettingScreen, "develop")
    await menu.idle()


menu = Menu(projects=(project_rows, None)).run(project_edit)
check(menu.rejected and menu.captured == [["/project", "set", "gitlab.com/acme/api", "branch", "develop"]]
      and not menu.launched,
      "editing another project validates in the dialog and captures nesti /project set")


async def current_edit(menu):
    await menu.choose(("project", "github.com/acme/shop"))
    await menu.pick(3)
    await menu.type_into(nm.SettingScreen, "develop")
    await menu.screen(nm.ConfirmScreen)
    await menu.pilot.press("y")
    await menu.idle()


menu = Menu(projects=(project_rows, None)).run(current_edit)
check(menu.launched == [(["/project", "set", "github.com/acme/shop", "branch", "develop", "--yes"], None)]
      and not menu.captured,
      "editing the current project confirms the .env rewrite and recreate, then runs suspended")

tag_update = {"name": "multibox", "status": "outdated", "installed": "ebd8654 (version unknown)", "available": "v5.4.0",
              "target": "v5.4.0", "ref": "v5.4.0", "command": "nesti /plugin update multibox --ref v5.4.0",
              "reason": None}
head_update = dict(tag_update, available="new commits on the default branch (2ffa773)", target="latest commit",
                   ref=None, command="nesti /plugin update multibox")
menu = Menu(updates=[tag_update]).run(scripted())
texts = {nm._menu_key(value): text for value, _, text in menu.rows if value is not None}
check(any(disabled and value is None and "Updates available: multibox → v5.4.0" in text for value, disabled, text in menu.rows)
      and "update: ebd8654 (version unknown) → v5.4.0" in texts["multibox"]
      and ("Plugin updates available: multibox → v5.4.0", "warning") in menu.notes and not menu.launched,
      "an outdated plugin is flagged in a notice row, on its own row and in a warning, and nothing runs")
menu = Menu(updates=[dict(tag_update, status="failed", reason="Permission denied (publickey).")]).run(scripted())
check(not any("Updates available" in text for _, _, text in menu.rows)
      and any("update check failed: Permission denied (publickey)." in text for _, _, text in menu.rows),
      "a failed update check is shown on the plugin row, never as an update")
for update, expected in ((tag_update, ["/plugin", "update", "multibox", "--ref", "v5.4.0"]),
                         (head_update, ["/plugin", "update", "multibox"])):
    for answer, acts in ((["n"], False), (["y"], True)):
        async def update_plugin(menu, answer=answer):
            await menu.choose("multibox")
            dialog = await menu.screen(nm.ChoiceScreen)
            menu.first = str(dialog.options[0][0])
            await menu.pick(0)
            confirm = await menu.screen(nm.ConfirmScreen)
            menu.question = confirm.question
            await menu.pilot.press(*answer)
            await menu.idle()
        menu = Menu(updates=[update]).run(update_plugin)
        check(menu.first == "Update to %s" % update["target"] and update["command"] in menu.question
              and menu.launched == ([(expected, None)] if acts else [])
              and menu.update_checks.call_count == (2 if acts else 1),
              "Update to %s needs an explicit Yes, then runs %s and checks again" % (update["target"], expected))
gate = threading.Event()


def slow_check(paths):
    gate.wait(10)
    return [tag_update]


async def check_in_background(menu):
    menu.before = [text for _, _, text in menu.rows]
    await menu.choose("/stats")
    await menu.idle()
    menu.during = list(menu.launched)
    gate.set()
    menu.holding = False
    await menu.idle()


menu = Menu(check=slow_check)
menu.holding = True
menu.run(check_in_background)
check(any("Checking plugins for updates" in text for text in menu.before) and menu.during == [(["/stats"], None)]
      and any("Updates available" in text for _, _, text in menu.rows),
      "the menu stays usable while the update check runs, then flags the update")

menu = Menu(running=False).run(scripted())
rows = {nm._menu_key(value): (disabled, text) for value, disabled, text in menu.rows if value is not None}
check(all(rows[action][0] and nm.STOPPED_REASON in rows[action][1]
          for action in ("/provider", "priority", "login", "logout", "/usage", "/stats", "/arch", "/boost"))
      and not rows["multibox"][0] and not rows["exit"][0] and nm.NOT_RUNNING in menu.status,
      "stopped container disables only provider/project actions, each showing the reason")


async def usage_dialog(menu):
    menu.reads = menu.overview.call_count
    await menu.choose("/usage")
    dialog = await menu.screen(nm.ChoiceScreen)
    menu.body = str(dialog.query_one(".body").render())
    await menu.pilot.press("escape")
    await menu.idle()


with mock.patch.object(nm, "_usage_report", return_value="ChatGPT 7 Day\n███░  88%  2d4h") as report:
    menu = Menu().run(usage_dialog)
check(report.call_count == 1 and "ChatGPT 7 Day" in menu.body and not menu.launched
      and not isinstance(menu.final_screen, nm.ModalScreen) and menu.overview.call_count == menu.reads + 1,
      "usage and quota open in a menu dialog, never on the suspended terminal, and the state refreshes")
for action in ("/stats", "/arch"):
    menu = Menu().run(scripted(("choose", action)))
    check(menu.launched == [([action], None)], "%s runs the direct CLI command" % action)


def confirmed(action, answer, consumers=None):
    """Open *action*, reach its confirmation, record the focused button, then answer with *answer*."""
    async def script(menu):
        await menu.choose(action)
        if action == "logout":
            await menu.pick(0)
        dialog = await menu.screen(nm.ConfirmScreen)
        await menu.pilot.pause()
        menu.focused = dialog.focused.id if dialog.focused else None
        await menu.pilot.press(*answer)
        await menu.idle()
    return Menu(consumers=consumers).run(script)


for action, expected in (("logout", ["/provider", "logout", "future-provider"]), ("/boost", ["/boost"])):
    for answer, acts in ((["enter"], False), (["escape"], False), (["n"], False), (["y"], True),
                         (["tab", "enter"], True)):
        menu = confirmed(action, answer, consumers=[("future-provider", True), ("other-provider", False)])
        check(menu.focused == "no" and menu.launched == ([(expected, None)] if acts else []),
              "%s needs an explicit Yes (default No); %s %s" % (action, "+".join(answer), "acts" if acts else "cancels"))


async def logout_offer(menu):
    await menu.choose("logout")
    dialog = await menu.screen(nm.ChoiceScreen)
    menu.offered = [dialog.options[i][0] for i in range(len(dialog.options))]
    await menu.pilot.press("escape")
    await menu.idle()


menu = Menu(consumers=[("future-provider", True), ("other-provider", False)]).run(logout_offer)
check(menu.offered == ["future-provider"] and not menu.launched, "logout offers only authenticated consumers")
menu = Menu(consumers=[("future-provider", True), ("other-provider", False)]).run(
    scripted(("choose", "login"), ("pick", 1)))
check(menu.launched == [(["/provider", "login", "other-provider"], None)], "login runs without confirmation")
menu = Menu(consumers=[]).run(scripted(("choose", "logout")))
check(("No consumer provider is logged in.", "warning") in menu.notes and not menu.launched, "empty logout explains state")
menu = Menu(entries=[]).run(scripted())
check(any("No plugins installed" in text and disabled for _, disabled, text in menu.rows),
      "empty plugin list offers installation guidance")
for keys in (["q"], ["ctrl+c"], ["escape"]):
    menu = Menu(overview_error=np.PluginError("broken registry")).run(scripted(("press", keys)))
    check(menu.app.return_code == 0 and not menu.launched
          and any("Plugins: broken registry" in text and disabled for _, disabled, text in menu.rows),
          "a broken registry shows a disabled row and %s still exits cleanly" % "+".join(keys))


def browse(script, selected=None, name="openrouter", capture_status=0):
    """Open ModelsScreen for *name* through Provider status and run *script* on it."""
    async def run(menu):
        await menu.choose("/provider")
        await menu.pick([p["name"] for p in providers].index(name) if name != "claude" else 0)
        menu.models = await menu.screen(nm.ModelsScreen)
        await menu.idle()
        await script(menu)
        await menu.idle()
    metadata = metadata_for if name != "claude" else (
        lambda args: [{"name": "claude", "kind": "consumer", "authenticated": True}] if args == ["/provider"]
        else metadata_for(args))
    return Menu(selected=selected, metadata=metadata, capture_status=capture_status).run(run)


def table_ids(menu):
    table = menu.models.query_one(nm.DataTable)
    return [table.coordinate_to_cell_key((row, 0)).row_key.value for row in range(table.row_count)]


def cell(menu, row_key, column):
    return menu.models.query_one(nm.DataTable).get_cell(row_key, column)


async def filter_models(menu):
    menu.models.query_one("#filter").value = "NVIDIA"
    await menu.pilot.pause()
    menu.filtered = table_ids(menu)
    menu.models.query_one("#filter").value = "absent"
    await menu.pilot.pause()
    menu.absent = (table_ids(menu), menu.models.query_one("#empty").display)
    menu.models.query_one("#filter").value = ""
    await menu.pilot.pause()
    menu.columns = [key.value for key in menu.models.query_one(nm.DataTable).columns]
    menu.badges = {key: cell(menu, key, "badges") for key in table_ids(menu)}
    menu.orders = []
    for _ in range(5):
        await menu.pilot.press("s")
        menu.orders.append(table_ids(menu))


menu = browse(filter_models, selected="vendor/paid")
check(menu.metadata_calls.call_args_list[-1] == mock.call(["/provider", "models", "openrouter"])
      and menu.filtered == ["nvidia/free"] and menu.absent == ([], True),
      "the live filter matches model IDs case-insensitively and an empty result says so")
check(menu.columns == ["id", "badges", "name", "context", "input_price", "output_price"],
      "the model list shows Badges directly after ID")
check(menu.badges["vendor/paid"].plain == "SELECTED" and menu.badges["nvidia/free"].plain == "FREE"
      and menu.badges["a/cheap"].plain == ""
      and str(menu.badges["vendor/paid"].spans[0].style) == "#ff8700"
      and str(menu.badges["nvidia/free"].spans[0].style) == "bold green",
      "only the effective selection is marked SELECTED (orange), free models FREE (bold green)")
check(menu.orders == [["a/cheap", "nvidia/free", "vendor/paid"], ["nvidia/free", "vendor/paid", "a/cheap"],
                      ["a/cheap", "nvidia/free", "vendor/paid"], ["nvidia/free", "a/cheap", "vendor/paid"],
                      ["nvidia/free", "a/cheap", "vendor/paid"]],
      "columns sort by ID, name, context and prices; unknown values sort last")
check(not menu.launched and not menu.captured, "model browsing never mutates configuration")
for selection in (None, ""):
    menu = browse(filter_models, selected=selection)
    check(not any("SELECTED" in badge.plain for badge in menu.badges.values()),
          "an unset or empty selection marks nothing")


def use_model(answer, model="nvidia/free"):
    async def script(menu):
        table = menu.models.query_one(nm.DataTable)
        table.move_cursor(row=table.get_row_index(model))
        await menu.pilot.press("enter")
        menu.details = str((await menu.screen(nm.ChoiceScreen)).query_one(".body").render())
        await menu.pick(0)
        dialog = await menu.screen(nm.ConfirmScreen)
        await menu.pilot.pause()
        menu.question, menu.focused = dialog.question, dialog.focused.id
        await menu.pilot.press(answer)
        await menu.until(lambda: isinstance(menu.app.screen, nm.ModelsScreen))
        await menu.idle()
        menu.badges = {key: cell(menu, key, "badges").plain for key in table_ids(menu)}
        menu.prices = {key: cell(menu, key, "input_price").plain for key in table_ids(menu)}
    return script


for answer, status in (("enter", 0), ("y", 0), ("y", 1), ("y", 130)):
    menu = browse(use_model(answer), capture_status=status)
    applied = answer == "y"
    check(menu.focused == "no" and "nvidia/free" in menu.question and "planner and coder" in menu.question
          and menu.captured == ([["/provider", "model", "openrouter", "nvidia/free"]] if applied else [])
          and menu.suspends.call_count == 0
          and menu.selected_calls.call_count == (2 if applied and status == 0 else 1),
          "model selection needs an explicit Yes, runs captured and re-reads the selection only on success "
          "(%s, status %d)" % (answer, status))
check("[FREE] nvidia/free — Nemotron | context 1,000,000 | in $0 / out $0 per 1M" in menu.details
      and "Catalog prices are indicative" in menu.details and "unchanged" in menu.details,
      "model details show badges, context, prices and the effect note")
menu = browse(use_model("y", "claude-b"), selected="claude-a", name="claude")
check("$" not in menu.details and "per 1M" not in menu.details and "subsequent claude calls" in menu.details
      and menu.captured == [["/provider", "model", "claude", "claude-b"]]
      and menu.prices["claude-a"] == "—",
      "subscription models render without prices and select through the existing setter")


async def plugin_model(menu):
    await menu.choose("multibox")
    await menu.pick(0)
    menu.models = await menu.screen(nm.ModelsScreen)
    await menu.idle()
    menu.before = {key: cell(menu, key, "badges").plain for key in table_ids(menu)}
    table = menu.models.query_one(nm.DataTable)
    table.move_cursor(row=table.get_row_index("nvidia/free"))
    await menu.pilot.press("enter")
    menu.details = str((await menu.screen(nm.ChoiceScreen)).query_one(".body").render())
    await menu.pick(0)
    menu.question = (await menu.screen(nm.ConfirmScreen)).question
    await menu.pilot.press("y")
    await menu.until(lambda: isinstance(menu.app.screen, nm.ModelsScreen))
    await menu.idle()
    menu.after = {key: cell(menu, key, "badges").plain for key in table_ids(menu)}
    await menu.pilot.press("escape")
    await menu.idle()


model_setting = dict(public, choices=None, model="openrouter", value="vendor/paid")
menu = Menu(entries=[dict(menu_entry, settings=[model_setting, secret])]).run(plugin_model)
check(menu.metadata_calls.call_args_list == [mock.call(["/provider", "models", "openrouter"])]
      and menu.before["vendor/paid"] == "SELECTED" and menu.after["nvidia/free"] == "SELECTED FREE"
      and "multibox" in menu.question and "MODEL" in menu.question and "planner and coder" not in menu.question
      and "multibox plugin's MODEL" in menu.details
      and menu.launched == [(["/plugin", "settings", "multibox", "MODEL", "nvidia/free"], None)]
      and not menu.captured and menu.selected_calls.call_count == 0,
      "a plugin model setting reuses the model browser: its value is SELECTED and the choice sets the plugin key")


async def provider_picks(menu):
    await menu.choose("/provider")
    await menu.pick(1)
    await menu.pick(2)
    menu.opened = (await menu.screen(nm.ModelsScreen)).provider
    await menu.pilot.press("escape")
    await menu.pick(0)
    await menu.screen(nm.ModelsScreen)
    await menu.pilot.press("escape")
    await menu.screen(nm.ChoiceScreen)
    await menu.pilot.press("escape")
    await menu.idle()


menu = Menu().run(provider_picks)
check(menu.opened == "openrouter"
      and [c for c in menu.metadata_calls.call_args_list if c[0][0][1:2] == ["models"]]
      == [mock.call(["/provider", "models", "openrouter"]), mock.call(["/provider", "models", "future-provider"])]
      and not menu.launched and not menu.captured,
      "provider status opens the model browser for a platform API and an authenticated consumer")
check(any("other-provider is not logged in" in note and "nesti /provider login other-provider" in note
          and severity == "warning" for note, severity in menu.notes),
      "an unauthenticated consumer is told to log in instead of browsing models")


def priority(*keys):
    async def script(menu):
        await menu.choose("priority")
        screen = await menu.screen(nm.PriorityScreen)
        await menu.idle()
        menu.first_up = screen.check_action("move", (-1,))
        await menu.pilot.press(*keys)
        await menu.idle()
    return Menu().run(script)


for keys, expected in ((["u"], []), (["down", "d"], []), (["down", "u"], [["/provider", "priority", "openrouter,claude"]]),
                       (["d"], [["/provider", "priority", "openrouter,claude"]]),
                       (["space"], [["/provider", "deactivate", "claude"]])):
    menu = priority(*keys)
    check(menu.first_up is None and menu.captured == expected and menu.suspends.call_count == 0
          and not menu.launched and (not expected or ("captured", "information") in menu.notes)
          and menu.metadata_calls.call_count == (2 if expected else 1),
          "priority %s runs captured without suspending, notifies and re-reads the order" % "+".join(keys))
menu = Menu(metadata=lambda args: []).run(scripted(("choose", "priority")))
check((nm.NO_PRIORITY, "warning") in menu.notes and not isinstance(menu.final_screen, nm.PriorityScreen),
      "an empty priority list explains how to add a provider")


def row_menu(keys, then):
    """Open the priority row menu with *keys*, record its options, then run *then* (option index or key list)."""
    async def script(menu):
        await menu.choose("priority")
        await menu.screen(nm.PriorityScreen)
        await menu.idle()
        await menu.pilot.press(*keys)
        dialog = await menu.screen(nm.ChoiceScreen)
        options = dialog.query_one(nm.OptionList)
        menu.heading = dialog.heading
        menu.options = [(str(options.get_option_at_index(i).prompt), options.get_option_at_index(i).disabled)
                        for i in range(options.option_count)]
        if isinstance(then, int):
            options.highlighted = then
            await menu.pilot.press("enter")
            await menu.pilot.pause()
            menu.still_open = isinstance(menu.app.screen, nm.ChoiceScreen)
            if menu.still_open:
                await menu.pilot.press("escape")
        else:
            await menu.pilot.press(*then)
        await menu.screen(nm.PriorityScreen)
        await menu.idle()
        menu.cursor = menu.app.screen.query_one(nm.DataTable).cursor_row
    return Menu().run(script)


menu = row_menu(["down", "enter"], 0)
check(menu.heading == "openrouter" and menu.options[0] == ("Move up", False)
      and menu.options[1] == ("Move down  Already last", True) and menu.options[2] == ("Deactivate", False)
      and menu.captured == [["/provider", "priority", "openrouter,claude"]] and menu.suspends.call_count == 0
      and ("captured", "information") in menu.notes and menu.metadata_calls.call_count == 2,
      "Enter on a row opens its action menu; Move up runs the captured priority change and notifies")
menu = row_menu(["enter"], 0)
check(menu.options[0] == ("Move up  Already first", True) and menu.still_open and not menu.captured,
      "the first row's Move up is disabled with its reason and runs nothing")
menu = row_menu(["enter"], 2)
check(menu.captured == [["/provider", "deactivate", "claude"]] and menu.suspends.call_count == 0 and menu.cursor == 0,
      "Deactivate from the row menu runs the same captured command and keeps the cursor on that provider")
class SlowCapture:
    """A _capture stand-in that records each call as it starts and blocks until released; outcomes per call."""

    def __init__(self, *outcomes):
        self.calls, self.gate, self.outcomes = [], threading.Event(), list(outcomes)

    def __call__(self, args):
        self.calls.append(args)
        if not self.gate.wait(10):
            raise AssertionError("capture never released")
        outcome = self.outcomes.pop(0) if self.outcomes else 0
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, "captured"


def busy(first, during, after=(), outcomes=(0,), down=False, row_action=False):
    """Start a slow priority change with *first*, press *during* (or run a row-menu action) while it runs."""
    fake = SlowCapture(*outcomes)

    async def script(menu):
        await menu.choose("priority")
        menu.priority = await menu.screen(nm.PriorityScreen)
        await menu.idle()
        if down:
            await menu.pilot.press("down")
        await menu.pilot.press(first)
        await menu.until(lambda: fake.calls)
        menu.dimmed = (menu.priority.check_action("toggle", ()) is None
                       and menu.priority.check_action("move", (-1,)) is None)
        await menu.pilot.press(*during)
        if row_action:  # what a row-menu choice calls; the table itself is behind the loading indicator now
            menu.priority.action_toggle()
        await menu.pilot.pause()
        menu.during = list(fake.calls)
        fake.gate.set()
        await menu.until(lambda: not menu.app.screen_stack or not menu.priority.busy)
        await menu.idle()
        if after and menu.app.screen_stack:
            await menu.pilot.press(*after)
            await menu.until(lambda: len(fake.calls) > len(menu.during))
            await menu.idle()

    menu = Menu(capture=fake)
    menu.error = None
    try:
        with contextlib.redirect_stderr(io.StringIO()):  # Textual prints the crashing worker's traceback
            menu.run(script)
    except WorkerFailed as exc:
        menu.error = exc.error
    return menu, fake.calls


deactivate = ["/provider", "deactivate", "claude"]
menu, calls = busy("space", ["space"])
check(menu.dimmed and menu.during == [deactivate] and calls == [deactivate] and not menu.priority.busy,
      "space twice during one capture runs exactly one deactivate; the keys are dimmed meanwhile")
menu, calls = busy("u", ["d"], down=True)
check(calls == [["/provider", "priority", "openrouter,claude"]], "u then d during one capture runs one change")
menu, calls = busy("space", [], row_action=True)
check(calls == [deactivate], "a row-menu action during a capture runs nothing")
menu, calls = busy("space", ["space"], after=["space"])
check(calls == [deactivate, deactivate] and not menu.priority.busy, "after a capture finishes the next key works again")
menu, calls = busy("space", [], after=["space"], outcomes=(1, 0))
check(calls == [deactivate, deactivate] and ("captured", "error") in menu.notes,
      "a failing capture clears the busy state")
menu, calls = busy("space", [], outcomes=(RuntimeError("boom"),))
check(str(menu.error) == "boom" and calls == [deactivate] and not menu.priority.busy,
      "a raising capture still clears the busy state before the error ends the menu")


def leave_during_capture(key):
    """Press *key* while a slow (failing) capture runs; record what stays open, then release the capture."""
    fake = SlowCapture(1)

    async def script(menu):
        await menu.choose("priority")
        menu.priority = await menu.screen(nm.PriorityScreen)
        await menu.idle()
        await menu.pilot.press("space")
        await menu.until(lambda: fake.calls)
        menu.back_dimmed = menu.priority.check_action("dismiss", ()) is None
        await menu.pilot.press(key)
        await menu.pilot.pause()
        menu.open_during = bool(menu.app.screen_stack) and menu.app.screen is menu.priority
        fake.gate.set()
        if menu.app.screen_stack:
            await menu.until(lambda: not menu.priority.busy)
            await menu.idle()
            await menu.pilot.press("escape")
            await menu.pilot.pause()
            menu.open_after = isinstance(menu.app.screen, nm.PriorityScreen)

    menu = Menu(capture=fake)
    with contextlib.redirect_stderr(io.StringIO()) as err:
        menu.run(script)
    menu.stderr = err.getvalue()
    return menu


menu = leave_during_capture("escape")
check(menu.back_dimmed and menu.open_during and ("captured", "error") in menu.notes and not menu.open_after,
      "Esc during a capture keeps the screen open until its outcome is shown; Esc afterwards closes it")
for key in ("q", "ctrl+c"):
    menu = leave_during_capture(key)
    check(menu.app.return_code == 0 and not menu.app.is_running and "Traceback" not in menu.stderr,
          "%s during a capture exits cleanly with code 0" % key)


for then in (["escape"], 3):
    menu = row_menu(["enter"], then)
    check(not menu.captured and not menu.launched and menu.options[3] == ("Back", False),
          "%s in the row menu runs nothing" % ("Escape" if then == ["escape"] else "Back"))


async def metadata_error(menu):
    with mock.patch.object(nm.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "reason\n")):
        menu.result = await menu.app.background(metadata_original, ["/provider"])
    await menu.pilot.pause()
    await menu.idle()


menu = Menu().run(metadata_error)
check(menu.result is None and ("reason", "error") in menu.notes,
      "a container CLI error inside the menu becomes a notification instead of text under the screen")
with mock.patch.object(nm.sys, "platform", "win32"), mock.patch.object(nm, "_windows_console", return_value=False), \
        mock.patch.object(nm, "NestiMenu") as app, contextlib.redirect_stderr(io.StringIO()) as err:
    check(nm.main([]) == 1 and "winpty nesti" in err.getvalue() and not app.called,
          "a Windows terminal without a console gets guidance instead of a hung menu")


async def start_on_plugin(menu):
    dialog = await menu.screen(nm.ChoiceScreen)
    menu.heading = dialog.heading
    await menu.pilot.press("escape")
    await menu.idle()


menu = Menu(start=menu_entry).run(start_on_plugin)
check(menu.heading == menu_entry["name"] and not isinstance(menu.final_screen, nm.ModalScreen) and not menu.launched,
      "--plugin opens on the plugin's screen; leaving it shows the main menu")
with mock.patch.object(np, "plugin_overview", return_value=[menu_entry]), mock.patch.object(nm, "NestiMenu") as app, \
        contextlib.redirect_stderr(io.StringIO()) as err:
    check(nm.main(["--plugin", "nope"]) == 1 and "nope is not an installed plugin" in err.getvalue() and not app.called,
          "--plugin with an unknown name exits with a message")
    nm.main(["--plugin", menu_entry["name"]])
    check(app.call_args == mock.call(menu_entry), "--plugin hands the plugin's overview entry to the menu")

installer = (REPO / "install.sh").read_text()
install_function = installer[installer.index("install_menu() {"):installer.index('LAUNCHER="$HOME/.local/bin/nesti"')]
install_root = BASE / "installer"
install_root.mkdir()
host_python = install_root / "host-python"
host_python.write_text('#!/bin/sh\n[ "$1" = -c ] && exit ${OLD_PYTHON:-0}\nmkdir .venv\nexit 1\n')
host_python.chmod(0o755)
script = 'set -Eeuo pipefail\nPYTHON=("%s")\n%s\necho plain-cli-survives\n' % (host_python, install_function)
for old in ("1", "0"):
    result = subprocess.run(["bash", "-c", script], cwd=install_root, env=dict(os.environ, OLD_PYTHON=old),
                            capture_output=True, text=True)
    check(result.returncode == 0 and "plain-cli-survives" in result.stdout and "Warning:" in result.stderr
          and not (install_root / ".venv").exists(), "failed new venv setup is optional and cleans only its partial directory")
(install_root / ".venv" / "Scripts").mkdir(parents=True)
sentinel = install_root / ".venv" / "keep"
sentinel.write_text("existing environment")
windows_python = install_root / ".venv" / "Scripts" / "python.exe"
windows_python.write_text('#!/bin/sh\n[ "$1" = -c ] && exit 0\necho pip-offline >&2\nexit 1\n')
windows_python.chmod(0o755)
result = subprocess.run(["bash", "-c", script], cwd=install_root, capture_output=True, text=True)
check(result.returncode == 0 and "pip-offline" in result.stderr and sentinel.read_text() == "existing environment",
      "existing Windows-path venv survives a pip failure and plain CLI setup continues")

print("\n%s" % ("All checks passed." if not _failures else "%d check(s) FAILED." % _failures))
_TMP.cleanup()
sys.exit(1 if _failures else 0)
