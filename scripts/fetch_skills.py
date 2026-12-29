"""Fetch and vendor the PrimeVue + Mantine + Laravel + Laravel for Rust skill corpus into ``skills/``.

Produces (paths relative to the output directory, default ``skills/``)::

    primevue/<slug>.md          one markdown file per PrimeVue component
    primevue/pages/<slug>.md    the official PrimeVue guide pages
    mantine/<slug>.md           one markdown file per Mantine component (Props table moved up)
    mantine/pages/<slug>.md     the Mantine package, guide, theming and styles pages
    laravel/<topic>.md          one markdown file per Laravel documentation topic
    laravel-rust/<topic>.md     one markdown file per Laravel for Rust documentation topic
    laravel-rust/skills/<name>.md  the Laravel for Rust skeleton's official agent skills
    registry.json               machine-readable index consumed by ``skill_catalog.py``

and indexes, without ever writing them, the hand-maintained
``practices/<slug>.md`` and ``practices/react-mantine/<slug>.md`` documents.

The corpus is tracked in git (never ``.gitignore``d). Run once and commit::

    python scripts/fetch_skills.py [--out skills] [--laravel-branch 13.x]
                                   [--only primevue|mantine|laravel|laravel-rust|practices]

All corpora but ``practices`` come over the network. ``practices``
(and the Mantine pattern/practice rows) are re-scanned from ``skills/practices/``
on every run, so the registry is rewritten whole without ever dropping a
section; ``--only practices`` is the offline refresh after a practice document
was edited.

Mantine vendors the ``core-``, ``form-`` and ``dates-`` component docs plus
``x-notifications`` and ``x-modals``. The ``hooks-*`` docs are skipped on
purpose: they are generic React utilities rather than UI (component docs
already import the hooks they need, e.g. ``core-modal`` uses
``useDisclosure``); their plain-English aliases ("use toggle", "click
outside", "media query") would take the few component slots away from real
components; and about 80 more docs would fill the vector index with
low-value chunks. Charts, schedule, code-highlight, the other ``x-*``
extras and the rest of ``styles-``/``q-``/``changelog-`` are skipped as well:
none is a starter dependency.

Only the standard library and ``requests`` are used — no new dependency.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import backend_preset  # noqa: E402  (repo root on sys.path above)
import skill_concepts  # noqa: E402

logger = logging.getLogger(__name__)

# ── Polite fetching ──────────────────────────────────────────────────────────
_USER_AGENT = "nesti-skill-fetcher/1.0"
HEADERS = {"User-Agent": _USER_AGENT}
REQUEST_TIMEOUT = 30
REQUEST_DELAY = 0.05
_RETRY_BACKOFF = 0.5
_MIN_SLUGS = 85
_MIN_COMPONENT_BYTES = 200
_FALLBACK_LARAVEL_BRANCH = "12.x"

# ── PrimeVue ─────────────────────────────────────────────────────────────────
_PRIMEVUE_VERSION = "5.0.1"
PRIMEVUE_INDEX_URL = "https://primevue.dev/components/"
PRIMEVUE_COMPONENT_PATTERN = "https://primevue.dev/llms/components/{slug}.md"
PRIMEVUE_PAGE_PATTERN = "https://primevue.dev/llms/pages/{slug}.md"
# Official guide pages, in fetch order. A slug may contain a ``/``
# (``theming/styled``); the parent directory is created on demand.
PRIMEVUE_PAGES = [
    "installation",
    "vite",
    "configuration",
    "plugin",
    "autoimport",
    "passthrough",
    "theming/styled",
    "theming/unstyled",
    "tailwind",
    "icons",
    "customicons",
    "guides/accessibility",
    "guides/animations",
    "guides/rtl",
    "migration/v5",
]
# Documented but absent from the components index — appended after discovery.
_EXTRA_SLUGS = ["chart"]

# PrimeVue 3/4 names developers still type in issues -> current v5 slug, plus
# every component v5 deprecated (pages/migration/v5.md, "Deprecations") ->
# its replacement. The deprecated docs are deliberately never vendored: the
# components index omits them and the coder must not learn a doomed API.
# Empty lists are dropped, so they contribute nothing.
EXTRA_ALIASES = {
    "organizationchart": ["orgchart", "org chart"],
    "select": ["dropdown", "multiselect", "multi select"],
    "drawer": ["sidebar panel"],
    "toast": ["notification"],
    "datepicker": ["calendar"],
    "inputpassword": ["password field"],
    "toggleswitch": [],
    "gallery": ["galleria"],
    "inputcolor": ["colorpicker", "color picker"],
    "compare": ["imagecompare", "image compare"],
    "scrollarea": ["scrollpanel", "scroll panel"],
    "mask": ["inputmask", "input mask"],
    "menu": ["panelmenu", "panel menu"],
}

# ── Mantine ──────────────────────────────────────────────────────────────────
_MANTINE_VERSION = "9.9.0"
MANTINE_INDEX_URL = "https://mantine.dev/llms.txt"
MANTINE_DOC_PATTERN = "https://mantine.dev/llms/{slug}.md"
_MANTINE_COMPONENT_PREFIXES = ("core-", "form-", "dates-")
_MANTINE_EXTRA_SLUGS = ("x-notifications", "x-modals")
_MANTINE_MIN_SLUGS = 150
# The head (preamble, optional Usage, Props block) must survive
# ``skill_catalog._load_document``'s cut at the last "\n## " before 7,000 chars.
_MANTINE_HEAD_CAP = 6_500
_MANTINE_LEAD_MAX = 3_000
# Plain-English words, not component requests: "List the tasks…" must not pick core-list.
_MANTINE_ALIAS_STOPWORDS = {"get started", "getting started", "recipes", "package", "list"}
_MANTINE_OVERFLOW = "More props (full table at the end of this document): "
# Package, guide, theming and styles pages, in fetch order; vendored verbatim.
MANTINE_PAGES = [
    "core-package",
    "form-package",
    "dates-getting-started",
    "guides-vite",
    "guides-vitest",
    "guides-react-router",
    "guides-typescript",
    "guides-controlled-vs-uncontrolled",
    "guides-icons",
    "guides-8x-to-9x",
    "theming-mantine-provider",
    "theming-theme-object",
    "theming-colors",
    "theming-color-schemes",
    "theming-default-props",
    "theming-typography",
    "styles-styles-api",
    "styles-css-modules",
    "styles-style-props",
    "styles-responsive",
    "styles-postcss-preset",
    "q-portals-testing",
    "q-combobox-testing",
]

# ── Laravel ──────────────────────────────────────────────────────────────────
LARAVEL_SOURCE_PATTERN = "https://raw.githubusercontent.com/laravel/docs/{branch}/{topic}.md"
# Ordered ``(topic, triggers)``. The triggers are the entire selection mechanism
# for backend docs in ``skill_catalog.py`` and must stay exactly as written.
LARAVEL_TOPICS = [
    ("migrations", ["migration", "migrate", "schema", "column", "new table", "index", "foreign key"]),
    ("seeding", ["seed", "seeder", "sample data", "demo data"]),
    ("eloquent-factories", ["factory", "faker", "fake data", "test data"]),
    ("eloquent", ["model", "eloquent", "soft delete", "casts", "query scope"]),
    ("eloquent-relationships", ["relationship", "hasmany", "belongsto", "belongstomany", "hasone", "pivot"]),
    ("eloquent-resources", ["api resource", "jsonresource", "resource collection", "transform response"]),
    ("eloquent-mutators", ["accessor", "mutator", "attribute cast", "appends"]),
    ("validation", ["validate", "validation", "rules", "formrequest", "form request"]),
    ("controllers", ["controller", "crud", "resource controller"]),
    ("routing", ["route", "endpoint", "api route", "route model binding"]),
    ("requests", ["request input", "query parameter", "uploaded file"]),
    ("responses", ["response", "json response", "status code", "redirect"]),
    ("middleware", ["middleware", "throttle", "rate limit"]),
    ("authentication", ["login", "authenticate", "auth guard", "session auth"]),
    ("authorization", ["policy", "gate", "permission", "authorize", "role"]),
    ("sanctum", ["sanctum", "api token", "bearer token", "spa authentication"]),
    ("testing", ["phpunit", "pest", "test suite", "assertion"]),
    ("database-testing", ["refreshdatabase", "database test", "assertdatabasehas"]),
    ("http-tests", ["getjson", "postjson", "feature test", "http test"]),
    ("artisan", ["artisan", "console command", "scheduler"]),
    ("vite", ["vite", "asset bundle", "compile assets"]),
    ("structure", ["directory structure", "where to put"]),
    ("blade", ["blade", "view template", "layout"]),
    ("database", ["sqlite", "mysql", "transaction", "connection"]),
    # ── Appended after the original 24 ───────────────────────────────────────
    # The rest of the official Laravel documentation a Nesti issue can
    # plausibly need. Position matters only for ties, and a tie always goes to
    # the older topic above, so appending can never demote a proven selection.
    ("queries", ["query builder", "db::table", "join", "subquery", "where clause", "aggregate"]),
    ("pagination", ["paginate", "pagination", "per page", "page size", "cursor paginator"]),
    ("eloquent-collections", ["eloquent collection", "lazy collection", "collection of models"]),
    ("eloquent-serialization", ["serialization", "toarray", "tojson", "hidden attribute", "visible attribute"]),
    ("collections", ["collection pipeline", "higher order message", "collect helper", "map filter reduce"]),
    ("errors", ["error handling", "exception handler", "custom exception", "report exception", "render exception"]),
    ("filesystem", ["file storage", "storage disk", "store uploaded file", "public disk", "s3"]),
    ("cache", ["cache", "cache store", "remember forever", "cache tag"]),
    ("queues", ["queue", "queued job", "dispatch job", "failed job", "job batch"]),
    ("events", ["event listener", "event dispatch", "model observer", "event subscriber"]),
    ("notifications", ["notification", "notifiable", "mail notification", "database notification"]),
    ("mail", ["mailable", "send email", "markdown mail", "mail template"]),
    ("localization", ["localization", "translation", "locale", "language file", "i18n"]),
    ("session", ["session data", "flash message", "session driver"]),
    ("csrf", ["csrf", "xsrf", "csrf token"]),
    ("passwords", ["password reset", "forgot password", "reset link"]),
    ("verification", ["email verification", "verify email", "mustverifyemail"]),
    ("hashing", ["hashing", "bcrypt", "argon2", "hash password"]),
    ("encryption", ["encryption", "encrypt", "decrypt", "encrypted cast"]),
    ("rate-limiting", ["rate limiter", "ratelimiter", "too many requests", "throttle requests"]),
    ("http-client", ["http client", "external api", "outbound request", "guzzle", "http::fake"]),
    ("scheduling", ["task scheduling", "cron", "scheduled task", "recurring job"]),
    ("container", ["service container", "dependency injection", "bind interface", "singleton"]),
    ("providers", ["service provider", "register binding", "boot method"]),
    ("facades", ["facade", "real-time facade"]),
    ("contracts", ["laravel contract", "contract interface"]),
    ("configuration", ["configuration file", "config value", "environment variable", "app config"]),
    ("views", ["view composer", "render view", "share view data"]),
    ("frontend", ["inertia", "livewire", "single page application", "vue integration"]),
    ("strings", ["string helper", "str::", "slug helper", "pluralize"]),
    ("helpers", ["helper function", "arr::", "data_get", "value helper"]),
    ("mocking", ["mocking", "mock", "spy", "bus::fake", "queue::fake", "event::fake"]),
    ("console-tests", ["console test", "expectsquestion", "artisan test", "command test"]),
    ("urls", ["url generation", "signed url", "named route url", "asset url"]),
    ("broadcasting", ["broadcasting", "websocket", "laravel echo", "real-time update", "pusher"]),
    ("redis", ["redis"]),
    ("logging", ["logging", "log channel", "log::", "monolog"]),
    ("scout", ["laravel scout", "full-text search", "searchable model", "meilisearch", "algolia"]),
    ("socialite", ["socialite", "oauth login", "social login", "google login"]),
    ("images", ["image manipulation", "resize image", "thumbnail", "image upload"]),
    ("precognition", ["precognition", "live validation"]),
    ("ai-sdk", ["laravel ai", "ai sdk", "embedding", "vector store", "reranking", "llm agent"]),
]

# ── Laravel for Rust ─────────────────────────────────────────────────────────
LARAVEL_RUST_VERSION = "v" + backend_preset.RUST_RELEASE
LARAVEL_RUST_SOURCE_PATTERN = "https://raw.githubusercontent.com/laravel/rust-framework/{branch}/docs/{topic}.md"
LARAVEL_RUST_LICENSE_PATTERN = "https://raw.githubusercontent.com/laravel/rust-framework/{branch}/LICENSE.md"
LARAVEL_RUST_SKILL_PATTERN = "https://raw.githubusercontent.com/laravel/rust/{branch}/.agents/skills/{name}/SKILL.md"
# Ordered ``(topic, LARAVEL_TOPICS entries whose triggers it takes, extra triggers)``.
_LARAVEL_RUST_TOPIC_SOURCES = [
    ("migrations", ["migrations"], ["schema builder"]),
    ("schema", ["migrations"], []),
    ("seeding", ["seeding"], []),
    ("factories", ["eloquent-factories"], []),
    ("models", ["eloquent"], ["struct"]),
    ("model-relationships", ["eloquent-relationships"], ["has_many", "belongs_to"]),
    ("validation", ["validation"], []),
    ("handlers", ["controllers"], ["handler"]),
    ("routing", ["routing"], []),
    ("requests", ["requests"], []),
    ("responses", ["responses", "eloquent-resources"], []),
    ("middleware", ["middleware"], []),
    ("authentication", ["authentication"], []),
    ("api-authentication", ["sanctum"], ["personal access token", "bearer"]),
    ("authorization", ["authorization"], []),
    ("testing", ["testing", "database-testing", "http-tests"], ["cargo test"]),
    ("console", ["artisan"], []),
    ("structure", ["structure"], []),
    ("database", ["database"], []),
    ("queries", ["queries"], []),
    ("pagination", ["pagination"], []),
    ("errors", ["errors"], []),
    ("filesystem", ["filesystem"], []),
    ("cache", ["cache"], []),
    ("queues", ["queues"], []),
    ("events", ["events"], []),
    ("notifications", ["notifications"], []),
    ("mail", ["mail"], []),
    ("localization", ["localization"], []),
    ("session", ["session"], []),
    ("csrf", ["csrf"], []),
    ("passwords", ["passwords"], []),
    ("verification", ["verification"], []),
    ("two-factor-authentication", [], ["two-factor", "2fa", "totp"]),
    ("hashing", ["hashing"], []),
    ("encryption", ["encryption"], []),
    ("rate-limiting", ["rate-limiting"], []),
    ("http-client", ["http-client"], []),
    ("scheduling", ["scheduling"], []),
    ("container", ["container"], []),
    ("configuration", ["configuration"], []),
    ("strings", ["strings"], []),
    ("time", [], ["timestamp", "timezone", "date range"]),
    ("urls", ["urls"], []),
    ("broadcasting", ["broadcasting"], []),
    ("websockets", [], ["websocket", "reverb"]),
    ("redis", ["redis"], []),
    ("logging", ["logging"], []),
    ("search", ["scout"], []),
    ("social-login", ["socialite"], []),
    ("feature-flags", [], ["feature flag"]),
    ("workflows", [], ["durable workflow", "workflow"]),
    ("tasks", [], ["background task", "concurrency"]),
    ("ai", ["ai-sdk"], []),
]
# Ordered ``(skill, replaced practice slug or "", triggers)``; a replacing skill takes
# the replaced practice's triggers.
LARAVEL_RUST_SKILLS = [
    ("testing-laravel-rust-apps", "tdd", []),
    ("auth-and-authorization", "senior-security", []),
    ("writing-laravel-rust-apps", "", ["handler", "endpoint", "api route", "crud"]),
    ("database-and-models", "", ["model", "migration", "table", "relationship"]),
    ("validation-and-input", "", ["validation", "form", "input"]),
    ("queues-and-workflows", "", ["queue", "job", "workflow", "schedule"]),
]

# ── Practices ────────────────────────────────────────────────────────────────
# ``practices/*.md`` are Nesti-maintained adaptations of upstream engineering
# skills, edited by hand (CLAUDE.md rule 25) and restricted to what shapes the
# code Nesti writes: PHP/Laravel, Vue/PrimeVue and the four test layers.
# ``practices/react-mantine/*.md`` are their React + Mantine counterparts
# (``replaces:`` names the original) plus Mantine pattern docs (``kind:
# pattern``), which register as Mantine components. This script never writes
# them; it only indexes their front matter (title, slug, source, triggers)
# into the registry.
_FRONT_MATTER_FENCE = "---"


def camel_split(name: str) -> str:
    """Insert spaces at lowercase->uppercase boundaries (``DataTable`` -> ``Data Table``)."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)


def _fetch(session: requests.Session, url: str) -> requests.Response:
    """GET ``url`` with the polite UA and a 30s timeout, retrying once on a transient network error."""
    for attempt in range(2):
        try:
            response = session.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            time.sleep(REQUEST_DELAY)
            return response
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
            if attempt == 0:
                logger.warning(
                    "network error for %s, retrying once after %.2fs: %s", url, _RETRY_BACKOFF, exc
                )
                time.sleep(_RETRY_BACKOFF)
                continue
            raise


def _first_heading(text: str) -> str:
    """Return the first ``# `` heading without its marker, or ``''`` when absent."""
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _dedupe(values: list[str]) -> list[str]:
    """Order-preserving dedupe that also drops blank entries."""
    seen: list[str] = []
    for value in values:
        value = value.strip()
        if value and value not in seen:
            seen.append(value)
    return seen


def _component_name(slug: str, title: str) -> str:
    """Display name: the doc title when it normalises to the slug, else the slug capitalised.

    The invariant ``name.lower().replace(' ', '') == slug`` always holds so alias
    derivation stays anchored to the slug.
    """
    if title and title.lower().replace(" ", "") == slug:
        return title
    return slug.capitalize()


def _component_aliases(slug: str, name: str) -> list[str]:
    """``[slug, name.lower(), camel_split(name).lower()]`` plus the fixed extra-alias map."""
    candidates = [slug, name.lower(), camel_split(name).lower()]
    candidates += EXTRA_ALIASES.get(slug, [])
    return _dedupe(candidates)


def discover_slugs(session: requests.Session) -> list[str]:
    """Scrape component slugs from the PrimeVue components index, sorted, with ``chart`` appended."""
    response = _fetch(session, PRIMEVUE_INDEX_URL)
    if response.status_code != 200:
        logger.error("components index returned HTTP %s", response.status_code)
        sys.exit(1)
    slugs = sorted(set(re.findall(r'href="/([a-z0-9-]+)/"', response.text)))
    logger.info("discovered %d component slugs from the index", len(slugs))
    if len(slugs) < _MIN_SLUGS:
        logger.error(
            "only %d slugs discovered (< %d) — the page shape changed; refusing to vendor a truncated corpus",
            len(slugs), _MIN_SLUGS,
        )
        sys.exit(1)
    for extra in _EXTRA_SLUGS:
        if extra not in slugs:
            slugs.append(extra)
    return slugs


def fetch_components(
    session: requests.Session, out_dir: Path, slugs: list[str]
) -> tuple[list[dict], list[dict]]:
    """Fetch each component doc; return ``(components, skipped)`` registry rows."""
    components: list[dict] = []
    skipped: list[dict] = []
    (out_dir / "primevue").mkdir(parents=True, exist_ok=True)
    for slug in slugs:
        response = _fetch(session, PRIMEVUE_COMPONENT_PATTERN.format(slug=slug))
        size = len(response.content)
        if response.status_code != 200 or size < _MIN_COMPONENT_BYTES:
            logger.info("skip component %s (HTTP %s, %d bytes)", slug, response.status_code, size)
            skipped.append({"slug": slug, "status": response.status_code, "bytes": size})
            continue
        rel = f"primevue/{slug}.md"
        (out_dir / rel).write_bytes(response.content)
        name = _component_name(slug, _first_heading(response.text))
        components.append(
            {
                "name": name,
                "slug": slug,
                "aliases": _component_aliases(slug, name),
                "path": rel,
                "chars": size,
            }
        )
        logger.info("component %-22s -> %s (%d bytes)", slug, rel, size)
    return components, skipped


def fetch_pages(session: requests.Session, out_dir: Path) -> tuple[list[dict], list[str]]:
    """Fetch every official PrimeVue guide page; return ``(pages, failures)``."""
    pages: list[dict] = []
    failures: list[str] = []
    for slug in PRIMEVUE_PAGES:
        response = _fetch(session, PRIMEVUE_PAGE_PATTERN.format(slug=slug))
        if response.status_code != 200:
            logger.error("guide page %s returned HTTP %s", slug, response.status_code)
            failures.append(f"primevue page {slug} (HTTP {response.status_code})")
            continue
        rel = f"primevue/pages/{slug}.md"
        destination = out_dir / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(response.content)
        title = _first_heading(response.text) or slug.replace("/", " ").replace("-", " ").title()
        pages.append(
            {"slug": slug, "title": title, "path": rel, "chars": len(response.content)}
        )
        logger.info("page %-22s -> %s (%d bytes)", slug, rel, len(response.content))
    return pages, failures


def discover_mantine_slugs(session: requests.Session) -> list[str]:
    """Collect the core/form/dates component slugs from Mantine's ``llms.txt``, plus the two extras."""
    response = _fetch(session, MANTINE_INDEX_URL)
    if response.status_code != 200:
        logger.error("Mantine index returned HTTP %s", response.status_code)
        sys.exit(1)
    found = set(re.findall(r"\(https://mantine\.dev/llms/([a-z0-9-]+)\.md\)", response.text))
    slugs = sorted(
        slug for slug in found
        if slug.startswith(_MANTINE_COMPONENT_PREFIXES) and slug not in MANTINE_PAGES
    )
    logger.info("discovered %d Mantine component slugs from llms.txt", len(slugs))
    missing = [extra for extra in _MANTINE_EXTRA_SLUGS if extra not in found]
    if len(slugs) < _MANTINE_MIN_SLUGS:
        logger.error(
            "only %d Mantine slugs discovered (< %d) — llms.txt changed; refusing to vendor a truncated corpus",
            len(slugs), _MANTINE_MIN_SLUGS,
        )
        sys.exit(1)
    if missing:
        logger.error(
            "Mantine llms.txt no longer lists %s — refusing to vendor a truncated corpus",
            ", ".join(missing),
        )
        sys.exit(1)
    return slugs + [extra for extra in _MANTINE_EXTRA_SLUGS if extra not in slugs]


def _mantine_aliases(slug: str, name: str, claimed: dict[str, str]) -> list[str]:
    """Slug/name-derived aliases minus stopwords and words a concept claims for another slug.

    ``form-`` slugs keep only the name-derived candidates: their bases
    (``values``, ``errors``, ``status``) are ordinary English.
    """
    named = [name.lower(), camel_split(name).lower()]
    if slug.startswith("form-"):
        candidates = named
    else:
        base = slug.split("-", 1)[1]
        candidates = [base.replace("-", " "), base.replace("-", "")] + named
    kept = [
        candidate for candidate in candidates
        if candidate not in _MANTINE_ALIAS_STOPWORDS and claimed.get(candidate, slug) == slug
    ]
    return _dedupe(kept + skill_concepts.aliases_for("mantine", slug))


def fetch_mantine_components(
    session: requests.Session, out_dir: Path, slugs: list[str], claimed: dict[str, str]
) -> tuple[list[dict], list[dict]]:
    """Fetch, transform and write each Mantine component doc; return ``(components, skipped)``."""
    components: list[dict] = []
    skipped: list[dict] = []
    (out_dir / "mantine").mkdir(parents=True, exist_ok=True)
    for slug in slugs:
        response = _fetch(session, MANTINE_DOC_PATTERN.format(slug=slug))
        size = len(response.content)
        if response.status_code != 200 or size < _MIN_COMPONENT_BYTES:
            logger.info("skip Mantine component %s (HTTP %s, %d bytes)", slug, response.status_code, size)
            skipped.append({"slug": slug, "status": response.status_code, "bytes": size})
            continue
        rel = f"mantine/{slug}.md"
        transformed = transform_mantine_doc(response.text)
        (out_dir / rel).write_text(transformed, encoding="utf-8")
        name = _first_heading(response.text) or slug
        chars = len(transformed.encode("utf-8"))
        components.append(
            {
                "name": name,
                "slug": slug,
                "aliases": _mantine_aliases(slug, name, claimed),
                "path": rel,
                "chars": chars,
            }
        )
        logger.info("component %-30s -> %s (%d bytes)", slug, rel, chars)
    return components, skipped


def fetch_mantine_pages(session: requests.Session, out_dir: Path) -> tuple[list[dict], list[str]]:
    """Fetch every Mantine guide page verbatim; return ``(pages, failures)``."""
    pages: list[dict] = []
    failures: list[str] = []
    (out_dir / "mantine" / "pages").mkdir(parents=True, exist_ok=True)
    for slug in MANTINE_PAGES:
        response = _fetch(session, MANTINE_DOC_PATTERN.format(slug=slug))
        if response.status_code != 200:
            logger.error("Mantine page %s returned HTTP %s", slug, response.status_code)
            failures.append(f"mantine page {slug} (HTTP {response.status_code})")
            continue
        rel = f"mantine/pages/{slug}.md"
        (out_dir / rel).write_bytes(response.content)
        title = _first_heading(response.text) or slug.replace("-", " ").title()
        pages.append({"slug": slug, "title": title, "path": rel, "chars": len(response.content)})
        logger.info("page %-30s -> %s (%d bytes)", slug, rel, len(response.content))
    return pages, failures


def _is_fence(line: str) -> bool:
    """True for a line that opens or closes a ``` / ~~~ code fence."""
    return line.lstrip().startswith(("```", "~~~"))


def _split_level2(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Split ``text`` into the preamble and ``(heading_line, body)`` pairs at unfenced ``## `` lines."""
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    fenced = False
    for line in text.splitlines(keepends=True):
        if _is_fence(line):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            sections.append((line, []))
            continue
        (sections[-1][1] if sections else preamble).append(line)
    return "".join(preamble), [(heading, "".join(body)) for heading, body in sections]


def _cut_props(body: str) -> tuple[str | None, str]:
    """Cut the first unfenced ``#### Props`` block (up to the next unfenced ``#### ``) out of ``body``.

    Returns ``(props, remainder)``; ``props`` is ``None`` when there is no block.
    """
    lines = body.splitlines(keepends=True)
    start: int | None = None
    end = len(lines)
    fenced = False
    for index, line in enumerate(lines):
        if _is_fence(line):
            fenced = not fenced
        elif fenced:
            continue
        elif start is None and line.strip() == "#### Props":
            start = index
        elif start is not None and line.startswith("#### "):
            end = index
            break
    if start is None:
        return None, body
    props = "".join(lines[start:end])
    if not props.endswith("\n"):
        props += "\n"
    return props, "".join(lines[:start] + lines[end:])


def _overflow_line(names: list[str]) -> str:
    """The line naming every prop row left out of the head; ``''`` when none is."""
    return f"\n{_MANTINE_OVERFLOW}{', '.join(names)}\n\n" if names else ""


def _fit_props(props: str, budget: int) -> tuple[str, bool]:
    """Promote ``#### Props`` to ``## Props`` and keep as many rows as fit ``budget`` chars.

    Rows are kept in order while the budget still holds the row plus the
    overflow line for every later row; a sub-table's title, header and
    separator are emitted only together with one of its rows. Returns
    ``(block, trimmed)``.
    """
    lines = props.splitlines(keepends=True)
    kinds: list[str] = []
    names: list[str] = []
    table, title = -1, ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        following = lines[index + 1].strip() if index + 1 < len(lines) else ""
        if index == 0:
            kinds.append("heading")
        elif stripped.startswith("**") and stripped.endswith("**") and len(stripped) > 4:
            kinds.append("title")
            title = stripped[2:-2].removesuffix(" props")
        elif stripped.startswith("|") and re.match(r"^\|\s*:?-{3,}", following):
            kinds.append("header")
            table += 1
        elif re.match(r"^\|\s*:?-{3,}", stripped):
            kinds.append("separator")
        elif stripped.startswith("|"):
            kinds.append("row")
            name = stripped.split("|")[1].strip().strip("`")
            names.append(f"{title}.{name}" if table >= 1 and title else name)
        else:
            kinds.append("text")

    out = ["## Props\n"]
    used = len(out[0])
    pending: list[tuple[str, str]] = []
    emitted = 0
    trimmed = False
    for kind, line in zip(kinds[1:], lines[1:]):
        if kind == "row":
            cost = sum(len(text) for _, text in pending) + len(line)
            if used + cost + len(_overflow_line(names[emitted + 1:])) > budget:
                trimmed = True
                break
            out += [text for _, text in pending] + [line]
            used += cost
            pending = []
            emitted += 1
            continue
        if kind == "title" or (kind == "header" and any(k == "header" for k, _ in pending)):
            pending = [(k, text) for k, text in pending if k == "text"]
        pending.append((kind, line))
    if not trimmed:
        out += [text for kind, text in pending if kind == "text"]
        return "".join(out), False
    overflow = _overflow_line(names[emitted:])
    available = budget - used
    if len(overflow) > available:
        cut = overflow[: max(available - len(", …\n\n"), 0)].rfind(", ")
        overflow = (overflow[:cut] if cut > 0 else "\n" + _MANTINE_OVERFLOW.rstrip()) + ", …\n\n"
    return "".join(out) + overflow, True


def transform_mantine_doc(text: str) -> str:
    """Move a Mantine doc's ``#### Props`` table up, right after the preamble and ``## Usage``.

    Deterministic and idempotent. The head (preamble, Usage when it is short,
    and the ``## Props`` block) stays within ``_MANTINE_HEAD_CAP`` chars; rows
    that do not fit are named in one overflow line and the original block is
    appended at the end. A doc without a Props block, with a fence inside it,
    or already transformed is returned verbatim; no fence is ever split.
    """
    preamble, sections = _split_level2(text)
    if any(heading.strip() == "## Props" for heading, _ in sections):
        return text
    head, body = sections[-1] if sections else ("", "")
    props, body = _cut_props(body)
    if props is None or "```" in props or "~~~" in props:
        return text
    sections[-1] = (head, body)
    # Usage joins the head only when another section follows it, so a
    # "\n## " boundary always closes the head for the catalog's cut.
    usage = [s for s in sections if s[0].strip() == "## Usage"][:1] if len(sections) > 1 else []
    lead = preamble + "".join(h + b for h, b in usage)
    if len(lead) > _MANTINE_LEAD_MAX:
        usage, lead = [], preamble
    block, trimmed = _fit_props(props, _MANTINE_HEAD_CAP - len(lead))
    rest = "".join(h + b for h, b in sections if (h, b) not in usage)
    if trimmed and rest and not rest.endswith("\n"):
        rest += "\n"
    return lead + block + rest + (props if trimmed else "")


def fetch_laravel(
    session: requests.Session, out_dir: Path, branch: str
) -> tuple[list[dict], list[str]]:
    """Fetch each Laravel topic on ``branch`` (falling back to 12.x on 404); return ``(topics, failures)``."""
    topics: list[dict] = []
    failures: list[str] = []
    (out_dir / "laravel").mkdir(parents=True, exist_ok=True)
    for topic, triggers in LARAVEL_TOPICS:
        response = _fetch(session, LARAVEL_SOURCE_PATTERN.format(branch=branch, topic=topic))
        used = branch
        if response.status_code == 404 and branch != _FALLBACK_LARAVEL_BRANCH:
            logger.info("laravel %s missing on %s, retrying on %s", topic, branch, _FALLBACK_LARAVEL_BRANCH)
            response = _fetch(
                session, LARAVEL_SOURCE_PATTERN.format(branch=_FALLBACK_LARAVEL_BRANCH, topic=topic)
            )
            used = _FALLBACK_LARAVEL_BRANCH
        if response.status_code != 200:
            logger.error("laravel topic %s missing on both branches (HTTP %s)", topic, response.status_code)
            failures.append(f"laravel topic {topic} (HTTP {response.status_code} on both branches)")
            continue
        rel = f"laravel/{topic}.md"
        (out_dir / rel).write_bytes(response.content)
        title = _first_heading(response.text) or topic.replace("-", " ").title()
        topics.append(
            {
                "topic": topic,
                "title": title,
                "triggers": list(triggers),
                "path": rel,
                "chars": len(response.content),
                "branch": used,
            }
        )
        logger.info("laravel %-24s -> %s (%s, %d bytes)", topic, rel, used, len(response.content))
    return topics, failures


def fetch_laravel_rust(
    session: requests.Session, out_dir: Path
) -> tuple[list[dict], list[dict], list[str]]:
    """Fetch the Laravel for Rust docs, licence and agent skills; return ``(topics, practices, failures)``."""
    topics: list[dict] = []
    practices: list[dict] = []
    failures: list[str] = []
    branch = LARAVEL_RUST_VERSION
    (out_dir / "laravel-rust" / "skills").mkdir(parents=True, exist_ok=True)

    response = _fetch(session, LARAVEL_RUST_LICENSE_PATTERN.format(branch=branch))
    if response.status_code == 200:
        (out_dir / "laravel-rust" / "LICENSE.md").write_bytes(response.content)
    else:
        logger.error("laravel-rust licence returned HTTP %s", response.status_code)
        failures.append(f"laravel-rust licence (HTTP {response.status_code})")

    laravel_triggers = dict(LARAVEL_TOPICS)
    for topic, sources, extra in _LARAVEL_RUST_TOPIC_SOURCES:
        response = _fetch(session, LARAVEL_RUST_SOURCE_PATTERN.format(branch=branch, topic=topic))
        if response.status_code != 200:
            logger.error("laravel-rust topic %s returned HTTP %s", topic, response.status_code)
            failures.append(f"laravel-rust topic {topic} (HTTP {response.status_code})")
            continue
        rel = f"laravel-rust/{topic}.md"
        (out_dir / rel).write_bytes(response.content)
        topics.append(
            {
                "topic": topic,
                "title": _first_heading(response.text) or topic.replace("-", " ").title(),
                "triggers": _dedupe([t for source in sources for t in laravel_triggers[source]] + extra),
                "path": rel,
                "chars": len(response.content),
                "branch": branch,
            }
        )
        logger.info("laravel-rust %-24s -> %s (%d bytes)", topic, rel, len(response.content))

    practice_triggers = {document["slug"]: document["triggers"] for document in scan_practices(out_dir)}
    for name, replaces, triggers in LARAVEL_RUST_SKILLS:
        url = LARAVEL_RUST_SKILL_PATTERN.format(branch=branch, name=name)
        response = _fetch(session, url)
        if response.status_code != 200:
            logger.error("laravel-rust skill %s returned HTTP %s", name, response.status_code)
            failures.append(f"laravel-rust skill {name} (HTTP {response.status_code})")
            continue
        rel = f"laravel-rust/skills/{name}.md"
        (out_dir / rel).write_bytes(response.content)
        _, body = _split_front_matter(response.text)
        practices.append(
            {
                "slug": name,
                "title": _first_heading(body) or name.replace("-", " ").title(),
                "url": url,
                "triggers": list(practice_triggers.get(replaces, triggers)),
                "path": rel,
                "chars": len(response.content),
                "replaces": replaces,
            }
        )
        logger.info("laravel-rust skill %-26s -> %s (%d bytes)", name, rel, len(response.content))
    return topics, practices, failures


def _split_front_matter(text: str) -> tuple[dict[str, str], str]:
    """Split a leading ``---`` block into a flat ``key: value`` map plus the body.

    Deliberately not a YAML parser: practice front matter is one ``key: value``
    per line, and indented continuation lines are skipped rather than misread.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != _FRONT_MATTER_FENCE:
        return {}, text
    for index in range(1, len(lines)):
        if lines[index].strip() != _FRONT_MATTER_FENCE:
            continue
        meta: dict[str, str] = {}
        for line in lines[1:index]:
            key, separator, value = line.partition(":")
            if separator and not key[:1].isspace():
                meta[key.strip()] = value.strip().strip('"')
        return meta, "\n".join(lines[index + 1:]).lstrip("\n")
    return {}, text


def scan_practices(out_dir: Path) -> list[dict]:
    """Rebuild the practice registry rows from the documents already on disk."""
    documents: list[dict] = []
    for path in sorted((out_dir / "practices").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("practice %s is unreadable: %s", path.name, exc)
            continue
        meta, _ = _split_front_matter(text)
        slug = meta.get("slug") or path.stem
        triggers = _dedupe([part.lower() for part in meta.get("triggers", "").split(",")])
        if not triggers:
            logger.warning("practice %s has no triggers and can never be selected", slug)
        documents.append(
            {
                "slug": slug,
                "title": meta.get("title") or slug.replace("-", " ").title(),
                "url": meta.get("source", ""),
                "triggers": triggers,
                "path": f"practices/{path.name}",
                "chars": len(text.encode("utf-8")),
            }
        )
    return documents


def scan_mantine_practices(out_dir: Path, known: set[str]) -> tuple[list[dict], list[dict]]:
    """Index ``practices/react-mantine/*.md``: ``(pattern component rows, practice rows)``.

    ``kind: pattern`` docs register as Mantine components (aliases from the
    concept map plus their triggers); every other doc is a practice row whose
    ``replaces`` names one of the ``known`` top-level practice slugs.
    """
    components: list[dict] = []
    practices: list[dict] = []
    for path in sorted((out_dir / "practices" / "react-mantine").glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("Mantine practice %s is unreadable: %s", path.name, exc)
            continue
        meta, _ = _split_front_matter(text)
        slug = meta.get("slug") or path.stem
        title = meta.get("title") or slug.replace("-", " ").title()
        triggers = _dedupe([part.lower() for part in meta.get("triggers", "").split(",")])
        rel = f"practices/react-mantine/{path.name}"
        chars = len(text.encode("utf-8"))
        if meta.get("kind") == "pattern":
            components.append(
                {
                    "name": title,
                    "slug": slug,
                    "aliases": _dedupe(skill_concepts.aliases_for("mantine", slug) + triggers),
                    "path": rel,
                    "chars": chars,
                    "url": meta.get("source", ""),
                }
            )
            continue
        if not triggers:
            logger.warning("Mantine practice %s has no triggers and can never be selected", slug)
        replaces = meta.get("replaces", "")
        if replaces and replaces not in known:
            logger.warning("Mantine practice %s replaces unknown practice %r", slug, replaces)
        practices.append(
            {
                "slug": slug,
                "title": title,
                "url": meta.get("source", ""),
                "triggers": triggers,
                "path": rel,
                "chars": chars,
                "replaces": replaces,
            }
        )
    return components, practices


def _load_existing(out_dir: Path) -> dict:
    """Return the current ``registry.json`` (used to preserve the untouched half on ``--only`` runs)."""
    registry_path = out_dir / "registry.json"
    if registry_path.exists():
        try:
            return json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("could not read existing %s: %s", registry_path, exc)
    return {}


def _print_summary(
    primevue_section: dict,
    mantine_section: dict,
    laravel_section: dict,
    laravel_rust_section: dict,
    practices_section: dict,
    skipped: list[dict],
) -> None:
    """Print the ``kind`` / ``count`` / ``total KB`` table plus any skipped slugs."""
    components = primevue_section.get("components", [])
    pages = primevue_section.get("pages", [])
    mantine_components = mantine_section.get("components", [])
    mantine_pages = mantine_section.get("pages", [])
    mantine_practices = mantine_section.get("practices", [])
    topics = laravel_section.get("topics", [])
    rust_topics = laravel_rust_section.get("topics", [])
    rust_practices = laravel_rust_section.get("practices", [])
    practices = practices_section.get("documents", [])
    rows = [
        ("primevue components", len(components), sum(c["chars"] for c in components)),
        ("primevue pages", len(pages), sum(p["chars"] for p in pages)),
        ("mantine components", len(mantine_components), sum(c["chars"] for c in mantine_components)),
        ("mantine pages", len(mantine_pages), sum(p["chars"] for p in mantine_pages)),
        ("laravel topics", len(topics), sum(t["chars"] for t in topics)),
        ("laravel-rust topics", len(rust_topics), sum(t["chars"] for t in rust_topics)),
        ("laravel-rust skills", len(rust_practices), sum(p["chars"] for p in rust_practices)),
        ("practice documents", len(practices), sum(p["chars"] for p in practices)),
        ("mantine practice documents", len(mantine_practices), sum(p["chars"] for p in mantine_practices)),
    ]
    width = max(len(row[0]) for row in rows + [("kind", 0, 0), ("total", 0, 0)])
    total_count = sum(row[1] for row in rows)
    total_bytes = sum(row[2] for row in rows)
    print()
    print(f"{'kind':<{width}}  {'count':>5}  {'total KB':>9}")
    print(f"{'-' * width}  {'-' * 5}  {'-' * 9}")
    for kind, count, byts in rows:
        print(f"{kind:<{width}}  {count:>5}  {round(byts / 1024, 1):>9}")
    print(f"{'-' * width}  {'-' * 5}  {'-' * 9}")
    print(f"{'total':<{width}}  {total_count:>5}  {round(total_bytes / 1024, 1):>9}")
    print()
    if skipped:
        rendered = ", ".join(f"{s['slug']} (HTTP {s['status']}, {s['bytes']}B)" for s in skipped)
        print(f"skipped {len(skipped)} discovered slug(s): {rendered}")
    else:
        print("skipped 0 discovered slugs")


def main(argv: list[str] | None = None) -> int:
    """Fetch the corpus, write ``registry.json``, print the summary, return the exit code."""
    parser = argparse.ArgumentParser(
        description="Vendor the PrimeVue + Mantine + Laravel + Laravel for Rust skill corpus into skills/."
    )
    parser.add_argument("--out", default="skills", help="output directory (default: skills)")
    parser.add_argument("--laravel-branch", default="13.x", help="Laravel docs branch (default: 13.x)")
    parser.add_argument(
        "--only",
        choices=["primevue", "mantine", "laravel", "laravel-rust", "practices"],
        help="refresh only one corpus (practices: offline re-index of the hand-maintained docs)",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    existing = _load_existing(out_dir)
    session = requests.Session()

    failures: list[str] = []
    skipped: list[dict] = []

    if args.only in (None, "primevue"):
        slugs = discover_slugs(session)
        components, skipped = fetch_components(session, out_dir, slugs)
        pages, page_failures = fetch_pages(session, out_dir)
        failures += page_failures
        primevue_section = {
            "version": _PRIMEVUE_VERSION,
            "source_pattern": PRIMEVUE_COMPONENT_PATTERN,
            "components": components,
            "pages": pages,
        }
    else:
        primevue_section = existing.get(
            "primevue",
            {
                "version": _PRIMEVUE_VERSION,
                "source_pattern": PRIMEVUE_COMPONENT_PATTERN,
                "components": [],
                "pages": [],
            },
        )

    # Always rescanned from disk: practice, pattern and Mantine practice rows are
    # local, cheap and must survive every --only run, because the registry is
    # rewritten whole below.
    practices_section = {"documents": scan_practices(out_dir)}
    mantine_patterns, mantine_practices = scan_mantine_practices(
        out_dir, {document["slug"] for document in practices_section["documents"]}
    )
    if args.only in (None, "mantine"):
        mantine_slugs = discover_mantine_slugs(session)
        mantine_fetched, mantine_skipped = fetch_mantine_components(
            session, out_dir, mantine_slugs, skill_concepts.claimed("mantine")
        )
        skipped += mantine_skipped
        mantine_pages, mantine_failures = fetch_mantine_pages(session, out_dir)
        failures += mantine_failures
    else:
        previous = existing.get("mantine", {})
        mantine_fetched = [row for row in previous.get("components", []) if "url" not in row]
        mantine_pages = previous.get("pages", [])
    mantine_section = {
        "framework": "react",
        "version": _MANTINE_VERSION,
        "source_pattern": MANTINE_DOC_PATTERN,
        "components": mantine_fetched + mantine_patterns,
        "pages": mantine_pages,
        "practices": mantine_practices,
    }

    if args.only in (None, "laravel"):
        topics, laravel_failures = fetch_laravel(session, out_dir, args.laravel_branch)
        failures += laravel_failures
        laravel_section = {
            "branch": args.laravel_branch,
            "source_pattern": LARAVEL_SOURCE_PATTERN,
            "topics": topics,
        }
    else:
        laravel_section = existing.get(
            "laravel",
            {
                "branch": args.laravel_branch,
                "source_pattern": LARAVEL_SOURCE_PATTERN,
                "topics": [],
            },
        )

    if args.only in (None, "laravel-rust"):
        rust_topics, rust_practices, rust_failures = fetch_laravel_rust(session, out_dir)
        failures += rust_failures
        laravel_rust_section = {
            "branch": LARAVEL_RUST_VERSION,
            "source_pattern": LARAVEL_RUST_SOURCE_PATTERN,
            "topics": rust_topics,
            "practices": rust_practices,
        }
    else:
        laravel_rust_section = existing.get(
            "laravel-rust",
            {
                "branch": LARAVEL_RUST_VERSION,
                "source_pattern": LARAVEL_RUST_SOURCE_PATTERN,
                "topics": [],
                "practices": [],
            },
        )

    registry = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "primevue": primevue_section,
        "mantine": mantine_section,
        "laravel": laravel_section,
        "laravel-rust": laravel_rust_section,
        "practices": practices_section,
    }
    registry_path = out_dir / "registry.json"
    registry_path.write_text(
        json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    logger.info("wrote %s", registry_path)

    _print_summary(
        primevue_section, mantine_section, laravel_section, laravel_rust_section, practices_section, skipped
    )

    if failures:
        logger.error("%d fetch failure(s):", len(failures))
        for item in failures:
            logger.error("  - %s", item)
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(main())
