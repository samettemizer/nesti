# Nesti – Plugin Guideline

This guide is for developers who build a **native Nesti plugin**: a Git
repository with a `nesti-plugin.json` at its root. Operators install it on
the Nesti host with `nesti /plugin`. Nothing here is a plan for later: each rule
below is what `scripts/nesti_plugins.py` enforces today.

The worked reference is
[pr-reviewer](https://github.com/NestiPlugins/pr-reviewer). It is a service
that reviews every pull request Nesti opens on GitHub.

---

## Table of Contents

1. [Service Plugin or Skill Package?](#service-plugin-or-skill-package)
2. [Repository Layout](#repository-layout)
3. [The Manifest](#the-manifest)
4. [Compose Requirements](#compose-requirements)
5. [Environment and Runtime Context](#environment-and-runtime-context)
6. [Events](#events)
7. [Settings](#settings)
8. [Versioning](#versioning)
9. [Operator Lifecycle and Trust](#operator-lifecycle-and-trust)
10. [Testing Locally](#testing-locally)
11. [Release Checklist](#release-checklist)

---

## Service Plugin or Skill Package?

Nesti accepts three kinds of package:

| Kind | What it is | Pick it when |
|---|---|---|
| **Plain skill package** | No manifest, only `skills/<dir>/SKILL.md` files | You only want to add text to Nesti's planning and coding prompts |
| **Native skill package** | A `nesti-plugin.json` with `skills` and no `compose` | Same, but you choose the name, phases and arguments yourself |
| **Native service plugin** | A `nesti-plugin.json` with `compose` | You need a running service: it reacts to an event, calls an API or keeps state |

Skill text goes into the prompts word for word. The skills enabled for one
phase (`plan` or `code`), across all packages, may total at most **8,000
characters**. Nesti refuses to enable a package that pushes a phase over that
limit and never truncates the text.

A plain package is named after `name` in `plugin.json`,
`.claude-plugin/plugin.json` or `package.json`, or else after its repository.
Only the skill that has the package's name is bound, to both phases.

A service never sees prompts or code from inside the pipeline. It gets only
what its manifest declares: its settings, the runtime context and the events
it subscribes to.

---

## Repository Layout

pr-reviewer looks like this:

```
nesti-plugin.json        manifest (required for a native package)
compose.yml              the services Nesti starts
.env.example             settings template, copied for the operator
scripts/prepare.py       install-time step: builds the image
scripts/configure.py     enable-time step: writes the generated prompt
service/                 Dockerfile + reviewer.py (the webhook receiver)
prompts/                 static prompt parts
test_reviewer.py         unit tests + a real Nesti lifecycle test
```

Every path in the manifest is package-relative. It may not contain `..`,
backslashes or a drive letter, and it must name an existing file inside the
package. A symlink that points outside the package rejects the whole package.

---

## The Manifest

```json
{
  "schema_version": 1,
  "name": "pr-reviewer",
  "nesti_plugin_api": 1,
  "version": "1.1.0",
  "compose": "compose.yml",
  "prepare": ["python3", "scripts/prepare.py"],
  "configure": ["python3", "scripts/configure.py"],
  "config": {
    "env_example": ".env.example",
    "required": ["GITHUB_TOKEN", "OPENROUTER_API_KEY"]
  },
  "settings": [
    {"key": "REVIEWER_MODEL", "model": "openrouter"},
    {"key": "REVIEWER_EFFORT", "choices": ["none", "minimal", "low", "medium", "high", "xhigh"]},
    {"key": "OPENROUTER_API_KEY", "secret": true},
    {"key": "GITHUB_TOKEN", "secret": true}
  ],
  "events": [
    {"name": "github.pull_request.ready", "service": "reviewer", "port": 8080, "path": "/webhook/github",
     "readiness_path": "/healthz", "secret_key": "GITHUB_WEBHOOK_SECRET"}
  ]
}
```

Any key not listed below rejects the manifest. A manifest must declare
`compose`, `skills`, or both.

| Key | Type | Rules |
|---|---|---|
| `schema_version` | int | Must be `1` |
| `nesti_plugin_api` | int | Must be `1` (the plugin API this Nesti supports) |
| `name` | string | `^[a-z0-9][a-z0-9_-]{0,47}$`; it is the package's name everywhere |
| `version` | string, optional | Stable `X.Y.Z`, no leading zeros, no pre-release suffix |
| `compose` | path, optional | The Compose file; makes the package a service |
| `prepare` | argv, optional | Needs `compose`. 1–32 non-empty strings, run without a shell. A first element containing `/` must be a file in the package |
| `configure` | argv, optional | Same rules as `prepare` |
| `config.env_example` | path, optional | Template for the operator's `.env`; each key in it is a setting |
| `config.required` | list of env names | Keys that must be non-empty before enable; env names match `^[A-Za-z_][A-Za-z0-9_]*$` |
| `settings` | list, optional | Needs `compose`; see [Settings](#settings) |
| `skills` | list, optional | See below |
| `events` | list, optional | Needs `compose`; see [Events](#events) |

`config` may contain only `env_example` and `required`.

**`settings` entries.** Declare a key here when it needs metadata. Each entry
is an object with `key` (an env name) plus at most one of:

- `choices`: a non-empty list of values;
- `secret: true`: a secret, which cannot have `choices`;
- `model: "openrouter"`: a model ID, which cannot have `choices` or `secret`.

Keys must be distinct. A value has 1–128 characters and contains no
whitespace, quotes, `#`, `$`, `\` or control characters.

**`skills` entries.**

| Field | Rules |
|---|---|
| `name` | `^[a-z0-9][a-z0-9._-]{0,63}$`, unique within the package |
| `path` | The skill's Markdown file |
| `phases` | A subset of `["plan", "code"]` without repeats. The default is `[]`, and a skill with no phase is not bound |
| `arguments` | At most 8 entries. Keys match `^[a-z][a-z0-9_]{0,31}$`; values are strings of at most 64 characters |

The operator can change the phases and arguments of each skill in
`.private/plugins/config/<name>/bindings.json` (at most 16 KiB):

```json
{"skills": {"my-skill": {"phases": ["code"], "arguments": {"tone": "strict"}}}}
```

---

## Compose Requirements

Nesti runs your Compose file as project `nesti-plugin-<name>`. The
operator's `.env` is the env file. The `NESTI_PLUGIN_*` variables (see the
next section) are in the environment. From pr-reviewer's `compose.yml`:

```yaml
services:
  reviewer:
    image: nesti-pr-reviewer:${NESTI_PLUGIN_SHA:?run through nesti /plugin enable}
    read_only: true
    volumes:
      - type: bind
        source: ${NESTI_PLUGIN_WORK_DIR:?run through nesti /plugin enable}/generated/system_prompt.md
        target: /config/system_prompt.md
        read_only: true
    networks:
      - default
      - nesti-plugins
    # No `ports:`: Nesti reaches the webhook over nesti-plugins only.

networks:
  default: {}
  nesti-plugins:
    name: nesti-plugins
    external: true
```

- **Tag the image with `NESTI_PLUGIN_SHA`** (the installed commit), so each
  revision runs its own image. Build it in `prepare`.
- **Join the external `nesti-plugins` network** if you receive events.
  Nesti creates it as an `--internal` Docker network when it is missing.
- **Publish no ports.** Published ports, Docker-socket mounts, `privileged`,
  `cap_add` and host namespaces all appear in the trust summary the operator
  approves.
- **Treat the installed sources as read-only.** Write build artifacts and
  generated files under `NESTI_PLUGIN_WORK_DIR`.
- **One container per event service.** An event's service must exist in the
  Compose file and must have exactly one container.
- A service with no events must come up. A container left `restarting`,
  `dead` or `created` fails the enable.

---

## Environment and Runtime Context

`prepare` runs at install and update time, in the package's source
directory. It gets:

| Variable | Value |
|---|---|
| `NESTI_PLUGIN_NAME` | The package name |
| `NESTI_PLUGIN_SHA` | The installed commit (full SHA) |
| `NESTI_PLUGIN_DIR` | The installed sources, `.private/plugins/packages/<name>/<sha>/` |
| `NESTI_PLUGIN_CONFIG_DIR` | `.private/plugins/config/<name>/` (`.env`, `bindings.json`; kept on remove) |
| `NESTI_PLUGIN_WORK_DIR` | `.private/plugins/work/<name>/<sha>/`, your output directory |
| `NESTI_PLUGIN_NETWORK` | `nesti-plugins` |
| `NESTI_PROJECT_PATH` | The managed project, when Nesti's `.env` sets it |
| `NESTI_FORGE` | `github` or `gitlab`, from Nesti's `.env` (unset there = `gitlab`) |
| `NESTI_REPOSITORY` | The `owner/repo` Nesti manages (`NESTI_GITHUB_REPOSITORY` or `NESTI_GITLAB_REPOSITORY`), when set |

Compose receives the same variables. At enable, `configure` and Compose
also get **`NESTI_FORGE_LOGIN`**: the login Nesti's own forge token belongs
to. Nesti asks the forge API for it on the host (GitHub `GET /user`, GitLab
`GET /api/v4/user`, 10 s timeout, no redirects). The token itself never
reaches your package. When the login cannot be resolved, Nesti prints one
warning and leaves the variable out, so refuse in `configure` (or with
`${NESTI_FORGE_LOGIN:?…}` in Compose) when you need it. Never ask the
operator for a value Nesti supplies.

`configure` runs at **every** enable, before Compose starts. It gets the same
variables, plus all values from the package's `.env` and
`NESTI_PLUGIN_CONTEXT`. That variable is the path of a temporary JSON file,
which Nesti deletes after the step:

```json
{
  "version": 1,
  "project_path": "/path/to/project",
  "skills": [
    {"package": "ponytail", "skill": "ponytail", "revision": "<full sha>", "ref": "v1.2.0",
     "arguments": {"args": "full"}, "phases": ["plan", "code"], "text": "<the skill file>"}
  ]
}
```

`skills` lists the enabled skill bindings of every **other** package, in
runtime order. pr-reviewer uses them to review a pull request by the rules
Nesti followed when it wrote the code. Nesti prints configure's output with
setting values replaced by `[redacted]`. A non-zero exit fails the enable.

When the context changes later (another package's skills, or the project
path), `nesti /plugin list` and every mutating command mark the service as
**stale** until the operator runs `nesti /plugin enable <name>` again.

---

## Events

Nesti publishes one event: **`github.pull_request.ready`**. It is sent only
on GitHub (`NESTI_FORGE=github`), right after Nesti opens the pull request for
an issue. An event entry needs exactly these fields: `name`, `service`,
`port` (1–65535), `path` and `readiness_path` (both matching
`^/[A-Za-z0-9._~/%-]*$`) and `secret_key`.

**Request.** Nesti sends `POST http://<container>:<port><path>` over
`nesti-plugins`. The body has the shape of GitHub's own `pull_request`
webhook, and every value comes from the GitHub API:

```json
{"action": "opened",
 "repository": {"full_name": "owner/repo"},
 "pull_request": {"number": 42, "state": "open", "draft": false,
                  "user": {"login": "nesti-bot", "type": "User"},
                  "author_association": "MEMBER",
                  "head": {"sha": "<head sha>"}}}
```

Headers: `Content-Type: application/json`, `X-GitHub-Event: pull_request`,
`X-GitHub-Delivery: nesti-<owner>__<repo>-<number>-<head sha>` and
`X-Hub-Signature-256: sha256=<hex>`.

**Verify the signature** before you do anything else. It is the HMAC-SHA256
of the raw body bytes, keyed with the value of your `secret_key` setting. This
is pr-reviewer's check:

```python
def verify_signature(secret: bytes, body: bytes, header: Optional[str]) -> bool:
    return hmac.compare_digest(header or "", "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest())
```

The operator never has to create the `secret_key` value: at enable, when it
is empty in the package's `.env`, Nesti writes a random one there
(64 hex characters). An existing value is kept, so the operator may rotate
it with `nesti /<name> <secret_key> -`. Nesti then copies the value into
`.private/plugins/secrets/<name>/<event>.key`, readable only by the owner,
and signs with that file. Leave it out of `.env.example` and
`config.required`; read it in Compose as `${<secret_key>:?…}`.

**Readiness.** After Compose starts, Nesti sends `GET <readiness_path>`
from a throwaway container on `nesti-plugins` until it answers 2xx. It waits
at most 120 s. Nesti publishes the subscription only after that, so it never
calls a service that is not ready.

**Reply.** Answer 2xx with a JSON **object** within **10 s**. Nesti does not
follow redirects and does not retry. Any other status, a non-JSON body or a
non-object counts as a failed delivery. Queue slow work and answer at once:
pr-reviewer replies `202 {"delivery": …, "state": "queued"}`. Nesti logs the
reply. On failure it logs an error and sends a Telegram alert. A delivery
never changes the pull request, the issue or Nesti's run. Nesti's GitHub token
never reaches your service: bring your own token as a setting.

---

## Settings

Settings are keys in the operator's `.private/plugins/config/<name>/.env`.
Every key of `config.required`, `env_example` and that `.env` is a
setting, in that order after the declared `settings`; `NESTI_*` keys are
Nesti's and never listed. An undeclared key is a secret when it is an
event's `secret_key` or its name has a `KEY`, `SECRET`, `TOKEN`, `PASSWORD`,
`PASSWD` or `CREDENTIAL(S)` part (`API_KEY`, `DB_PASSWORD`).

On a terminal where the host menu is available, install opens the menu on
the new plugin, with one row per setting plus Enable. Elsewhere it prints the
`.env` path, the required keys and every setting. The operator manages the
settings like this:

```bash
nesti /pr-reviewer settings                 # show keys and safe current values
nesti /pr-reviewer REVIEWER_EFFORT medium   # set one (must be a listed choice)
nesti /pr-reviewer REVIEWER_MODEL deepseek/deepseek-v4-pro
nesti /pr-reviewer OPENROUTER_API_KEY -     # a secret: hidden prompt, or read from stdin
```

`nesti /plugin settings <name> [<KEY>] [<value>]` does the same. A package
with exactly one setting takes `nesti /<name> <value>`, without the key. The
host menu (plain `nesti` on a terminal) offers the same flow.

- A **secret** is accepted only as `-`, so it never reaches the command line
  or the shell history. Nesti shows it only as `set (secret)` or `not set
  (secret)`.
- A **`model: "openrouter"`** setting must be an ID from Nesti's OpenRouter
  catalog. Nesti reads the catalog through `nesti-orchestrator`, so the
  orchestrator must be running. The operator can list the IDs with
  `nesti /provider models openrouter`.
- Changing a setting of an enabled plugin re-enables it, so `configure` runs
  again and the services restart on the new value.

---

## Versioning

Release each version in two places:

1. `"version": "X.Y.Z"` in `nesti-plugin.json`;
2. an annotated tag `vX.Y.Z` on **the same commit**:

```bash
git tag -a v1.1.0 -m "v1.1.0" && git push origin v1.1.0
```

At install and update, Nesti records the version from the manifest. Without
one, it takes the newest `vX.Y.Z` tag that is an ancestor of the installed
commit. Without either, the version is unknown.

`nesti /plugin outdated` runs a timed, non-interactive `git ls-remote` on
each package's repository:

- **The repository has `vX.Y.Z` tags:** an update is the highest tag above
  the recorded version. If the version is unknown, the highest tag counts as
  an update when it points to a different commit. The suggested command is
  `nesti /plugin update <name> --ref vX.Y.Z`.
- **The repository has no such tags:** any default-branch HEAD other than the
  installed commit is an update.

Exit codes: `0` everything is up to date, `3` updates are available, `1` a
check failed. The menu marks outdated plugins from the same check. Nesti
never upgrades anything by itself; the operator always starts an upgrade.

---

## Operator Lifecycle and Trust

```bash
nesti /plugin install <repo-url> [--ref <tag|commit>] [--trust]
nesti /plugin enable <name>
nesti /plugin disable <name>
nesti /plugin update <name> [--ref <tag|commit>] [--trust]
nesti /plugin remove <name>        # keeps settings and Docker volumes
nesti /plugin list
nesti /plugin outdated
nesti /plugin settings <name> [<KEY>] [<value>]
```

Without `--ref`, install pins the default branch HEAD to its full SHA. The
source is fetched with the operator's own Git credentials.

For a service, install and update first print a **trust summary**:
repository, revision, `prepare` and `configure`, and for each Compose service
its image or build, mounts, networks, published ports and risky flags. The
summary ends with *"trusting it is not a sandbox"*. The operator answers
`y`, or passes `--trust` when there is no terminal. Only then does `prepare`
run. Nesti enables only the trusted revision.

After a successful install on a terminal (with Textual in `./.venv`), the
host menu opens on the plugin's screen; otherwise install prints the settings
file, required keys and every setting.

Enable generates any empty event `secret_key`, checks `config.required`,
resolves `NESTI_FORGE_LOGIN`, runs `configure`, starts Compose, waits for
readiness and then publishes the skills and subscriptions. A failed enable
stops the project's containers.

---

## Testing Locally

Unit-test `prepare`, `configure` and the service as plain Python. Then test
the package against Nesti's real host CLI. pr-reviewer's `NestiLifecycle`
test imports `scripts/nesti_plugins.py` from a Nesti checkout named by
`NESTI_CHECKOUT`:

```python
class NestiLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(os.environ["NESTI_CHECKOUT"], "scripts"))
        import nesti_plugins
        cls.np = nesti_plugins

    def test_manifest_passes_nestis_validation(self):
        info = self.np.inspect_package(str(ROOT), str(ROOT))
        self.assertEqual((info["name"], info["kind"]), ("pr-reviewer", "service"))
```

Its second test copies the package into a temporary Git repository and runs
`nesti_plugins.main(["install", repo, "--ref", sha, "--trust"], root=tmp_nesti_root)`.
It asserts that install starts no container, and that `enable` without
settings fails with `missing settings` and leaves the package disabled.
Running `main()` against a throwaway `root` never touches the operator's real
plugins.

```bash
NESTI_CHECKOUT=~/nesti python3 -m unittest test_reviewer
```

---

## Release Checklist

- [ ] `nesti-plugin.json` passes `inspect_package` (the lifecycle test).
- [ ] `version` is bumped, and an annotated `vX.Y.Z` tag on the same commit
      is pushed.
- [ ] The image is tagged `${NESTI_PLUGIN_SHA}`; Compose publishes no
      `ports:` and writes only to `NESTI_PLUGIN_WORK_DIR`.
- [ ] Every required key is listed in `config.required` and
      documented in `.env.example`; values Nesti supplies (`NESTI_*`,
      event `secret_key`) are not asked from the operator.
- [ ] The event receiver verifies `X-Hub-Signature-256`, answers
      `readiness_path` with 2xx, and replies with a JSON object within 10 s.
- [ ] Each skill's phases fit Nesti's 8,000-character limit per phase,
      counted together with the other enabled packages.
- [ ] A fresh `nesti /plugin install <url> --ref vX.Y.Z`, then `enable`,
      works on a clean host.
