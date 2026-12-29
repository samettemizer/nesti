"""
Project layout resolution, ``state/layout.json`` persistence and the
architecture scan behind ``nesti /arch``.

``NESTI_PROJECT_PATH`` names a project root holding one Laravel API folder and,
optionally, one separate Vue SPA folder. A root Laravel app (with or without a
``.frontend`` SPA), Nesti's ``webservice/`` + ``frontend/`` scaffold
and an empty root are resolved deterministically; anything else is resolved
once by the active LLM provider and persisted. Never imports ``graph.tools``
(which imports this module).
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import backend_preset
import forge
import frontend_preset

logger = logging.getLogger(__name__)

STATE_DIR = Path(__file__).resolve().parent / "state"
LAYOUT_FILE = STATE_DIR / "layout.json"

SCAFFOLD_BACKEND_DIR = "webservice"
SCAFFOLD_SPA_DIR = "frontend"
ROOT_SPA_DIR = ".frontend"

# The first twelve names copy graph.tools._STACK_SCAN_PRUNE (not imported: circular).
_PRUNE = {
    ".git", "node_modules", "vendor", "dist", "build", ".next", "out",
    "coverage", "playwright-report", "test-results", ".nuxt", ".output",
    "storage", ".idea", ".claude", ".omp", ".ai",
}

_LARAVEL_SKELETON = {"Http", "Models", "Providers"}
_LARAVEL_GENERATED = {
    "Console", "Exceptions", "Jobs", "Events", "Listeners", "Mail", "Notifications",
    "Policies", "Rules", "Observers", "Casts", "Enums", "Broadcasting", "View", "Scopes",
}
_DEFAULT_PSR4 = {"app/", "database/factories/", "database/seeders/", "tests/"}
_LISTING_CAP = 200
_TREE_DEPTH = 4


def _layout_system_prompt() -> str:
    """The layout LLM's system prompt, naming the active frontend preset's SPA."""
    spa_label = frontend_preset.current().spa_label
    return (
        "You identify the folders of a web project. Nesti supports exactly one Laravel API "
        f"backend folder and, optionally, one separate {spa_label.removesuffix(' SPA')} single-page "
        "application folder. "
        "Answer with ONE JSON object and nothing else: "
        '{"backend": "<folder>", "frontend": "<folder>" or null, "reason": "<one sentence>"}. '
        f"Use folder names exactly as listed. backend contains {backend_preset.current().marker_text}. "
        f"frontend is a {spa_label} with its own package.json; use null when there is none. "
        "A frontend is never a folder inside the backend."
    )


class LayoutError(ValueError):
    """The project layout is missing, invalid or could not be resolved."""


class UnsupportedProjectError(LayoutError):
    """The Laravel app renders its own frontend; *reason* says why, *layout* is the refused layout."""

    def __init__(self, label: str, reason: str, layout: dict) -> None:
        super().__init__(f"{label}: {reason}. {UNSUPPORTED_WEBSITE}")
        self.reason = reason
        self.layout = layout


APP_MODES = ("api", "spa")


def app_mode() -> str:
    """``NESTI_APP_MODE``: "api" or "spa" ("spa" when unset or empty); raises ValueError for any other value."""
    value = os.environ.get("NESTI_APP_MODE", "").strip().lower()
    if not value:
        return "spa"
    if value not in APP_MODES:
        raise ValueError(f"NESTI_APP_MODE must be 'api' or 'spa', got {value!r}")
    return value


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _adopt(path: Path, ref: Path) -> None:
    """Give *path* the owner of *ref* when running as root (never recursive)."""
    if os.geteuid() == 0:
        st = ref.stat()
        os.chown(path, st.st_uid, st.st_gid)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.debug("Unreadable JSON %s: %s", path, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _visible(root: Path) -> list[Path]:
    """Non-dot entries of *root*, sorted by name."""
    return sorted((p for p in root.iterdir() if not p.name.startswith(".")), key=lambda p: p.name)


# A Laravel app that renders its own frontend: Vue/React/Svelte through its Vite build, Inertia, Livewire
# or Blade pages returned by its web routes or controllers.
_WEBSITE_VITE_PLUGINS = ("@vitejs/plugin-vue", "@vitejs/plugin-react", "@sveltejs/vite-plugin-svelte")
_WEBSITE_PACKAGES = ("inertiajs/inertia-laravel", "livewire/livewire")
UNSUPPORTED_WEBSITE = (
    "Nesti works only on a separated SPA frontend with an API-only Laravel backend; "
    "a Laravel app that serves its own frontend is not supported"
)
UNSUPPORTED_NOTE = (
    "Nesti does not develop this project: its Laravel application renders its own frontend ({reason}). "
    "Nesti works only on an API-only Laravel backend, optionally with a separate {spa}."
)
# PHP comments are dropped, string literals kept (group 1).
_PHP_COMMENT = re.compile(r"""('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")|//[^\n]*|\#(?!\[)[^\n]*|/\*.*?\*/""", re.S)
_ROUTE_VIEW = re.compile(r"""Route::view\s*\(\s*(?:'[^']*'|"[^"]*"|[^,()]*)\s*,\s*(?P<arg>[^,)]*)""")
_RETURNED_VIEW = re.compile(r"""
(?:\breturn\b|\bfn\s*\([^)]*\)\s*(?::\s*[\w\\?]+\s*)?=>)\s*
(?:\\?(?:Illuminate\\Support\\Facades\\)?(?:View::make|Response::view)|response\(\s*\)\s*->\s*view|\\?view)
\s*\(\s*(?P<arg>[^,)]*)
""", re.X)
_SKELETON_VIEW = "welcome"


def _view_name(arg: str) -> str | None:
    """The literal view name of a view call's first argument, None when it is not a string literal."""
    match = re.fullmatch(r"""\s*(?:'([^']*)'|"([^"]*)")\s*""", arg)
    return None if match is None else match.group(1) if match.group(1) is not None else match.group(2)


def _rendered_view(path: Path, patterns: tuple[re.Pattern, ...]) -> str | None:
    """The first view *path* renders through *patterns* other than the skeleton's welcome page."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    code = _PHP_COMMENT.sub(lambda m: m.group(1) or " ", text)
    for pattern in patterns:
        for match in pattern.finditer(code):
            name = _view_name(match.group("arg"))
            if name != _SKELETON_VIEW:
                return "a Blade view" if name is None else f"the Blade view '{name}'"
    return None


def _blade_reason(app: Path) -> str | None:
    """Why *app*'s non-API route files or HTTP controllers render Blade pages, or None."""
    candidates: list[tuple[Path, tuple[re.Pattern, ...]]] = []
    routes = app / "routes"
    if routes.is_dir():
        for path in sorted(_walk_files(routes)):
            rel = path.relative_to(routes).as_posix()
            if path.suffix == ".php" and rel != "api.php" and not rel.startswith("api/"):
                candidates.append((path, (_ROUTE_VIEW, _RETURNED_VIEW)))
    source = app / "app"
    if source.is_dir():
        for path in sorted(_walk_files(source)):
            if path.suffix == ".php" and "/Http/Controllers/" in "/" + path.relative_to(source).as_posix():
                candidates.append((path, (_RETURNED_VIEW,)))
    for path, patterns in candidates:
        view = _rendered_view(path, patterns)
        if view is not None:
            return f"{path.relative_to(app).as_posix()} renders {view}"
    return None


# A Rust handler, route file or src/app.rs that renders an Inertia page or a server-side view.
_RUST_PAGE_CALL = re.compile(r'\binertia::(?:render|middleware)\(|\.inertia\(|\.view\(|\bview\("')
# The page types returned directly or inside Result<…>; Json<Page> is an API answering with its own Page model.
_RUST_PAGE_RETURN = re.compile(
    r"->\s*(?:\w+::)*(?:Result\s*<\s*(?:\w+::)*)?(?P<type>View|Page)(?=\s*(?:[{>,]|where\b))")


def _rust_pages_reason(app: Path) -> str | None:
    """Why the Laravel for Rust app in *app* renders its own pages, or None (mail views in src/mail are allowed)."""
    source = app / "src"
    paths = [source / "app.rs", *(path for folder in ("http", "routes")
                                  for path in sorted(_walk_files(source / folder)) if path.suffix == ".rs")]
    for path in paths:
        try:
            code = re.sub(r"//[^\n]*", "", path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        returned = {match.group("type") for match in _RUST_PAGE_RETURN.finditer(code)}
        if _RUST_PAGE_CALL.search(code) or "View" in returned or ("Page" in returned and "inertia" in code):
            return f"{path.relative_to(app).as_posix()} renders its own pages"
    return None


def _website_reason(app: Path) -> str | None:
    """Why the Laravel app in *app* serves its own frontend, or None for an API-only app."""
    for name in ("vite.config.js", "vite.config.ts", "vite.config.mjs"):
        try:
            text = (app / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for plugin in _WEBSITE_VITE_PLUGINS:
            if plugin in text:
                return f"{name} uses {plugin}"
    if backend_preset.current().key == "rust":
        return _rust_pages_reason(app)
    require = _read_json(app / "composer.json").get("require")
    if isinstance(require, dict):
        for package in _WEBSITE_PACKAGES:
            if package in require:
                return f"composer.json requires {package}"
    return _blade_reason(app)


def _refuse_website(app: Path, label: str, layout: dict) -> None:
    """Raise UnsupportedProjectError when the Laravel app in *app* serves its own frontend."""
    reason = _website_reason(app)
    if reason is not None:
        raise UnsupportedProjectError(label, reason, layout)


def _packages(pkg: dict) -> dict:
    deps: dict = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(pkg.get(key), dict):
            deps.update(pkg[key])
    return deps


def spa_dir_for(backend: str) -> str:
    """Conventional SPA folder for a backend folder: `.frontend` beside a root app, else `frontend`."""
    return ROOT_SPA_DIR if backend == "." else SCAFFOLD_SPA_DIR


def _is_spa(path: Path) -> bool:
    """True for a real (non-symlink) folder without artisan whose package.json depends on every preset SPA package."""
    if not path.is_dir() or path.is_symlink() or (path / "artisan").exists():
        return False
    packages = _packages(_read_json(path / "package.json"))
    return all(name in packages for name in frontend_preset.current().spa_packages)


def _pruned() -> set[str]:
    """Folder names no scan enters: ``_PRUNE``, plus Cargo's build folder for a Rust backend."""
    return _PRUNE | {"target"} if backend_preset.current().key == "rust" else _PRUNE


def _walk_files(path: Path) -> list[Path]:
    """Every file below *path*, pruning ``_pruned`` dirs; symlinked dirs not followed."""
    pruned = _pruned()
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in pruned]
        found.extend(Path(dirpath) / f for f in filenames)
    return found


def _subdirs(path: Path) -> list[Path]:
    if not path.is_dir():
        return []
    pruned = _pruned()
    return sorted((p for p in path.iterdir() if p.is_dir() and not p.is_symlink()
                   and p.name not in pruned), key=lambda p: p.name)


def _mode(layout: dict) -> str:
    backend, frontend = layout.get("backend"), layout.get("frontend")
    if backend is None and frontend is None:
        return "greenfield"
    if frontend is None:
        return "backend-only"
    return "separated"


# ---------------------------------------------------------------------------
# Layout resolution
# ---------------------------------------------------------------------------

def project_root() -> Path:
    """Return ``NESTI_PROJECT_PATH`` as a Path; raise LayoutError unless it is a real absolute dir."""
    raw = os.environ.get("NESTI_PROJECT_PATH", "").strip()
    if not raw:
        raise LayoutError("NESTI_PROJECT_PATH is not set")
    path = Path(raw)
    if not path.is_absolute():
        raise LayoutError(f"NESTI_PROJECT_PATH must be absolute: {raw}")
    if path.is_symlink():
        raise LayoutError(f"NESTI_PROJECT_PATH must not be a symlink: {raw}")
    if not path.is_dir():
        raise LayoutError(f"NESTI_PROJECT_PATH is not an existing directory: {raw}")
    return path


def _refuse_other_backend(folder: Path, label: str) -> None:
    """Raise LayoutError when *folder* holds a Laravel app of the kind ``NESTI_BACKEND`` does not select."""
    preset, found = backend_preset.current(), backend_preset.detect(folder)
    if found is not None and found != preset.key:
        raise LayoutError(
            f"the backend in {label} is {backend_preset.PRESETS[found].display}, but NESTI_BACKEND={preset.key}; "
            f"run: nesti /project set {forge.identity()} backend {found}")


def _deterministic(root: Path) -> tuple[dict, str] | None:
    preset = backend_preset.current()
    if preset.is_app(root):
        if _is_spa(root / ROOT_SPA_DIR):
            found = {"backend": ".", "frontend": ROOT_SPA_DIR}, "root Laravel app with a .frontend SPA"
        else:
            found = {"backend": ".", "frontend": None}, "root Laravel app"
        _refuse_website(root, "root Laravel app", found[0])
        return found
    visible = _visible(root)
    if (preset.is_app(root / SCAFFOLD_BACKEND_DIR)
            and {p.name for p in visible if p.is_dir()} <= {SCAFFOLD_BACKEND_DIR, SCAFFOLD_SPA_DIR}):
        spa = SCAFFOLD_SPA_DIR if _is_spa(root / SCAFFOLD_SPA_DIR) else None
        layout = {"backend": SCAFFOLD_BACKEND_DIR, "frontend": spa}
        _refuse_website(root / SCAFFOLD_BACKEND_DIR, f"{SCAFFOLD_BACKEND_DIR}/", layout)
        return layout, "Nesti scaffold layout"
    _refuse_other_backend(root, "the project root")
    _refuse_other_backend(root / SCAFFOLD_BACKEND_DIR, f"{SCAFFOLD_BACKEND_DIR}/")
    if not visible:
        return {"backend": None, "frontend": None}, "empty project"
    return None


def deterministic_layout(root: Path) -> dict | None:
    """Layout of a root Laravel app, Nesti's webservice/ scaffold or an empty root; ``None`` when the LLM must decide; raises UnsupportedProjectError for a Laravel app that serves its own frontend."""
    found = _deterministic(root)
    return found[0] if found else None


def _segment(root: Path, name: object, side: str) -> Path:
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        raise LayoutError(f"{side} must be a single folder name, got {name!r}")
    path = root / name
    if path.is_symlink() or not path.is_dir():
        raise LayoutError(f"{side} folder {name!r} is not a directory")
    return path


def validate_layout(root: Path, layout: dict) -> None:
    """Raise LayoutError(reason) unless *layout* describes *root*."""
    if not isinstance(layout, dict):
        raise LayoutError("layout must be an object")
    backend, frontend = layout.get("backend"), layout.get("frontend")
    if backend is None:
        if frontend is not None:
            raise LayoutError("a frontend without a backend is not supported")
        if _visible(root):
            raise LayoutError("greenfield layout but the project is not empty")
        return
    preset = backend_preset.current()
    if backend == ".":
        if not preset.is_app(root):
            raise LayoutError("backend '.' but the root has no "
                              + ("artisan" if preset.key == "php" else preset.marker_text))
        _refuse_website(root, "root Laravel app", layout)
        expected = ROOT_SPA_DIR if _is_spa(root / ROOT_SPA_DIR) else None
        if frontend != expected:
            raise LayoutError(f"a root Laravel app has frontend {expected!r}, not {frontend!r}")
        return
    back = _segment(root, backend, "backend")
    if preset.key == "rust":
        if not preset.is_app(back):
            raise LayoutError(f"backend folder {backend!r} has no {preset.marker_text}")
    else:
        for name in ("artisan", "composer.json"):
            if not (back / name).is_file():
                raise LayoutError(f"backend folder {backend!r} has no {name}")
    _refuse_website(back, f"backend folder {backend!r}", layout)
    if frontend is None:
        return
    if frontend == backend:
        raise LayoutError("frontend and backend must be different folders")
    front = _segment(root, frontend, "frontend")
    if (front / "artisan").exists():
        raise LayoutError(f"frontend folder {frontend!r} is a Laravel app")
    if not (front / "package.json").is_file():
        raise LayoutError(f"frontend folder {frontend!r} has no package.json")
    spa_packages = frontend_preset.current().spa_packages
    packages = _packages(_read_json(front / "package.json"))
    if not all(name in packages for name in spa_packages):
        raise LayoutError(f"frontend folder {frontend!r} does not depend on {' and '.join(spa_packages)}")


def _listing(root: Path) -> str:
    lines = ["$ ls -A ."]
    lines += [p.name + ("/" if p.is_dir() else "") for p in sorted(root.iterdir(), key=lambda p: p.name)]
    pruned = _pruned()
    for child in _visible(root):
        if not child.is_dir() or child.name in pruned:
            continue
        names = [p.name + ("/" if p.is_dir() else "")
                 for p in sorted(child.iterdir(), key=lambda p: p.name) if p.name not in pruned]
        lines += ["", f"$ ls -A {child.name}"] + names[:_LISTING_CAP]
    return "\n".join(lines)


def _parse_reply(root: Path, reply: str) -> tuple[dict, str]:
    text = re.sub(r"```[a-zA-Z]*", "", reply or "")
    start = text.find("{")
    if start < 0:
        raise LayoutError("no JSON object in the reply")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError as exc:
        raise LayoutError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise LayoutError("the reply is not a JSON object")
    layout = {"backend": data.get("backend"), "frontend": data.get("frontend")}
    if layout["backend"] is None:
        raise LayoutError("backend is missing")
    validate_layout(root, layout)
    return layout, str(data.get("reason") or "")


def _record(root: Path, layout: dict, resolved_by: str, reason: str) -> dict:
    return {
        "schema": 1, "project_path": str(root), "layout": layout, "mode": _mode(layout),
        "resolved_by": resolved_by, "reason": reason, "resolved_at": _now(),
    }


def _llm_layout(root: Path, llm) -> tuple[dict, str]:
    """Ask *llm* for *root*'s layout, retrying once on an invalid reply (never on a refused website)."""
    user = _listing(root)
    reply = llm.generate_plan(_layout_system_prompt(), user)
    try:
        return _parse_reply(root, reply)
    except UnsupportedProjectError:
        raise
    except LayoutError as exc:
        messages = [
            {"role": "user", "content": user},
            {"role": "assistant", "content": reply},
            {"role": "user", "content": f"Invalid: {exc}. Reply with the corrected JSON object only."},
        ]
    reply = llm.generate_plan(_layout_system_prompt(), user, messages=messages)
    try:
        return _parse_reply(root, reply)
    except UnsupportedProjectError:
        raise
    except LayoutError as retry_exc:
        raise LayoutError(f"{retry_exc}; reply: {(reply or '')[:500]}") from retry_exc


def resolve_layout(root: Path, llm) -> dict:
    """Resolve *root*'s layout (deterministically, else via *llm*), save and return the record."""
    found = _deterministic(root)
    if found:
        record = _record(root, found[0], f"deterministic: {found[1]}", found[1])
    else:
        try:
            layout, reason = _llm_layout(root, llm)
        except UnsupportedProjectError as exc:
            # Recorded anyway: clone_layout then refuses every clone of it the same way.
            label = str(getattr(llm, "last_planner_label", "") or "llm")
            save_layout(_record(root, exc.layout, label, str(exc)))
            raise
        record = _record(root, layout, str(getattr(llm, "last_planner_label", "") or "llm"), reason)
    save_layout(record)
    logger.info("Project layout resolved: %s (%s)", record["layout"], record["resolved_by"])
    return record


def load_layout() -> dict | None:
    """Return the saved layout record, or None when absent or unreadable."""
    path = LAYOUT_FILE
    if not path.is_file():
        return None
    data = _read_json(path)
    return data or None


def save_layout(record: dict) -> None:
    """Atomically write *record* to ``layout.json``."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    record["gitlab_project"] = forge.identity()
    target = LAYOUT_FILE
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    _adopt(target, STATE_DIR)


def ensure_layout(root: Path) -> dict:
    """Load and validate the saved record, else resolve it; refresh the architecture scan."""
    record = load_layout()
    valid = False
    if record and record.get("project_path") == str(root) and record.get("gitlab_project") == forge.identity():
        try:
            validate_layout(root, record.get("layout"))
            valid = True
        except UnsupportedProjectError:
            raise
        except LayoutError as exc:
            logger.info("Saved layout is stale (%s); resolving again.", exc)
    if not valid:
        from llm_client import LLMClient
        record = resolve_layout(root, LLMClient())
    return refresh_architecture(record)


def refresh_architecture(record: dict) -> dict:
    """Rescan the architecture of *record*'s project, save and return the record."""
    record["architecture"] = scan_architecture(Path(record["project_path"]), record["layout"])
    save_layout(record)
    return record


def clone_layout(clone: Path) -> dict:
    """
    Layout of a pipeline clone: deterministic, else the saved layout validated against it.

    A layout without a frontend gains the conventional SPA folder once Nesti's
    starter kit has added it (an LLM-resolved backend folder included).
    """
    layout = deterministic_layout(clone)
    if layout is None:
        record = load_layout()
        if not record:
            raise LayoutError("layout.json not found: run nesti /arch")
        saved = record.get("layout") or {}
        try:
            validate_layout(clone, saved)
        except UnsupportedProjectError:
            raise
        except LayoutError as exc:
            raise LayoutError(f"layout.json does not match the repository: {exc}; run nesti /arch") from exc
        layout = {"backend": saved.get("backend"), "frontend": saved.get("frontend")}
    if (layout["frontend"] is None and layout["backend"] is not None
            and _is_spa(clone / spa_dir_for(layout["backend"]))):
        layout["frontend"] = spa_dir_for(layout["backend"])
    return layout


# ---------------------------------------------------------------------------
# Architecture scan
# ---------------------------------------------------------------------------

_DOMAIN_LAYERS = {"Http", "Models", "Controllers"}
_RUST_DEFAULT_DIRS = {
    "config", "console", "events", "http", "listeners", "models", "routes", "jobs", "mail", "policies",
    "services", "actions", "notifications", "workflows", "support",
}


def _names(items: list[str]) -> str:
    return ", ".join(items[:8]) + (", …" if len(items) > 8 else "")


def _scan_rust_backend(back: Path) -> dict:
    """``_scan_backend``'s facts for a Laravel for Rust app; it never has a domain root."""
    app_dirs = [p.name for p in _subdirs(back / "src")]
    custom_dirs = [d for d in app_dirs if d not in _RUST_DEFAULT_DIRS]
    return {
        "php": None, "laravel": (backend_preset.laravel_dependency(back) or {}).get("version"),
        "packages": {name: table.get("version", "")
                     for name, table in backend_preset.cargo_dependencies(back).items()},
        "psr4": {}, "app_dirs": app_dirs, "custom_dirs": custom_dirs, "domain_root": None, "domains": [],
        "common_layers": [], "custom_layers": [], "extra_psr4": [],
        "style": "custom" if custom_dirs else "default",
    }


def _scan_backend(back: Path) -> dict:
    if backend_preset.current().key == "rust":
        return _scan_rust_backend(back)
    composer = _read_json(back / "composer.json")
    require = composer.get("require") if isinstance(composer.get("require"), dict) else {}
    dev = composer.get("require-dev") if isinstance(composer.get("require-dev"), dict) else {}
    psr4 = (composer.get("autoload") or {}).get("psr-4") or {}
    app_dirs = [p.name for p in _subdirs(back / "app")]
    custom_dirs = [d for d in app_dirs if d not in _LARAVEL_SKELETON | _LARAVEL_GENERATED]

    domain_root, domains = None, []
    for candidate in sorted(custom_dirs, key=lambda d: -len(_subdirs(back / "app" / d))):
        subs = _subdirs(back / "app" / candidate)
        with_php = [s for s in subs if any(f.suffix == ".php" for f in _walk_files(s))]
        # A domain is a vertical slice; app/Services/{Payment,Billing} on a default app is not.
        sliced = [s for s in with_php if _DOMAIN_LAYERS & {p.name for p in _subdirs(s)}]
        if len(with_php) >= 2 and len(sliced) * 2 >= len(with_php):
            domain_root = candidate
            domains = [{"name": s.name, "files": len(_walk_files(s)),
                        "layers": [p.name for p in _subdirs(s)]} for s in subs]
            break
    counts: dict[str, int] = {}
    for d in domains:
        for layer in d["layers"]:
            counts[layer] = counts.get(layer, 0) + 1
    common = sorted(l for l, n in counts.items() if domains and n * 2 >= len(domains))
    targets: list[str] = []
    for value in psr4.values() if isinstance(psr4, dict) else []:
        targets += value if isinstance(value, list) else [value]
    extra = [t for t in targets if isinstance(t, str) and t.rstrip("/") + "/" not in _DEFAULT_PSR4]
    style = "domain" if domain_root else "custom" if custom_dirs or extra else "default"
    return {
        "php": require.get("php"), "laravel": require.get("laravel/framework"),
        "packages": {**require, **dev}, "psr4": psr4, "app_dirs": app_dirs,
        "custom_dirs": custom_dirs, "domain_root": domain_root, "domains": domains,
        "common_layers": common,
        "custom_layers": [l for l in common if l not in _LARAVEL_SKELETON | _LARAVEL_GENERATED],
        "extra_psr4": extra, "style": style,
    }


def _role(rel: str, layout: dict, domain_path: str | None) -> str:
    if rel == layout.get("backend"):
        return "backend"
    if rel == layout.get("frontend"):
        return "frontend"
    if domain_path and (rel == domain_path or rel.startswith(domain_path + "/")):
        return "domain"
    name = rel.rsplit("/", 1)[-1]
    if name.startswith("Http"):
        return "http"
    if name.startswith("Models") or name.startswith("database"):
        return "data"
    if name == "routes":
        return "routes"
    if name.startswith("tests") or name.startswith("e2e"):
        return "tests"
    return "other"


def _tree(path: Path, rel: str, depth: int, layout: dict, domain_path: str | None) -> dict:
    children = []
    if depth > 0:
        children = [_tree(sub, f"{rel}/{sub.name}" if rel != "." else sub.name,
                          depth - 1, layout, domain_path) for sub in _subdirs(path)]
    return {"name": path.name, "path": rel, "files": len(_walk_files(path)),
            "role": _role(rel, layout, domain_path), "children": children}


def _summary(backend_dir: str | None, frontend_dir: str | None,
             backend: dict | None, frontend: dict | None) -> list[str]:
    if backend is None:
        return ["The project is empty: the first issue scaffolds the Laravel API in webservice/, and "
                f"the {frontend_preset.current().starter_label} in frontend/ with NESTI_APP_MODE=spa."]
    bp = "" if backend_dir == "." else f"{backend_dir}/"
    sentences = []
    if backend["style"] == "domain":
        names = [d["name"] for d in backend["domains"]]
        sentences.append(
            f"The backend uses a custom domain-oriented architecture: `{bp}app/{backend['domain_root']}/*` "
            f"splits the code into {len(names)} domains ({_names(names)})."
        )
        second = f"Each domain repeats the same layers ({_names(backend['common_layers'])})"
        if backend["custom_layers"]:
            second += f" and adds non-Laravel layers: {_names(backend['custom_layers'])}"
        second += "."
        others = [f"{bp}app/{d}" for d in backend["custom_dirs"] if d != backend["domain_root"]]
        if others:
            second += f" Other non-default folders: {_names(others)}."
        sentences.append(second)
    elif backend["style"] == "custom":
        text = "The backend keeps Laravel's default structure plus custom folders: "
        source = backend_preset.current().src_dir
        text += _names([f"`{bp}{source}/{d}`" for d in backend["custom_dirs"]]) or "none"
        if backend["extra_psr4"]:
            text += f"; extra PSR-4 roots: {_names(backend['extra_psr4'])}"
        sentences.append(text + ".")
    else:
        sentences.append("The backend follows Laravel's default application structure; "
                         "no custom domain or module layer was found.")
    if frontend:
        preset = frontend_preset.current()
        pk = frontend["packages"]
        parts = [f"{name} {pk.get(name, '?')}" for name in preset.summary_required]
        if frontend["typescript"]:
            parts.append("TypeScript")
        parts += [label for name, label in preset.summary_optional if name in pk]
        if backend_dir == ".":
            sentences.append(f"Laravel API in the repository root, SPA in {frontend_dir}/ ({', '.join(parts)}).")
        else:
            sentences.append(
                f"The frontend is a separate {preset.spa_label} in `{frontend_dir}/` ({', '.join(parts)}).")
    else:
        sentences.append("There is no frontend SPA.")
    return sentences


def scan_architecture(root: Path, layout: dict) -> dict:
    """Scan *root* under *layout*: backend/frontend facts, directory tree and summary sentences."""
    backend_dir, frontend_dir = layout.get("backend"), layout.get("frontend")
    backend = None
    if backend_dir is not None:
        backend = {"path": backend_dir, **_scan_backend(root / backend_dir)}
    frontend = None
    if frontend_dir:
        spa = root / frontend_dir
        frontend = {"path": frontend_dir, "packages": _packages(_read_json(spa / "package.json")),
                    "typescript": (spa / "tsconfig.json").is_file(),
                    "src_dirs": [p.name for p in _subdirs(spa / "src")]}
    managed = {backend_dir, frontend_dir}
    other_dirs = [p.name for p in _subdirs(root) if not p.name.startswith(".") and p.name not in managed]

    domain_path = None
    if backend and backend["domain_root"]:
        domain_path = f"app/{backend['domain_root']}" if backend_dir == "." \
            else f"{backend_dir}/app/{backend['domain_root']}"
    if backend_dir == ".":
        tree = _tree(root, ".", _TREE_DEPTH, layout, domain_path)
        tree["role"] = "backend"
    else:
        children = [_tree(root / d, d, _TREE_DEPTH, layout, domain_path)
                    for d in (backend_dir, frontend_dir) if d]
        children += [_tree(root / d, d, 1, layout, domain_path) for d in other_dirs]
        direct = sum(1 for p in root.iterdir() if p.is_file())
        tree = {"name": root.name, "path": ".", "files": direct + sum(c["files"] for c in children),
                "role": "other", "children": children}
    return {
        "backend": backend, "frontend": frontend, "other_dirs": other_dirs, "scanned_at": _now(),
        "tree": tree, "summary": _summary(backend_dir, frontend_dir, backend, frontend),
    }
