"""
skill_catalog.py – deterministic, offline skill selection from a vendored corpus.

This module is the offline counterpart to :mod:`skill_loader`. Where
``skill_loader`` fetches documentation from URLs found in the issue text
at runtime, ``skill_catalog`` selects pre-vendored documentation from a local
corpus using only keyword matching — no network access and no LLM call. The
corpus (the ``skills/`` directory and its ``registry.json`` manifest) is
generated ahead of time by ``scripts/fetch_skills.py`` and committed to the repo.

Selection is keyword-driven and fully deterministic:

* The frontend preset's component docs (PrimeVue) are matched by word-boundary alias search and ranked by the
  earliest match offset in the issue text.
* The backend preset's framework topics (Laravel or Laravel for Rust) are matched by
  counting distinct triggers and ranked by hit count (descending).
* Practice documents — the curated cross-cutting corpus under
  ``skills/practices/`` — are matched the same way as framework topics and appended
  last, capped at one document, because API documentation always outranks
  general engineering guidance in the prompt budget.

All three kinds are returned as :class:`skill_loader.Skill` instances so the
existing ``skill_loader.format_skills_for_prompt`` helper consumes them
unchanged.
"""

import json
import logging
import re
import string
from pathlib import Path

from skill_loader import Skill
import backend_preset
import frontend_preset

logger = logging.getLogger(__name__)

CATALOG_DIR = Path(__file__).parent / "skills"
_REGISTRY_PATH = CATALOG_DIR / "registry.json"
_DOC_CHAR_CAP = 7_000  # per document, before the prompt-level budget
_TRUNCATION_MARKER = "\n\n[\u2026 document truncated by Nesti skill catalog \u2026]"

# Populated lazily by load_registry(); an empty dict means "load attempted and
# failed" and keeps the warning to a single emission per process.
_REGISTRY_CACHE: dict | None = None
# Word-boundary matchers compiled once per alias/trigger and shared across calls.
_ALIAS_RE_CACHE: dict[str, re.Pattern[str]] = {}
# The characters the haystack treats as part of a word (it is lowercased first).
_BOUNDARY_CHARS = frozenset(string.ascii_lowercase + string.digits)


def load_registry() -> dict:
    """Load and cache ``skills/registry.json``; return ``{}`` on any error.

    The result is cached in a module global, so a missing or malformed registry
    is logged exactly once per process and later calls are allocation-free.
    """
    global _REGISTRY_CACHE
    if _REGISTRY_CACHE is not None:
        return _REGISTRY_CACHE
    try:
        with open(_REGISTRY_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("registry root is not a JSON object")
        _REGISTRY_CACHE = data
    except Exception as exc:
        logger.warning("Skill catalog registry unavailable (%s): %s", _REGISTRY_PATH, exc)
        _REGISTRY_CACHE = {}
    return _REGISTRY_CACHE


def _frontend_section(registry: dict) -> dict:
    """The registry section of the active frontend preset; {} when it is missing."""
    section = registry.get(frontend_preset.current().registry_key) if isinstance(registry, dict) else None
    return section if isinstance(section, dict) else {}


def _backend_section(registry: dict) -> dict:
    """The registry section of the active backend preset; {} when it is missing."""
    section = registry.get(backend_preset.current().registry_key) if isinstance(registry, dict) else None
    return section if isinstance(section, dict) else {}


def _apply_replacements(documents: list[dict], own: object) -> list[dict]:
    """``documents`` with each ``own`` one in the slot its ``replaces`` names; the others are appended.

    A document that itself replaced another holds that one's slot.
    """
    if not isinstance(own, list) or not own:
        return documents
    replacements = {str(doc.get("replaces")): doc for doc in own if doc.get("replaces")}
    slots = [str(doc.get("replaces") or doc.get("slug")) for doc in documents]
    merged = [replacements.get(slot, doc) for slot, doc in zip(slots, documents)]
    return merged + [doc for doc in own if doc.get("replaces") not in slots]


def effective_practices(registry: dict) -> list[dict]:
    """The practice documents the active presets select from, in registry order.

    The frontend section's own ``practices`` are applied first, then the backend section's:
    each one takes the place of the document its ``replaces`` names, or of the frontend
    document already in that place; those that match nothing follow the others.
    """
    practices = registry.get("practices") if isinstance(registry, dict) else None
    documents = practices.get("documents") if isinstance(practices, dict) else None
    documents = documents if isinstance(documents, list) else []
    documents = _apply_replacements(documents, _frontend_section(registry).get("practices"))
    return _apply_replacements(documents, _backend_section(registry).get("practices"))


def catalog_status() -> dict:
    """Report corpus availability and coarse counts for diagnostics/health checks."""
    registry = load_registry()
    frontend = _frontend_section(registry)
    backend = _backend_section(registry)
    components = frontend.get("components")
    topics = backend.get("topics")
    return {
        "available": bool(registry),
        "components": len(components) if isinstance(components, list) else 0,
        "topics": len(topics) if isinstance(topics, list) else 0,
        "practices": len(effective_practices(registry)),
        f"{frontend_preset.current().registry_key}_version": str(frontend.get("version", "")),
        "laravel_branch": str(backend.get("branch", "")),
    }


def _alias_pattern(alias: str) -> re.Pattern[str]:
    """Return a cached word-boundary matcher for ``alias`` (compiled once).

    A boundary is asserted only on an edge that is itself alphanumeric, the way
    ``\\b`` behaves: ``"select"`` must not match inside ``multiselect``, while
    ``"str::"`` has to match inside ``str::slug(`` — an unconditional trailing
    boundary would demand a non-identifier after the colons and never fire.
    """
    pattern = _ALIAS_RE_CACHE.get(alias)
    if pattern is None:
        head = r"(?<![a-z0-9])" if alias[:1] in _BOUNDARY_CHARS else ""
        tail = r"(?![a-z0-9])" if alias[-1:] in _BOUNDARY_CHARS else ""
        pattern = re.compile(head + re.escape(alias) + tail)
        _ALIAS_RE_CACHE[alias] = pattern
    return pattern


def _earliest_alias_offset(aliases: object, haystack: str) -> int | None:
    """Smallest start offset among matching aliases, or ``None`` if none match."""
    if not isinstance(aliases, list):
        return None
    best: int | None = None
    for alias in aliases:
        if not alias or not isinstance(alias, str):
            continue
        match = _alias_pattern(alias).search(haystack)
        if match is not None and (best is None or match.start() < best):
            best = match.start()
    return best


def _distinct_trigger_hits(triggers: object, haystack: str) -> int:
    """Count distinct triggers that match ``haystack``."""
    if not isinstance(triggers, list):
        return 0
    matched: set[str] = set()
    for trigger in triggers:
        if not trigger or not isinstance(trigger, str) or trigger in matched:
            continue
        if _alias_pattern(trigger).search(haystack) is not None:
            matched.add(trigger)
    return len(matched)


def _build_url(pattern: str, **kwargs: str) -> str:
    """Format ``pattern`` with ``kwargs``; fall back to the raw pattern on error.

    A registry ``source_pattern`` change can never raise out of selection.
    """
    if not pattern:
        return ""
    try:
        return pattern.format(**kwargs)
    except Exception:
        return pattern


def _strip_front_matter(content: str) -> str:
    """Drop a leading ``---`` metadata block so it never reaches the prompt.

    Only practice documents carry one; no fetched component or framework document
    starts with ``---``, so this is a no-op for the official corpus.
    """
    if not content.startswith("---"):
        return content
    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return content
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return "\n".join(lines[index + 1:]).lstrip("\n")
    return content


def _load_document(path: object) -> str | None:
    """Read a corpus document and trim it to the per-document cap.

    Cuts at the last ``"\\n## "`` heading boundary strictly before the cap so a
    fenced code block is never split; hard-cuts when no boundary exists. Returns
    ``None`` when the file path is missing or unreadable.
    """
    if not path or not isinstance(path, str):
        return None
    file_path = CATALOG_DIR / path
    try:
        content = _strip_front_matter(file_path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Skill catalog document unreadable (%s): %s", file_path, exc)
        return None
    if len(content) <= _DOC_CHAR_CAP:
        return content
    boundary = content.rfind("\n## ", 0, _DOC_CHAR_CAP)
    trimmed = content[:boundary] if boundary != -1 else content[:_DOC_CHAR_CAP]
    return trimmed + _TRUNCATION_MARKER


def select_skills(
    text: str,
    max_component_docs: int = 3,
    max_topic_docs: int = 2,
    max_practice_docs: int = 1,
) -> list[Skill]:
    """Select vendored skill docs relevant to ``text`` (deterministic, offline).

    Component docs (the frontend preset's) come first, ranked by earliest alias match offset;
    topic docs (the backend preset's) follow, ranked by distinct-trigger hit count; practice
    docs close the list, ranked the same way and capped hard because they are
    long and generic. Never raises: an empty text, an unavailable registry, or a
    missing document logs a warning where appropriate and yields fewer skills
    (possibly ``[]``).
    """
    try:
        if not text or not text.strip():
            return []
        registry = load_registry()
        if not registry:
            return []
        haystack = text.lower()

        frontend = _frontend_section(registry)
        backend = _backend_section(registry)

        component_pattern = frontend.get("source_pattern", "")
        topic_pattern = backend.get("source_pattern", "")
        components = frontend.get("components") or []
        topics = backend.get("topics") or []
        documents = effective_practices(registry)

        # ── Components: earliest alias offset ascending, then registry order ──
        component_hits: list[tuple[int, int, dict]] = []
        for order, component in enumerate(components):
            if not isinstance(component, dict):
                continue
            offset = _earliest_alias_offset(component.get("aliases"), haystack)
            if offset is not None:
                component_hits.append((offset, order, component))
        component_hits.sort(key=lambda hit: (hit[0], hit[1]))

        # ── Topics: distinct-trigger count descending, then registry order ──
        topic_hits: list[tuple[int, int, dict]] = []
        for order, topic in enumerate(topics):
            if not isinstance(topic, dict):
                continue
            hits = _distinct_trigger_hits(topic.get("triggers"), haystack)
            if hits >= 1:
                topic_hits.append((hits, order, topic))
        topic_hits.sort(key=lambda hit: (-hit[0], hit[1]))

        # ── Practices: same ranking, own cap, always last ────────────────────
        practice_hits: list[tuple[int, int, dict]] = []
        for order, document in enumerate(documents):
            if not isinstance(document, dict):
                continue
            hits = _distinct_trigger_hits(document.get("triggers"), haystack)
            if hits >= 1:
                practice_hits.append((hits, order, document))
        practice_hits.sort(key=lambda hit: (-hit[0], hit[1]))

        skills: list[Skill] = []
        for _, _, component in component_hits[:max_component_docs]:
            content = _load_document(component.get("path"))
            if content is None:
                continue
            url = str(component.get("url") or _build_url(component_pattern, slug=str(component.get("slug", ""))))
            skills.append(Skill(url=url, title=str(component.get("name", "")), content=content))

        for _, _, topic in topic_hits[:max_topic_docs]:
            content = _load_document(topic.get("path"))
            if content is None:
                continue
            url = _build_url(
                topic_pattern,
                branch=str(topic.get("branch", "")),
                topic=str(topic.get("topic", "")),
            )
            skills.append(Skill(url=url, title=str(topic.get("title", "")), content=content))

        for _, _, document in practice_hits[:max_practice_docs]:
            content = _load_document(document.get("path"))
            if content is None:
                continue
            skills.append(
                Skill(
                    url=str(document.get("url", "")),
                    title=str(document.get("title", "")),
                    content=content,
                )
            )

        return skills
    except Exception as exc:
        logger.warning("select_skills failed: %s", exc)
        return []
