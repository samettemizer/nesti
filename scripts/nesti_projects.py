#!/usr/bin/env python3
"""Host-side ``nesti /project``: list, show, edit and switch the projects Nesti works on.

Runs on the host through ``scripts/nesti`` with Python 3.6+ and the standard library only
(``nesti_plugins`` for the .env helpers and Docker); the orchestrator imports ``record`` to note
each claimed issue. Nesti works on one project at a time: the one ``.env`` names.

``state/projects.json`` (atomic replace, never a token or any other secret):
  {"version": 1, "projects": {"<host>/<repository>" (forge.identity()): {
      "forge", "url", "api_url" (GitHub only), "repository", "branch", "path" (NESTI_PROJECT_PATH),
      "backend" (absent before Laravel for Rust = php), "app_mode", "frontend",
      "last_orchestrated" (UTC "YYYY-MM-DDTHH:MM:SSZ" or null)}}}

The orchestrator records the .env project at every claim; ``list``, ``show`` and the menu add or
refresh it from ``.env``. Editing the current project rewrites its ``.env`` keys in place and then,
like ``switch``, recreates the containers that read ``.env``: refused while a recorded run claim
(``nesti:claim:<identity>:*``) shows the orchestrator working on one of its issues, or while the
target's local folder is missing. A Rust project's sandbox image is built before ``.env`` changes.
"""

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

try:
    import nesti_plugins  # the host: scripts/ is on sys.path
except ImportError:  # the orchestrator imports this module as scripts.nesti_projects
    from scripts import nesti_plugins

REGISTRY_VERSION = 1
REGISTRY_NAME = "projects.json"
FORGES = ("github", "gitlab")
BACKENDS = ("php", "rust")  # backend_preset.PRESETS; that module needs a newer Python than the host may have
APP_MODES = ("api", "spa")
FRONTENDS = ("primevue", "react-mantine")
FIELDS = ("forge", "repository", "url", "branch", "path", "backend", "app_mode", "frontend")
FIELD_TITLES = {"forge": "Forge", "repository": "Repository", "url": "Server URL", "branch": "Default branch",
                "path": "Local path", "backend": "Backend", "app_mode": "App mode", "frontend": "Frontend"}
CHOICES = {"forge": FORGES, "backend": BACKENDS, "app_mode": APP_MODES, "frontend": FRONTENDS}
DEFAULT_URLS = {"github": "https://github.com", "gitlab": "https://gitlab.com"}
GITHUB_API = "https://api.github.com"
SERVICES = ("nesti-orchestrator", "nesti-mcp", "nesti-stats")  # every container that reads .env
REDIS = "nesti-redis"
CLAIM_PREFIX = "nesti:claim:"  # run_claims key schema
DESKTOP = "/run/desktop/mnt/host"  # install.sh's Docker Desktop form of a Windows NESTI_PROJECT_PATH
WINDOWS = os.name == "nt"
REPOSITORY_RE = {"github": re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"),
                 "gitlab": re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)+")}
REPOSITORY_HINT = {"github": "owner/name", "gitlab": "namespace/project"}
URL_RE = re.compile(r"https?://[^/\s]+(/\S*)?")
UNSAFE_RE = re.compile(r"['\"#$\\\x00-\x1f\x7f]")  # .env is read by Compose: '$' interpolates, '#' comments
PluginError, UsageError = nesti_plugins.PluginError, nesti_plugins.UsageError


def registry_file(root: str) -> str:
    """``state/projects.json`` below the Nesti root *root*."""
    return os.path.join(root, "state", REGISTRY_NAME)


def identity(entry: Mapping[str, Any]) -> str:
    """``host/namespace/project`` in lower case, as ``forge.identity()``."""
    return ("%s/%s" % (urlsplit(entry["url"]).hostname, entry["repository"])).lower()


def from_env(env: Mapping[str, str]) -> Optional[Dict[str, Any]]:
    """The project *env* (.env values or the orchestrator's environment) names; None when incomplete."""
    forge = (env.get("NESTI_FORGE") or "").strip().lower() or "gitlab"
    if forge not in FORGES:
        return None
    prefix = "NESTI_%s_" % forge.upper()
    url = (env.get(prefix + "URL") or (DEFAULT_URLS["github"] if forge == "github" else "")).rstrip("/")
    repository = env.get(prefix + "REPOSITORY") or ""
    if not repository or not urlsplit(url).hostname:
        return None
    entry = {"forge": forge, "url": url, "repository": repository,
             "branch": env.get(prefix + "DEFAULT_BRANCH") or "main", "path": env.get("NESTI_PROJECT_PATH") or "",
             "backend": (env.get("NESTI_BACKEND") or "").strip().lower() or "php",
             "app_mode": (env.get("NESTI_APP_MODE") or "").strip() or "spa",
             "frontend": (env.get("NESTI_FRONTEND") or "").strip() or "primevue"}
    if forge == "github":
        entry["api_url"] = (env.get("NESTI_GITHUB_API_URL") or GITHUB_API).rstrip("/")
    return entry


def load(path: str) -> Dict[str, Any]:
    """The registry at *path*, or an empty one when no project was recorded yet."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"version": REGISTRY_VERSION, "projects": {}}
    except (OSError, ValueError) as exc:
        raise PluginError("cannot read %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict) or data.get("version") != REGISTRY_VERSION or not isinstance(
            data.get("projects"), dict) or not all(isinstance(e, dict) for e in data["projects"].values()):
        raise PluginError("%s is not a version %d projects registry" % (path, REGISTRY_VERSION))
    for entry in data["projects"].values():
        entry.setdefault("backend", "php")  # recorded before Nesti knew a second backend
    return data


def save(path: str, registry: Dict[str, Any]) -> None:
    """Replace *path* in one step; as root (the orchestrator) the file keeps the state dir's owner."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    # shortcut: no lock; a host and a container write at the same instant can lose one update.
    fd, tmp = tempfile.mkstemp(dir=directory, prefix="." + REGISTRY_NAME + ".")  # pids repeat across namespaces
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write((json.dumps(registry, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            owner = os.stat(directory)
            os.chown(tmp, owner.st_uid, owner.st_gid)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def record(path: str, env: Mapping[str, str], orchestrated: bool = False) -> Dict[str, Any]:
    """Add or refresh *env*'s project in the registry at *path* (last orchestrated now when *orchestrated*)."""
    entry = from_env(env)
    if entry is None:
        raise PluginError("the configured project is incomplete (NESTI_FORGE, its server URL and repository)")
    registry = load(path)
    key = identity(entry)
    old = registry["projects"].get(key, {})
    entry["last_orchestrated"] = nesti_plugins._now() if orchestrated else old.get("last_orchestrated")
    if entry != old:
        registry["projects"][key] = entry
        save(path, registry)
    return entry


def host_path(value: str) -> str:
    """A NESTI_PROJECT_PATH as this host sees it (Windows: install.sh's Docker Desktop form → C:/…)."""
    if WINDOWS and value.startswith(DESKTOP + "/"):
        drive, _, rest = value[len(DESKTOP) + 1:].partition("/")
        return "%s:/%s" % (drive.upper(), rest)
    return value


def env_path(value: str) -> str:
    """A host directory in the NESTI_PROJECT_PATH form (Windows: C:/x → /run/desktop/mnt/host/c/x)."""
    if WINDOWS and re.match(r"[A-Za-z]:/", value):
        return "%s/%s%s" % (DESKTOP, value[0].lower(), value[2:])
    return value


def _found(value: str) -> bool:
    return bool(value) and os.path.isdir(host_path(value))


def token_set(env: Mapping[str, str], forge: str) -> bool:
    """True when .env holds a usable token for *forge*; the value itself is never exposed."""
    value = (env.get("NESTI_%s_TOKEN" % forge.upper()) or "").strip()
    return bool(value) and not value.startswith("your_")


def _env(root: str) -> Dict[str, str]:
    return nesti_plugins._read_env(os.path.join(root, ".env"))


def _current(root: str, env: Mapping[str, str]) -> Optional[str]:
    """Add or refresh the .env project in the registry; its identity, None when .env names none."""
    if from_env(env) is None:
        return None
    return identity(record(registry_file(root), env))


def overview(root: str) -> List[Dict[str, Any]]:
    """Every recorded project (the .env one added or refreshed), most recently orchestrated first.

    Each row is the entry plus ``identity``, ``current``, ``missing`` (local folder not found) and ``token_set``.
    """
    env = _env(root)
    current = _current(root, env)
    rows = [dict(entry, identity=key, current=key == current, missing=not _found(entry.get("path", "")),
                 token_set=token_set(env, entry.get("forge", "")))
            for key, entry in load(registry_file(root))["projects"].items()]
    rows.sort(key=lambda row: row["identity"])
    rows.sort(key=lambda row: row.get("last_orchestrated") or "", reverse=True)  # stable: never orchestrated last
    return rows


def badges(row: Mapping[str, Any]) -> List[str]:
    """``CURRENT`` and ``NotFound`` as they apply to *row*."""
    return (["CURRENT"] if row["current"] else []) + (["NotFound"] if row["missing"] else [])


def backend_tag(row: Mapping[str, Any]) -> str:
    """``[PHP]`` or ``[RUST]``."""
    return "[%s]" % row["backend"].upper()


def orchestrated_text(row: Mapping[str, Any]) -> str:
    """``last orchestrated 2026-12-18 10:00 UTC`` or ``never orchestrated``."""
    when = row.get("last_orchestrated")
    return "last orchestrated %s UTC" % when.replace("T", " ")[:16] if when else "never orchestrated"


def details(row: Mapping[str, Any]) -> str:
    """The project's settings as plain text; for the token only whether .env sets one."""
    lines = ["%s%s" % (row["identity"], "  (current)" if row["current"] else ""),
             "  forge:          %s" % row["forge"], "  server URL:     %s" % row["url"]]
    if row.get("api_url"):
        lines.append("  API URL:        %s" % row["api_url"])
    lines += ["  repository:     %s" % row["repository"], "  default branch: %s" % row["branch"],
              "  local path:     %s%s" % (row["path"] or "(unset)", "  (not found)" if row["missing"] else ""),
              "  backend:        %s" % row["backend"],
              "  app mode:       %s" % row["app_mode"], "  frontend:       %s" % row["frontend"],
              "  orchestrated:   %s" % orchestrated_text(row).replace("last orchestrated ", ""),
              "  token:          %s (NESTI_%s_TOKEN)"
              % ("set" if row["token_set"] else "not set", row["forge"].upper())]
    return "\n".join(lines)


def apply(entry: Mapping[str, Any], field: str, value: str) -> Dict[str, Any]:
    """A copy of *entry* with *field* set to the validated *value*; ``UsageError`` names the rule."""
    if field not in FIELDS:
        raise UsageError("unknown field %r; choose one of: %s" % (field, ", ".join(FIELDS)))
    value = value.strip()
    if field == "path" and WINDOWS:
        value = value.replace("\\", "/")
    if not value or UNSAFE_RE.search(value):
        raise UsageError("%s must not be empty or contain quotes, #, $, \\ or control characters"
                         % FIELD_TITLES[field].lower())
    updated = dict(entry)
    forge = entry["forge"]
    if field in CHOICES:
        if value not in CHOICES[field]:
            raise UsageError("%s must be one of: %s" % (FIELD_TITLES[field].lower(), ", ".join(CHOICES[field])))
        if field == "forge" and value != forge:
            if not REPOSITORY_RE[value].fullmatch(entry["repository"]):
                raise UsageError("repository %s is not a %s repository (%s); change the repository first"
                                 % (entry["repository"], value, REPOSITORY_HINT[value]))
            updated.pop("api_url", None)
            updated["url"] = DEFAULT_URLS[value]
            if value == "github":
                updated["api_url"] = GITHUB_API
    elif field == "repository":
        if not REPOSITORY_RE[forge].fullmatch(value):
            raise UsageError("repository must be %s" % REPOSITORY_HINT[forge])
    elif field == "url":
        if not URL_RE.fullmatch(value):
            raise UsageError("server URL must be http(s)://host[/path]")
        value = value.rstrip("/")
        if forge == "github":
            updated["api_url"] = GITHUB_API if urlsplit(value).hostname == "github.com" else value + "/api/v3"
    elif field == "branch":
        if not nesti_plugins.REF_RE.fullmatch(value):
            raise UsageError("default branch must be a branch name (letters, digits, '.', '_', '/', '-')")
    else:
        if not os.path.isabs(value) or os.path.islink(value) or not os.path.isdir(value):
            raise UsageError("local path must be an existing directory, as an absolute path and not a symlink")
        value = env_path(os.path.normpath(value).replace("\\", "/") if WINDOWS else os.path.normpath(value))
    updated[field] = value
    return updated


def env_values(entry: Mapping[str, Any]) -> Dict[str, str]:
    """The .env keys that select *entry* (tokens and the other forge's keys are never among them)."""
    values = {"NESTI_FORGE": entry["forge"]}
    url, repository = entry["url"], entry["repository"]
    if entry["forge"] == "github":
        values.update(NESTI_GITHUB_URL=url, NESTI_GITHUB_API_URL=entry.get("api_url") or GITHUB_API,
                      NESTI_GITHUB_REPOSITORY=repository, NESTI_GITHUB_DEFAULT_BRANCH=entry["branch"])
    else:  # the clone URLs as install.sh derives them
        values.update(NESTI_GITLAB_URL=url, NESTI_GITLAB_REPOSITORY=repository,
                      NESTI_GITLAB_DEFAULT_BRANCH=entry["branch"],
                      NESTI_GITLAB_REPO_HTTPS="%s/%s.git" % (url, repository),
                      NESTI_GITLAB_REPO_SSH="git@%s:%s.git" % (urlsplit(url).hostname, repository))
    values.update(NESTI_PROJECT_PATH=entry["path"], NESTI_BACKEND=entry["backend"], NESTI_APP_MODE=entry["app_mode"],
                  NESTI_FRONTEND=entry["frontend"])
    return values


def write_env(root: str, entry: Mapping[str, Any]) -> List[str]:
    """Rewrite the .env keys whose value differs from *entry*'s in place; the keys changed."""
    path = os.path.join(root, ".env")
    current = nesti_plugins._read_env(path)
    changed = {key: value for key, value in env_values(entry).items() if current.get(key) != value}
    if changed:
        nesti_plugins._set_env(path, changed)
    return sorted(changed)


def _claims(docker: nesti_plugins.Docker, project: str) -> List[str]:
    """Issue ids of *project*'s recorded run claims; ``PluginError`` when Redis cannot be asked."""
    pattern = CLAIM_PREFIX + re.sub(r"([*?\[\]\\])", r"\\\1", project) + ":*"
    code, output = docker.runner(["docker", "exec", REDIS, "redis-cli", "--scan", "--pattern", pattern], timeout=30)
    if code:
        raise PluginError("cannot check whether the orchestrator is working on an issue of %s (%s): %s"
                          % (project, REDIS, output.strip()[-300:]))
    issues = (line.strip().rsplit(":", 1)[-1] for line in output.splitlines() if line.strip())
    return sorted(issues, key=lambda issue: (len(issue), issue))


def _refuse_busy(docker: nesti_plugins.Docker, current: Optional[str]) -> None:
    """Refuse while the orchestrator works on an issue of the *current* project."""
    busy = _claims(docker, current) if current else []
    if busy:
        raise PluginError("the orchestrator is working on %s issue %s; try again when it has finished (a killed "
                          "run is released at the orchestrator's next start)"
                          % (current, ", ".join("#" + issue for issue in busy)))


def _guard(docker: nesti_plugins.Docker, entry: Mapping[str, Any], env: Mapping[str, str], current: Optional[str],
           question: str, yes: bool) -> None:
    """Refuse a missing folder or a running issue, warn about a missing token, then confirm."""
    if not _found(entry["path"]):
        raise PluginError("the local folder %s of %s does not exist; fix it first: nesti /project set %s path <dir>"
                          % (entry["path"] or "(unset)", identity(entry), identity(entry)))
    _refuse_busy(docker, current)
    if not token_set(env, entry["forge"]):
        print("Warning: NESTI_%s_TOKEN is not set in .env; Nesti cannot reach %s until it is."
              % (entry["forge"].upper(), identity(entry)), file=sys.stderr)
    if yes:
        return
    if not sys.stdin.isatty():
        raise UsageError("%s Pass --yes to confirm without a terminal." % question)
    if input("%s [y/N] " % question).strip().lower() not in ("y", "yes"):
        raise PluginError("cancelled; nothing changed")


def _build_sandbox(root: str, docker: nesti_plugins.Docker, entry: Mapping[str, Any], current: Optional[str]) -> None:
    """Build the Rust sandbox image *entry* needs (nothing for PHP), before anything is written.

    A first build takes minutes while the orchestrator polls and other terminals work: refuses when the
    current project changed or got a claim meanwhile; the caller re-reads the registry before it writes.
    """
    if entry["backend"] != "rust":
        return
    print("Building the Rust sandbox image (the first build can take several minutes) ...", flush=True)
    code, _ = docker.runner(docker.compose() + ["--profile", "rust", "build", "nesti-sandbox-rust"],
                            cwd=root, stream=True)
    if code:
        raise PluginError("building nesti-sandbox-rust failed (exit %d); nothing changed" % code)
    if _current(root, _env(root)) != current:
        raise PluginError("the current project changed during the build; nothing changed, try again")
    _refuse_busy(docker, current)


def _recreate(root: str, docker: nesti_plugins.Docker, old: Optional[str], new: str) -> None:
    """Recreate the containers that read .env, then report a claim the old project gained meanwhile."""
    code, _ = docker.runner(docker.compose() + ["up", "-d", "--no-build", "--force-recreate"] + list(SERVICES),
                            cwd=root, stream=True)
    if code:
        raise PluginError("docker compose up failed (exit %d); .env already names %s: run 'docker compose up -d' in %s"
                          % (code, new, root))
    if old and old != new:
        try:
            late = _claims(docker, old)
        except PluginError as exc:
            late = []
            print("Warning: %s" % exc, file=sys.stderr)
        for issue in late:
            print("Warning: issue #%s of %s was claimed during the switch; switch back to %s to release it."
                  % (issue, old, old), file=sys.stderr)
    try:
        nesti_plugins._print_stale(nesti_plugins.Paths(root))
    except PluginError as exc:
        print("Warning: plugins not checked: %s" % exc, file=sys.stderr)


def _entry(registry: Dict[str, Any], project: str) -> Dict[str, Any]:
    entry = registry["projects"].get(project)
    if entry is None:
        raise UsageError("unknown project %r (nesti /project list)" % project)
    return entry


def cmd_list(root: str, as_json: bool) -> None:
    """Print every project, most recently orchestrated first."""
    rows = overview(root)
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No projects yet: set the forge and repository in .env (./install.sh).")
    for row in rows:
        print("  ".join([row["identity"]] + badges(row) + [orchestrated_text(row)]))


def cmd_show(root: str, project: str, as_json: bool) -> None:
    """Print one project's settings."""
    row = next((r for r in overview(root) if r["identity"] == project.lower()), None)
    if row is None:
        raise UsageError("unknown project %r (nesti /project list)" % project)
    print(json.dumps(row, indent=2) if as_json else details(row))


def _edited(root: str, key: str, field: str, value: str) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """The registry as it is now, *key*'s entry in it and that entry with *field* set to *value*."""
    registry = load(registry_file(root))
    entry = _entry(registry, key)
    updated = apply(entry, field, value)
    new = identity(updated)
    if new != key and new in registry["projects"]:
        raise UsageError("%s is already a project" % new)
    return registry, entry, updated


def cmd_set(root: str, docker: nesti_plugins.Docker, project: str, field: str, value: str, yes: bool) -> None:
    """Change one setting; for the current project .env too, then the guarded recreate."""
    env = _env(root)
    current = _current(root, env)
    key = project.lower()
    registry, entry, updated = _edited(root, key, field, value)
    new = identity(updated)
    if updated == entry:
        print("%s: %s unchanged." % (key, FIELD_TITLES[field].lower()))
        return
    if key == current:
        _guard(docker, updated, env, current, "Rewrite .env for %s and recreate %s?" % (new, ", ".join(SERVICES)), yes)
        _build_sandbox(root, docker, updated, current)
        registry, _, updated = _edited(root, key, field, value)  # keeps what was recorded during the build
        write_env(root, updated)
    del registry["projects"][key]
    registry["projects"][new] = updated
    save(registry_file(root), registry)
    print("%s: %s set to %s." % (new, FIELD_TITLES[field].lower(), updated[field]))
    if key == current:
        _recreate(root, docker, current, new)


def cmd_switch(root: str, docker: nesti_plugins.Docker, project: str, yes: bool) -> None:
    """Make *project* the one .env names and recreate the containers that read .env."""
    env = _env(root)
    current = _current(root, env)
    key = project.lower()
    entry = _entry(load(registry_file(root)), key)
    if key == current:
        print("%s is already the current project." % key)
        return
    _guard(docker, entry, env, current,
           "Switch Nesti to %s? This rewrites .env and recreates %s." % (key, ", ".join(SERVICES)), yes)
    _build_sandbox(root, docker, entry, current)
    built, entry = entry["backend"], _entry(load(registry_file(root)), key)  # as edited during the prompt or build
    if entry["backend"] != built:
        raise PluginError("the backend of %s changed meanwhile; nothing changed, try again" % key)
    write_env(root, entry)
    _recreate(root, docker, current, key)
    print("Nesti now works on %s." % key)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nesti /project", description="List, edit and switch Nesti's projects.")
    sub = parser.add_subparsers(dest="command", metavar="command")
    sub.add_parser("list", help="every project, most recently orchestrated first").add_argument(
        "--json", action="store_true")
    show = sub.add_parser("show", help="one project's settings")
    show.add_argument("project")
    show.add_argument("--json", action="store_true")
    edit = sub.add_parser("set", help="change one setting (the current project: .env too, then recreate)")
    edit.add_argument("project")
    edit.add_argument("field", choices=FIELDS)
    edit.add_argument("value")
    edit.add_argument("--yes", action="store_true", help="skip the confirmation")
    switch = sub.add_parser("switch", help="write the project into .env and recreate the containers that read it")
    switch.add_argument("project")
    switch.add_argument("--yes", action="store_true", help="skip the confirmation")
    return parser


def main(argv: Optional[List[str]] = None, root: Optional[str] = None, runner: Optional[nesti_plugins.Runner] = None,
         compose: Optional[List[str]] = None) -> int:
    """CLI entry: 0 ok, 1 refused or failed, 2 invalid input."""
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    if not args.command:
        parser.print_help(sys.stderr)
        return 2
    root, docker = os.path.abspath(root or nesti_plugins.default_root()), nesti_plugins.Docker(runner, compose)
    try:
        if args.command == "list":
            cmd_list(root, args.json)
        elif args.command == "show":
            cmd_show(root, args.project, args.json)
        elif args.command == "set":
            cmd_set(root, docker, args.project, args.field, args.value, args.yes)
        else:
            cmd_switch(root, docker, args.project, args.yes)
    except PluginError as exc:
        print("nesti /project: error: %s" % exc, file=sys.stderr)
        return 2 if isinstance(exc, UsageError) else 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
