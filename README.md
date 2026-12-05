<p align="center">
  <img src="./assets/logo.svg" alt="Nesti — a confident cow with a tiny carton of milk" width="760" />
</p>

<p align="center">
  <em>For those who keep a cow in the next room for just one carton of milk.</em>
</p>

---



Nesti turns opted-in GitLab or GitHub issues into Laravel 13 + PrimeVue 5
Merge Requests or Pull Requests.
It plans and generates code through an LLM cascade, then runs the applicable
PHPUnit, OpenAPI, Vitest and Playwright gates in ephemeral Docker sandboxes.

---

## How it works

```mermaid
flowchart LR
    A[Claim issue] --> B[Bootstrap, skills and plan]
    B --> C[Generate code]
    C --> D[Test gates]
    D -->|Pass| E[Commit, push and open MR/PR]
    D -->|Retry| C
```

Provider order: Consumer Subscriptions → OpenRouter (or other platform gateway APIs).

Paid APIs require explicit configuration. See [provider setup](#platform-gateway-apis).

Note: The local LLM tiers are disabled by default because they require dedicated strong GPU/hardware.

Test gates run in order: **PHPUnit → OpenAPI → Vitest → Playwright**.
Changed files, not the declared issue scope, determine which gates run:

- Backend folder only: PHPUnit, plus OpenAPI when the API surface changes.
- SPA folder only: Vitest and Playwright.
- Both folders: backend and frontend gates; OpenAPI still depends on API changes.
- Neither folder: PHPUnit.

Redis preserves each issue's conversation and failure output. Failed gates
escalate the coder, with up to `MAX_CODE_RETRIES` extra attempts. Retries remove
stale new files and restore previously edited committed files from `HEAD`.

### Documentation files

Name `README.md`, `CHANGELOG.md` or a `docs/` file in the issue if it should
change; otherwise Nesti leaves it untouched.

---

<p>
  <a href="https://www.youtube.com/watch?v=ua7AfRvcorw">
    <img src="./assets/remotion-video-challenge.png" alt="Nesti Remotion video challenge — watch on YouTube" width="512" />
  </a>
</p>

Use Nesti on its own, or pair it with the [nestiworks](https://github.com/samettemizer/nestiworks/tree/main/laravel) plugin to take on escalated tasks.

---

## Issue Intake (GitLab or GitHub Issues)

Write the issue in English and add the opt-in label (`GITLAB_ISSUE_LABEL`, or
`NESTI_GITHUB_ISSUE_LABEL` on GitHub; default `nesti`).
See [ISSUE_GUIDELINE.md](ISSUE_GUIDELINE.md) for short examples and detailed
request guidance. Issue numbers are project-scoped IIDs, such as `#7`.

| State | Condition |
|-------|-----------|
| Pending | Open, opted in, no control label, no failed-run marker |
| In progress | `<label>::in-progress` |
| Paused | `<label>::pause` |
| Done | Closed |

Nesti verifies label changes by reading the issue back; a rejected claim
stops before cloning. Success removes the lock and posts the MR/PR URL
(`Closes #<iid>`); exhausted retries remove the lock and post the failure.
Human closures, opt-outs and manual pauses are not reversed.

---

## Laravel 13 + PrimeVue 5 Role

Nesti works on projects whose frontend is a separate SPA and whose Laravel backend serves only an API. It does not develop websites whose frontend lives inside the Laravel application: a Vite build with the Vue, React or Svelte plugin, Inertia, Livewire, or Blade pages returned by the web routes or controllers (the skeleton's `welcome` page and views used for mail, notifications or PDFs do not count). Nesti never scaffolds such a project. For one, it keeps polling, but each issue it picks up gets this comment and is paused:

> Nesti does not develop this project: its Laravel application renders its own frontend (&lt;reason&gt;). Nesti works only on an API-only Laravel backend, optionally with a separate PrimeVue SPA.

Database work uses new reversible Schema-builder migrations and Faker-backed
factories/seeders. Existing migrations are never edited, renamed or deleted;
raw DDL, destructive reset commands and table truncation are forbidden.

### App mode: API only or API + SPA

`install.sh` asks what Nesti is for and stores the answer as `NESTI_APP_MODE`
(empty = `spa`):

| Mode | Frontend |
|------|----------|
| `api` — Laravel API only | Nesti never adds or changes an SPA; an SPA already in the repository is ignored (no SPA tests). An issue that also asks for a user interface gets only its backend part, and the MR/PR and the closing comment say so. An issue that asks only for frontend work is commented on and paused. |
| `spa` — Laravel API + PrimeVue SPA (default) | An existing Vue SPA is used as it is. Without one, Nesti adds the Sakai PrimeVue starter kit (`frontend/`, or `.frontend/` beside a root Laravel app) on the next issue, whatever it asks for. If that folder exists but is not a Vue SPA (React, for example), Nesti leaves it alone and works on the backend only, with the same comments as `api` mode. |

### Bootstrap node

Before planning, Nesti checks the target repository:

| Repository state | Mode | Behaviour |
|------------------|------|-----------|
| No `artisan`, no `composer.json` | **scaffold** | Asks first (see below), then scaffolds the chosen API-only Laravel skeleton in `webservice/`: Sanctum, Scramble and spatie/laravel-permission with seeded roles and users, `GET /` answering JSON and no Blade/CSS/JS under `resources/`; the starter SPA in `spa` mode |
| `artisan` present | **top-up** | Backend: only a missing `tests/Feature/OpenApiDocumentationTest.php`. SPA: only the missing `vitest.config.js`, `vitest.setup.js`, `playwright.config.js` + missing `package.json` keys; an unmodified earlier Nesti `vitest.config.js` is upgraded in place |
| `composer.json` without `artisan` | **refused** | Returns `success=False` — scaffolding over a foreign PHP app would destroy it |

#### Empty repository: which API skeleton?

When the target repository is empty, Nesti does not scaffold right away. It
comments on the issue — *"Your project's git repository target appears to be
empty. Please add your code if you have any. If you are starting from scratch,
which of these would you like for the API?"* — and pauses the issue:

1. `Laravel - default blank project` — the standard Laravel layout (`app/Models`, `app/Http/…`).
2. `Laravel - domain focused blank project` — the same, plus
   [stemizer/laravel-domain-repositories](https://github.com/samettemizer/laravel-domain-repositories):
   code lives in `app/Domains/{Domain}/`, `User` is `App\Domains\User\Models\User`, and each
   domain's `RepositoryContract/{Domain}Repository` is bound to its `Repository/{Domain}Eloquent`
   automatically. Nesti then writes new features in that convention.

Reply with the name or the number of exactly one option. Nesti resumes the
issue at its next poll and scaffolds the chosen skeleton; a reply that names
no option or both gets the question again. If you already have code, push it
to the repository instead — Nesti then works on it as an existing project.

---

## OpenAPI Layer

[Scramble](https://scramble.dedoc.co/) exports `openapi.json`, which is
committed with the change. Nesti compares it with `php artisan route:list
--json` and fails if any `/api` route is missing. `scramble:analyze` is advisory.

This gate runs for changes to `routes/api.php`, `app/Http/Controllers`,
`app/Http/Resources` or `app/Http/Requests`, not pure Vue or migration changes.

---

## Vendored Skill Corpus

[`skills/`](skills/) contains offline PrimeVue 5, Laravel 13 and engineering
practice docs. `skill_catalog.py` selects them by issue wording and aliases;
**no skill URL is needed for bundled documentation**. URLs in the issue are
fetched separately for additional context.

Regenerate `primevue/`, `laravel/` and `registry.json` with
`scripts/fetch_skills.py`; do not hand-edit them. Only `skills/practices/` is
hand-maintained, with provenance and licences included. After editing a practice:

```bash
python scripts/fetch_skills.py --only practices
```

Deploy the updated corpus and restart to index it before polling.

---

## Hierarchical Vector Memory

Semantic retrieval supplements the keyword catalog with:

- **Qdrant:** relevant passages from the bundled documentation.
- **Redis 8:** past solution plans and failed-attempt context; episodes are
  deleted when their issue finishes.

Document retrieval has two stages:

- **BGE + FastEmbed** (`BAAI/bge-small-en-v1.5`, 384 dimensions) embeds
  documents and queries on the CPU; Qdrant finds candidate passages.
- **Ettin + PyTorch** (`cross-encoder/ettin-reranker-150m-v1`) scores
  query–passage pairs in that small candidate pool to select more relevant
  passages. It reranks retrieval results rather than replacing the embedder.

Runtime memory failures degrade to no results. Disable retrieval with
`NESTI_MEMORY_ENABLED=false`.

Startup indexes changed documents before polling; indexing failure stops
startup. Changing the embedding model requires
`python scripts/index_skills.py --recreate` and matching vector dimensions.

---

## Frontend Testing

| Layer | Sandbox image | Runtime |
|-------|---------------|---------|
| PHPUnit | `nesti-sandbox-php` | PHP 8.4 + Composer |
| Vitest + Vue Test Utils | `nesti-sandbox-node` | Node 22 |
| Playwright | `nesti-sandbox-e2e` | Playwright 1.50.0 + Node 22 (no PHP) |

Keep `@playwright/test` pinned exactly to the E2E image version.
Exclude `e2e/**` from Vitest so it does not collect Playwright specs.

`vitest.setup.js` polyfills `matchMedia` and `ResizeObserver`, which PrimeVue
needs under jsdom.

Playwright builds the SPA and serves it with `vite preview`; the Laravel API is
not running. Specs sign in and stub every API request through
`e2e/support/session.(js|ts)` (`signIn`, `stubApi`); an unstubbed request gets
a logged 404.


---

## Architecture

| Area | Entry points |
|------|--------------|
| Orchestration | `main.py`, `task_engine.py`, `graph/` (LangGraph) |
| Providers and prompts | `llm_client.py`, `prompt_builder.py`, `issue_scope.py` |
| Forge | `forge.py`, `gitlab_issues_client.py`, `gitlab_client.py`, `github_issues_client.py`, `github_client.py`, `git_auth.py` |
| Sandboxes | `docker_runner.py`, `frontend_runner.py` |
| Context and memory | `skill_catalog.py`, `skill_loader.py`, `conversation_store.py`, `vector_store.py`, `semantic_cache.py` |
| Interactive tools | `mcp_server/` (FastMCP), `scripts/oauth.py` (`nesti` CLI) |
| Usage statistics | `stats/` (`nesti /stats` → live page `http://127.0.0.1:8790`) |

[`docker-compose.yml`](docker-compose.yml) runs the orchestrator, MCP server,
the `nesti-stats` page server, Redis and Qdrant; sandbox containers are created per test run and removed
afterwards. Dependencies and image versions live in
[`requirements.txt`](requirements.txt) and the Dockerfiles.

---

## Installation

### install.sh

The setup wizard checks the prerequisites (docker, git, curl, Python 3, Docker
Compose), asks for the forge (`NESTI_FORGE`: `gitlab`, the default, or
`github`), writes `.env` from prompts, asks what Nesti is for (`1` = Laravel
API only, `2` = Laravel API + PrimeVue SPA → `NESTI_APP_MODE`), verifies forge
access, creates the opt-in labels if missing, clones the project checkout when
absent, builds and starts the containers, waits for readiness, offers consumer
provider logins, installs the `nesti` launcher to `~/.local/bin` and optionally
runs the preflight:
```bash
./install.sh            # interactive
```

### GitHub

Set `NESTI_FORGE=github` (install.sh asks) and configure the
`NESTI_GITHUB_*` block of `.env.example`:

- Run Nesti as a **dedicated bot account**, never a maintainer's personal
  account: with a personal token your own replies count as Nesti's notes.
  install.sh shows the token owner and asks for confirmation.
- Token: a fine-grained PAT restricted to the one repository with Contents
  RW, Issues RW, Pull requests RW and Metadata R. Variables RW is optional and
  enables the poll heartbeat that detects a second poller; without it that
  check is skipped and a warning is logged on every poll.
- Adding the opt-in label needs triage permission. install.sh creates
  `<label>`, `<label>::in-progress` and `<label>::pause` when missing.
- Only issues authored by repository owners, members or collaborators are
  picked up ([ISSUE_GUIDELINE.md](ISSUE_GUIDELINE.md#on-github)). The issue
  closes when the Pull Request opens.
- Rollback: set `NESTI_FORGE=gitlab` and recreate the containers.

---

## Updating

```bash
nesti update --check   # installed vs latest release; exit 0 up to date, 3 update available, 1 error
nesti update           # fast-forward to the latest release, rebuild, restart, refresh .venv
```
`nesti update` refuses, changing nothing, when tracked files have
uncommitted changes, HEAD is detached, or your branch has commits that are not
in the release. `.private/`, `state/` (apart from its update-check cache),
`logs/` and untracked files are never touched; `.env` only by a one-time
migration: the ChatGPT subscription is now called `chatgpt`, so `nesti update`
renames `chatgpt-plus` in `NESTI_CONSUMER_PRIORITY` and moves its stored login.
On a terminal, `nesti` shows a notice when a newer release is out (checked at
most once a day, in the background); set `NESTI_NO_UPDATE_CHECK=1` to turn it off.
---

## MCP Server

`nesti-mcp` exposes the shared issue, forge, sandbox, skill, memory, quota and usage statistics
tools over stdio. It runs alongside the orchestrator and makes no LLM calls.

Connect Claude Code:

```bash
claude mcp add nesti -- nesti mcp
```

For VS Code, use [`.vscode/mcp.json.example`](.vscode/mcp.json.example).
Other MCP clients run `nesti mcp` from the project's git checkout, or `nesti mcp <checkout>`:
each connection acts on the GitLab project or GitHub repository of that checkout's `origin` remote.

---

## Statistics

`nesti /stats` prints the local page URL; the `nesti-stats` service serves it.

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/stats-providers.webp" width="100%" alt="Nesti Providers page with All selected, showing recorded provider and model usage and API-equivalent cost estimates" />
      <br /><sub><b>Providers</b> — recorded provider and model usage, all retained activity</sub>
    </td>
    <td width="50%" valign="top">
      <img src="assets/stats-traces.webp" width="100%" alt="Nesti Traces page with a real issue run expanded to show its model and tool timeline, duration and estimated cost" />
      <br /><sub><b>Traces</b> — issue-run timeline, duration and estimated cost</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/stats-models.webp" width="100%" alt="Nesti Models page showing per-model requests, token usage and response speed" />
      <br /><sub><b>Models</b> — which models did the work and how fast they answered.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="assets/stats-costs.webp" width="100%" alt="Nesti Costs page showing API-equivalent cost estimates per model and provider" />
      <br /><sub><b>Costs</b> — usage priced at public API rates.</sub>
    </td>
  </tr>
</table>

*Illustrative live snapshot; totals vary. Costs are API-equivalent estimates, not
subscription bills, and an unpriced model is not proof of zero cost.*

## Consumer Subscriptions & Quota

Supported providers: `openrouter`, `claude`, `antigravity`, `chatgpt`

On test failures, Nesti checks quota and sends low-capacity Telegram warnings
when configured.


<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/usage.svg" width="100%" alt="Nesti interactive" />
    </td>
    <td width="50%" valign="top">
      <img src="assets/menu.svg" width="100%" alt="Nesti usage CLI showing Claude and Antigravity quota bars, remaining percentages and reset countdowns" />
    </td>
  </tr>
  <tr>
    <td colspan="2">
      <img src="assets/filter-models.svg" width="75%" alt="OpenRouter models" />
    </td>
  </tr>
</table>

---

## Plugins

Run `nesti /plugin` on the host: install a plugin, then enable it.

- Without `--ref`, installation snapshots the current default branch; `--ref`
  pins a tag or commit. Updates are manual: `nesti /plugin update <name> --ref <tag-or-commit>`.
- Service plugins run code with your Docker privileges. Trust only known sources.

Example, [Ponytail](https://github.com/DietrichGebert/ponytail) (fresh
installs do not include it, and it uses its own default level until you set one):

Choose **one** of these alternative installs (the last pins an explicit commit;
you can also pass a tag):

```text
nesti /plugin install https://github.com/DietrichGebert/ponytail.git
nesti /plugin install DietrichGebert/ponytail
nesti /plugin install https://github.com/DietrichGebert/ponytail.git --ref 96608e078b2d5ea607c5c3b8b5a54d1c1fba6846
```

Then enable the installed snapshot:

```text
nesti /plugin enable ponytail
```

To pick `lite`, `full`, `ultra` or `off`, run `nesti /ponytail ultra` (and
`nesti /ponytail settings` to see the current level).

---

## Configuration

Use [`.env.example`](.env.example) as the configuration reference:

- Required: `GITLAB_URL`, `GITLAB_TOKEN`, `GITLAB_PROJECT_PATH` (with
  `NESTI_FORGE=github`: `NESTI_GITHUB_REPOSITORY`, `NESTI_GITHUB_TOKEN`) and
  at least one usable LLM provider.
- `NESTI_CONSUMER_PRIORITY` orders subscriptions.
- Paid APIs require both their `*_API_ENABLED=true` flag and API key.
  A disabled flag prevents billing even when a key is present; Anthropic's
  API flag does not disable the Claude consumer subscription.
- Retry, sandbox timeout, memory, model and optional Telegram settings are
  listed in `.env.example`. Recreate containers after editing `.env`;
  existing processes do not reload it.

---

## Verification

**Offline smoke tests** (no Docker, no network):
```bash
python tests/test_graph_smoke.py
python tests/test_plugins.py  # host plugin CLI with local Git repos and a stubbed Docker runner
python tests/test_update.py   # nesti update and its notice with local Git repos, a mocked API and Docker
```

**Live integration tests** (needs Docker + network):
```bash
python test_live_laravel.py
```

---

## License

MIT
