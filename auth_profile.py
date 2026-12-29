"""
auth_profile.py – the authentication a Laravel API backend actually uses.

``scan`` reads the backend deterministically: the authenticatable model
(``config/auth.php``, else the class extending Laravel's authenticatable User),
its schema customisations, the token driver, the API prefix and the sign-in,
current-user, logout and refresh routes of the API route files, plus the login
request fields its FormRequest declares.  A backend whose User is Laravel's
default at one of the two paths Nesti's starter kit knows, on Sanctum, without
a sign-in route of its own, is *standard*.

``resolve`` adds the sign-in contract an SPA needs (request fields, where the
token and the user sit in the responses) for a non-standard backend: at most
two planner calls through the passed client (this module never calls a
provider itself), only when the caller passes one.  Every non-standard profile
is recorded in ``state/auth_profile.json`` (one record per installation, like
``layout.json``); a resolved record is reused without any call while the
fingerprint of the backend files it was read from is unchanged.

The profile shapes the starter kit and the prompts only, never a test gate.
Nothing here raises.
"""

import hashlib
import json
import logging
import os
import re
from pathlib import Path

import backend_preset
import forge
import project_layout
import starter_kit
from issue_domain import route_entries

logger = logging.getLogger(__name__)

PROFILE_FILE_NAME = "auth_profile.json"
STANDARD_MODELS = {
    "app/Models/User.php": "App\\Models\\User",
    "app/Domains/User/Models/User.php": "App\\Domains\\User\\Models\\User",
}
NESTI_AUTH_CONTROLLER = "App\\Http\\Controllers\\Api\\AuthController"
_AUTHENTICATABLE = ("Illuminate\\Foundation\\Auth\\User", "Illuminate\\Contracts\\Auth\\Authenticatable")
_STANDARD_DRIVERS = ("sanctum", "session")
_ROUTE_KINDS = ("login", "current_user", "logout", "refresh")

# Nesti's own sign-in wiring: the starter backend's contract, and the SPA default without a resolved profile.
DEFAULT_SPA = {
    "apiPrefix": "/api",
    "login": {"path": "/login", "identifierField": "email", "passwordField": "password",
              "tokenPath": "token", "userPath": "user"},
    "currentUser": None,
    "logout": {"path": "/logout", "method": "POST"},
    "user": {"nameField": "name", "emailField": "email"},
}

# The Rust starter kit's sign-in routes.
_RUST_RESOURCES = "src/http/resources.rs"
_RUST_AUTH_ROUTES = {"login": ("/login", "auth::store"), "logout": ("/logout", "auth::destroy")}

_MAX_QUOTED_FILE_CHARS = 6000
_MAX_QUOTED_CHARS = 24000

_USE_RE = re.compile(r"^\s*use\s+\\?([\w\\]+?)(?:\s+as\s+(\w+))?\s*;", re.M)
_NAMESPACE_RE = re.compile(r"^\s*namespace\s+([\w\\]+)\s*;", re.M)
_CLASS_RE = re.compile(r"^\s*(?:final\s+|abstract\s+|readonly\s+)*class\s+(\w+)\b([^{]*)\{", re.M)
_CONFIG_MODEL_RE = re.compile(
    r"""['"]model['"]\s*=>\s*(?:env\(\s*['"]AUTH_MODEL['"]\s*,\s*)?(\\?[\w\\]+)::class""")
_GUARD_DRIVER_RE = re.compile(r"""['"]driver['"]\s*=>\s*['"](\w+)['"]""")
_API_PREFIX_RE = re.compile(r"""apiPrefix\s*:\s*['"]([^'"]*)['"]""")
_TABLE_ATTRIBUTE_RE = re.compile(r"#\[\s*Table\s*\((.*?)\)\s*\]", re.S)
_HIDDEN_ATTRIBUTE_RE = re.compile(r"#\[\s*Hidden\s*\(\s*\[(.*?)\]\s*\)\s*\]", re.S)
_HIDDEN_PROPERTY_RE = re.compile(r"\$hidden\s*=\s*\[(.*?)\]\s*;", re.S)
_STRING_RE = re.compile(r"""'([^'\\]*)'|"([^"\\]*)\"""")
_HASHED_CAST_RE = re.compile(r"""['"](\w+)['"]\s*=>\s*['"]hashed['"]""")
_AUTH_PASSWORD_NAME_RE = re.compile(
    r"""function\s+getAuthPasswordName\s*\([^)]*\)[^{]*\{\s*return\s+['"](\w+)['"]""")
_AUTH_PASSWORD_RE = re.compile(
    r"""function\s+getAuthPassword\s*\([^)]*\)[^{]*\{\s*return\s+\$this->(?:attributes\[['"](\w+)['"]\]|(\w+))""")
_AUTH_IDENTIFIER_RE = re.compile(
    r"""function\s+getAuthIdentifierName\s*\([^)]*\)[^{]*\{\s*return\s+['"](\w+)['"]""")
_RULE_KEY_RE = re.compile(r"""['"]([\w.*-]+)['"]\s*=>""")
_FIELD_RE = re.compile(r"^[A-Za-z_][\w.-]*$")
_PATH_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")

_LOGIN_WORDS = {"login", "signin", "sign-in", "authenticate"}
_LOGOUT_WORDS = {"logout", "signout", "sign-out"}
_CURRENT_USER_WORDS = {"me", "user", "current-user", "currentuser", "profile", "whoami"}
_CURRENT_USER_ACTIONS = {"me", "user", "currentuser", "getcurrentuser", "current", "profile", "whoami"}

_SYSTEM = (
    "You read the sign-in API of a Laravel backend for a single-page app. Answer with ONE JSON object "
    'and nothing else: {"identifier_field": "<login request field holding the e-mail or user name>", '
    '"password_field": "<login request field holding the password>", '
    '"token_path": "<dot path of the bearer access token in the login response>", '
    '"user_path": "<dot path of the signed-in user object in the login response; \\"\\" when the user '
    'fields sit at the top level; null when the login response carries no user>", '
    '"current_user_path": "<dot path of the user object in the current-user response; \\"\\" for the top '
    'level; null without a current-user route>", '
    '"user_name_field": "<dot path of the display name inside the user object, or null>", '
    '"user_email_field": "<dot path of the e-mail inside the user object, or null>", '
    '"refresh_token_path": "<dot path of the refresh token in the login response, or null>", '
    '"refresh_field": "<request field of the refresh route carrying the refresh token, or null>", '
    '"reason": "<one sentence>"}. '
    "Dot paths use the JSON keys exactly as the code returns them. A Laravel JsonResource is wrapped in a "
    'top-level "data" key unless the facts say wrapping is disabled; a plain array or response()->json() '
    "is never wrapped. Never invent a field the code does not show."
)


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------

def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    except OSError as exc:
        logger.debug("Unreadable %s: %s", path, exc)
        return ""


def _code(text: str) -> str:
    """*text* without PHP comments (string literals kept)."""
    return project_layout._PHP_COMMENT.sub(lambda m: m.group(1) or "", text)


def _uses(text: str) -> dict[str, str]:
    """Import aliases of *text*; trait ``use`` lines inside the class body are not imports."""
    declared = _CLASS_RE.search(text)
    header = text[:declared.start()] if declared else text
    return {alias or fq.rsplit("\\", 1)[-1]: fq for fq, alias in _USE_RE.findall(header)}


def _class_name(name: str, text: str) -> str:
    """The fully qualified class *name* means inside PHP source *text*."""
    if name.startswith("\\"):
        return name[1:]
    uses = _uses(text)
    first, _, rest = name.partition("\\")
    if first in uses:
        return uses[first] + (f"\\{rest}" if rest else "")
    namespace = _NAMESPACE_RE.search(text)
    return f"{namespace.group(1)}\\{name}" if namespace else name


def _psr4(backend: Path) -> list[tuple[str, str]]:
    """(namespace prefix, folder) pairs of composer.json, longest prefix first."""
    composer = project_layout._read_json(backend / "composer.json")
    autoload = composer.get("autoload") if isinstance(composer.get("autoload"), dict) else {}
    psr4 = autoload.get("psr-4") if isinstance(autoload.get("psr-4"), dict) else {}
    pairs = [(prefix, folder) for prefix, value in psr4.items() if isinstance(prefix, str)
             for folder in (value if isinstance(value, list) else [value]) if isinstance(folder, str)]
    return sorted(pairs or [("App\\", "app/")], key=lambda pair: -len(pair[0]))


def _class_path(backend: Path, fq: str) -> str | None:
    """The backend-relative file of class *fq*, None when it does not exist there."""
    for prefix, folder in _psr4(backend):
        if fq.startswith(prefix):
            rel = (Path(folder) / (fq[len(prefix):].replace("\\", "/") + ".php")).as_posix()
            if (backend / rel).is_file():
                return rel
    return None


def _strings(text: str) -> list[str]:
    return [a or b for a, b in _STRING_RE.findall(text)]


def _property(text: str, name: str) -> str | None:
    match = re.search(rf"(?:protected|public|private)\s+(?:static\s+)?(?:\??[\w|]+\s+)?\${name}\s*=\s*([^;]+);",
                      text)
    return match.group(1).strip() if match else None


def _literal(value: str | None) -> str | bool | None:
    if value is None:
        return None
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    strings = _strings(value)
    return strings[0] if strings else None


# ---------------------------------------------------------------------------
# Deterministic scan
# ---------------------------------------------------------------------------

def _model_class(backend: Path) -> str | None:
    """The authenticatable model: config/auth.php, else the one authenticatable class, else a known User path."""
    config = _code(_read(backend / "config" / "auth.php"))
    match = _CONFIG_MODEL_RE.search(config)
    if match:
        return _class_name(match.group(1), config)
    found = []
    for path in sorted(project_layout._walk_files(backend / "app")):
        if path.suffix != ".php":
            continue
        text = _code(_read(path))
        declared = _CLASS_RE.search(text)
        if declared and any(name in text for name in _AUTHENTICATABLE):
            found.append(_class_name(declared.group(1), text))
    users = [fq for fq in found if fq.rsplit("\\", 1)[-1] == "User"]
    if len(found) == 1 or len(users) == 1:
        return found[0] if len(found) == 1 else users[0]
    return next((fq for rel, fq in STANDARD_MODELS.items() if (backend / rel).is_file()), None)


def _model_facts(backend: Path, fq: str) -> dict:
    """Class, file and the authentication-relevant schema settings of model *fq*."""
    rel = _class_path(backend, fq)
    text = _code(_read(backend / rel)) if rel else ""
    table_args = _TABLE_ATTRIBUTE_RE.search(text)
    named: dict[str, str] = {}
    table = None
    if table_args:
        args = table_args.group(1)
        named = dict(re.findall(r"(\w+)\s*:\s*('[^']*'|\"[^\"]*\"|\w+)", args))
        positional = re.match(r"""\s*('[^']*'|"[^"]*")""", args)
        table = _literal(named.get("name") or (positional.group(1) if positional else None))
    table = _literal(_property(text, "table")) or table
    key = _literal(_property(text, "primaryKey")) or _literal(named.get("key"))
    key_type = _literal(_property(text, "keyType")) or _literal(named.get("keyType"))
    incrementing = _literal(_property(text, "incrementing"))
    timestamps = _literal(_property(text, "timestamps"))
    incrementing = _literal(named.get("incrementing")) if incrementing is None else incrementing
    timestamps = _literal(named.get("timestamps")) if timestamps is None else timestamps

    password = None
    for pattern in (_AUTH_PASSWORD_NAME_RE, _AUTH_PASSWORD_RE, _HASHED_CAST_RE):
        match = pattern.search(text)
        if match:
            password = next(group for group in match.groups() if group)
            break
    if password is None:
        hidden = _HIDDEN_PROPERTY_RE.search(text) or _HIDDEN_ATTRIBUTE_RE.search(text)
        password = next((name for name in _strings(hidden.group(1)) if "password" in name.lower()),
                        None) if hidden else None
    identifier = _AUTH_IDENTIFIER_RE.search(text)
    tokens = next((fq for fq in _uses(text).values() if fq.endswith("\\HasApiTokens")), "")
    return {
        "class": fq, "path": rel,
        "table": table if isinstance(table, str) else None,
        "primary_key": key if isinstance(key, str) else None,
        "key_type": key_type if isinstance(key_type, str) else None,
        "incrementing": incrementing if isinstance(incrementing, bool) else None,
        "timestamps": timestamps if isinstance(timestamps, bool) else None,
        "password_column": password or "password",
        "identifier": identifier.group(1) if identifier else (key if isinstance(key, str) else "id"),
        "token_trait": tokens,
    }


def _driver(backend: Path, model: dict | None) -> str:
    trait = (model or {}).get("token_trait", "")
    if trait.startswith("Laravel\\Sanctum\\"):
        return "sanctum"
    if trait.startswith("Laravel\\Passport\\"):
        return "passport"
    composer = project_layout._read_json(backend / "composer.json")
    packages = {name for key in ("require", "require-dev")
                for name in (composer.get(key) if isinstance(composer.get(key), dict) else {})}
    for package, driver in (("laravel/passport", "passport"), ("laravel/sanctum", "sanctum"),
                            ("tymon/jwt-auth", "jwt"), ("php-open-source-saver/jwt-auth", "jwt")):
        if package in packages:
            return driver
    drivers = [d for d in _GUARD_DRIVER_RE.findall(_code(_read(backend / "config" / "auth.php")))
               if d not in ("session", "eloquent", "database")]
    return drivers[0] if drivers else "session"


def _api_prefix(backend: Path) -> str:
    match = _API_PREFIX_RE.search(_code(_read(backend / "bootstrap" / "app.php")))
    return (match.group(1) if match else "api").strip("/")


def _api_route_files(backend: Path) -> list[str]:
    """routes/api.php and every route file in a routes/ subfolder, backend-relative."""
    routes = backend / "routes"
    return sorted(p.relative_to(backend).as_posix() for p in project_layout._walk_files(routes)
                  if p.suffix == ".php" and (p.parent != routes or p.name == "api.php"))


def _route_kind(method: str, uri: str, action: str | None) -> str | None:
    last = uri.rstrip("/").rsplit("/", 1)[-1].lower()
    name = (action or "").lower()
    if method == "post" and ("refresh" in last or "refresh" in name):
        return "refresh"
    if method in ("post", "delete") and (last in _LOGOUT_WORDS or name in ("logout", "signout")):
        return "logout"
    if method == "post" and (last in _LOGIN_WORDS or name in ("login", "signin", "authenticate")):
        return "login"
    if method == "get" and "{" not in uri and (last in _CURRENT_USER_WORDS or name in _CURRENT_USER_ACTIONS):
        return "current_user"
    return None


def _auth_routes(backend: Path, prefix: str) -> tuple[dict, list[str]]:
    """The first sign-in, current-user, logout and refresh route of the API route files, and their files."""
    found: dict[str, dict | None] = dict.fromkeys(_ROUTE_KINDS)
    files: list[str] = []
    for rel in _api_route_files(backend):
        for method, uri, controller, action in route_entries(_code(_read(backend / rel))):
            kind = _route_kind(method, uri, action)
            if kind and found[kind] is None:
                path = "/" + "/".join(part for part in (prefix, uri.strip("/")) if part)
                found[kind] = {"method": method.upper(), "uri": "/" + uri.strip("/"), "path": path,
                               "controller": controller, "action": action, "file": rel}
                if rel not in files:
                    files.append(rel)
    return found, files


def _login_fields(backend: Path, login: dict | None) -> tuple[dict | None, list[str]]:
    """The identifier/password fields the login action's FormRequest validates, and the files read."""
    controller = _class_path(backend, login["controller"]) if login and login["controller"] else None
    if not controller:
        return None, []
    text = _code(_read(backend / controller))
    signature = re.search(rf"function\s+{re.escape(login['action'] or '')}\s*\(\s*(\\?[\w\\]+)\s+\$", text)
    request = _class_path(backend, _class_name(signature.group(1), text)) if signature else None
    if not request:
        return None, [controller]
    rules = re.search(r"function\s+rules\s*\([^)]*\)[^{]*\{(.*?)\n\s*\}", _code(_read(backend / request)), re.S)
    keys = [k for k in _RULE_KEY_RE.findall(rules.group(1)) if "." not in k and "*" not in k] if rules else []
    passwords = [k for k in keys if "password" in k.lower()]
    others = [k for k in keys if k not in passwords]
    fields = ({"identifier_field": others[0], "password_field": passwords[0]}
              if len(passwords) == 1 and len(others) == 1 else None)
    return fields, [controller, request]


def _quoted_classes(backend: Path, controllers: list[str]) -> list[str]:
    """Request and Resource classes the auth controllers import, backend-relative."""
    found: list[str] = []
    for rel in controllers:
        for fq in _uses(_read(backend / rel)).values():
            if "\\Requests\\" in fq or "\\Resources\\" in fq:
                path = _class_path(backend, fq)
                if path and path not in found:
                    found.append(path)
    return found


def _wrapping(backend: Path) -> bool:
    """False when a service provider calls JsonResource::withoutWrapping()."""
    providers = backend / "app" / "Providers"
    return not any("withoutWrapping(" in _code(_read(p))
                   for p in project_layout._walk_files(providers) if p.suffix == ".php")


def _fingerprint(backend: Path, profile: dict) -> str:
    stable = {k: v for k, v in profile.items() if k not in ("status", "reason", "unresolved")}
    digest = hashlib.sha256(json.dumps(stable, sort_keys=True).encode())
    for rel in ["config/auth.php", *profile["sources"]]:
        digest.update(rel.encode() + b"\0" + hashlib.sha256(_read(backend / rel).encode()).digest())
    return digest.hexdigest()


def _non_standard_reasons(profile: dict) -> list[str]:
    model = profile["model"]
    if model is None:
        return ["no authenticatable model"]
    reasons = []
    if STANDARD_MODELS.get(model["path"] or "") != model["class"]:
        reasons.append(f"model {model['class']}")
    if model["table"] not in (None, "users"):
        reasons.append(f"table {model['table']}")
    if model["primary_key"] not in (None, "id"):
        reasons.append(f"primary key {model['primary_key']}")
    if model["key_type"] not in (None, "int") or model["incrementing"] is False:
        reasons.append("non-incrementing key")
    if model["timestamps"] is False:
        reasons.append("no timestamps")
    if model["password_column"] != "password":
        reasons.append(f"password column {model['password_column']}")
    if profile["driver"] not in _STANDARD_DRIVERS:
        reasons.append(f"{profile['driver']} tokens")
    login = profile["routes"]["login"]
    if login and login["controller"] != NESTI_AUTH_CONTROLLER:
        reasons.append(f"own sign-in route {login['method']} {login['path']}")
    return reasons


def _rust_starter_routes(backend: Path) -> dict:
    """
    The sign-in routes of Nesti's own Rust starter; every route None unless its default SPA wiring is
    provably right: starter src/app.rs (API prefix) and auth.rs unchanged, its UserResource intact, and
    the starter's own two route lines verbatim in api.rs, with no prefix, domain or block comment there.
    """
    routes: dict[str, dict | None] = dict.fromkeys(_ROUTE_KINDS)
    starter = starter_kit.RUST_TEMPLATES / "starter"
    if any(_read(backend / rel) != _read(starter / rel) for rel in ("src/app.rs", "src/http/handlers/auth.rs")):
        return routes
    resource = _read(starter / _RUST_RESOURCES)
    file = backend_preset.PRESETS["rust"].api_routes
    code = _read(backend / file)
    registered = {line for line in _read(starter / file).splitlines()
                  if any(f'"{uri}"' in line for uri, _ in _RUST_AUTH_ROUTES.values())}
    if (resource[resource.index("#[derive"):] not in _read(backend / _RUST_RESOURCES)
            or any(text in code for text in ("prefix(", "domain(", "/*"))
            or not registered <= set(code.splitlines())):
        return routes
    for kind, (uri, action) in _RUST_AUTH_ROUTES.items():
        routes[kind] = {"method": "POST", "uri": uri, "path": f"/api{uri}", "controller": None,
                        "action": action, "file": file}
    return routes


def _scan_rust(backend: Path) -> dict:
    """
    ``scan`` for a Laravel for Rust app: standard only while every file the starter kit replaces is
    still Nesti's own scaffold, so no Rust source is ever text-edited.  An app that already carries the
    unmodified starter sign-in is resolved but not standard: the kit would overwrite its merged routes.
    """
    standard = all((backend / rel).is_file() and (backend / rel).read_bytes() == source.read_bytes()
                   for rel, source in starter_kit.replaced_scaffold_files().items())
    path = "src/models/user.rs"
    model = {
        "class": "app::models::User", "path": path, "table": "users", "primary_key": "id", "key_type": "int",
        "incrementing": True, "timestamps": True, "password_column": "password", "identifier": "id",
        "token_trait": "",
    } if (backend / path).is_file() else None
    reason = "" if standard else "the application has its own code"
    routes = _rust_starter_routes(backend)
    resolved = standard or routes["login"] is not None
    profile = {
        "standard": standard, "status": "deterministic" if resolved else "unresolved", "reason": reason,
        "unresolved": "" if resolved else reason, "model": model,
        "driver": "tokens", "api_prefix": "api", "resource_wrapping": True,
        "routes": routes, "login_fields": None, "sources": [], "spa": None,
    }
    profile["fingerprint"] = _fingerprint(backend, profile)
    return profile


def scan(backend: Path) -> dict:
    """
    The deterministic authentication profile of the Laravel app in *backend*.

    result: {"standard", "status": "deterministic", "reason" (why it is not standard), "unresolved" (why
    the sign-in contract stays unknown, "" otherwise), "model": {class, path, table, primary_key,
    key_type, incrementing, timestamps, password_column, identifier, token_trait} | None, "driver",
    "api_prefix", "resource_wrapping", "routes": {login, current_user, logout, refresh: {method, uri,
    path, controller, action, file} | None}, "login_fields": {identifier_field, password_field} | None,
    "sources", "spa": None, "fingerprint"}.  A Laravel for Rust app is decided by ``_scan_rust``, never by
    an LLM.  A scan that fails is non-standard (the backend is never
    touched) and unresolved.
    """
    try:
        if backend_preset.detect(backend) == "rust":
            return _scan_rust(backend)
        fq = _model_class(backend)
        model = _model_facts(backend, fq) if fq else None
        prefix = _api_prefix(backend)
        routes, route_files = _auth_routes(backend, prefix)
        fields, login_files = _login_fields(backend, routes["login"])
        controllers = [c for c in dict.fromkeys(
            _class_path(backend, r["controller"]) for r in routes.values() if r and r["controller"]) if c]
        sources = list(dict.fromkeys([*route_files, *controllers, *login_files,
                                      *_quoted_classes(backend, controllers),
                                      *([model["path"]] if model and model["path"] else [])]))
        profile = {
            "standard": False, "status": "deterministic", "reason": "", "unresolved": "", "model": model,
            "driver": _driver(backend, model), "api_prefix": prefix, "resource_wrapping": _wrapping(backend),
            "routes": routes, "login_fields": fields, "sources": sources, "spa": None,
        }
        reasons = _non_standard_reasons(profile)
        profile["standard"], profile["reason"] = not reasons, "; ".join(reasons)
        profile["fingerprint"] = _fingerprint(backend, profile)
        return profile
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Authentication scan of %s failed: %s", backend, exc)
        return {"standard": False, "status": "unresolved", "reason": "scan failed",
                "unresolved": f"scan failed: {exc}", "model": None,
                "driver": "unknown", "api_prefix": "api", "resource_wrapping": True,
                "routes": dict.fromkeys(_ROUTE_KINDS), "login_fields": None, "sources": [], "spa": None,
                "fingerprint": ""}


# ---------------------------------------------------------------------------
# Sign-in contract (LLM) and the recorded profile
# ---------------------------------------------------------------------------

def _route_text(kind: str, route: dict) -> str:
    action = f" → {route['controller']}@{route['action']}" if route.get("controller") else ""
    return f"{kind.replace('_', ' ')} {route['method']} {route['path']}{action}"


def _llm_user(backend: Path, profile: dict) -> str:
    lines = [
        "Backend facts:",
        f"- API prefix: {'/' + profile['api_prefix'] if profile['api_prefix'] else 'none'}",
        "- JSON resources: " + ('wrapped in "data"' if profile["resource_wrapping"]
                                else "not wrapped (JsonResource::withoutWrapping() is called)"),
        "- Routes: " + "; ".join(_route_text(k, r) for k, r in profile["routes"].items() if r),
    ]
    if profile["login_fields"]:
        lines.append("- Login request fields (FormRequest rules): "
                     f"{profile['login_fields']['identifier_field']}, {profile['login_fields']['password_field']}")
    lines.append("\nFiles:")
    text, model = "\n".join(lines), (profile["model"] or {}).get("path")
    for rel in profile["sources"]:
        if rel == model:
            continue
        body = _read(backend / rel)
        block = f"\n--- {rel}\n{body[:_MAX_QUOTED_FILE_CHARS]}"
        if len(text) + len(block) > _MAX_QUOTED_CHARS:
            text += f"\n--- {rel} (omitted: prompt budget)"
            continue
        text += block
    return text


def _optional_path(data: dict, key: str, allow_root: bool) -> str | None:
    value = data.get(key)
    if value is None or (allow_root and value == ""):
        return value
    if not isinstance(value, str) or not _PATH_RE.match(value):
        allowed = 'a dot path, "" or null' if allow_root else "a dot path or null"
        raise ValueError(f"{key} must be {allowed}, got {value!r}")
    return value


def _validated(reply: str, profile: dict) -> dict:
    """The sign-in contract in *reply*; ValueError naming the first problem."""
    text = re.sub(r"```[a-zA-Z]*", "", reply or "")
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the reply")
    try:
        data, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    data = {**data, **(profile["login_fields"] or {})}
    for key in ("identifier_field", "password_field"):
        if not isinstance(data.get(key), str) or not _FIELD_RE.match(data[key]):
            raise ValueError(f"{key} must be a request field name, got {data.get(key)!r}")
    if not isinstance(data.get("token_path"), str) or not _PATH_RE.match(data["token_path"]):
        raise ValueError(f"token_path must be a dot path, got {data.get('token_path')!r}")
    contract = {
        "identifier_field": data["identifier_field"], "password_field": data["password_field"],
        "token_path": data["token_path"],
        "user_path": _optional_path(data, "user_path", True),
        "current_user_path": (_optional_path(data, "current_user_path", True)
                              if profile["routes"]["current_user"] else None),
        "user_name_field": _optional_path(data, "user_name_field", False),
        "user_email_field": _optional_path(data, "user_email_field", False),
        "refresh_token_path": _optional_path(data, "refresh_token_path", False),
        "refresh_field": _optional_path(data, "refresh_field", False) if profile["routes"]["refresh"] else None,
    }
    if contract["user_name_field"] is None and contract["user_email_field"] is None:
        raise ValueError("user_name_field and user_email_field are both null")
    return contract


def _first_line(exc: Exception) -> str:
    return (str(exc).splitlines() or [""])[0][:200]


def _ask(backend: Path, profile: dict, llm) -> tuple[dict | None, str]:
    """The sign-in contract from at most two planner calls; (None, why) when it stays unresolved."""
    user = _llm_user(backend, profile)
    try:
        reply = llm.generate_plan(_SYSTEM, user)
    except Exception as exc:  # pylint: disable=broad-except
        return None, f"sign-in contract lookup failed: {_first_line(exc)}"
    try:
        return _validated(reply, profile), ""
    except ValueError as exc:
        messages = [
            {"role": "user", "content": user},
            {"role": "assistant", "content": reply or ""},
            {"role": "user", "content": f"Invalid: {exc}. Reply with the corrected JSON object only."},
        ]
    try:
        reply = llm.generate_plan(_SYSTEM, user, messages=messages)
    except Exception as exc:  # pylint: disable=broad-except
        return None, f"sign-in contract lookup failed: {_first_line(exc)}"
    try:
        return _validated(reply, profile), ""
    except ValueError as exc:
        return None, f"invalid sign-in contract: {_first_line(exc)}"


def _record_file() -> Path:
    return project_layout.STATE_DIR / PROFILE_FILE_NAME


def load_record() -> dict | None:
    """The recorded profile of this installation, or None when absent or unreadable."""
    path = _record_file()
    return (project_layout._read_json(path) or None) if path.is_file() else None


def _save(profile: dict, backend_dir: str, resolved_by: str) -> None:
    state = project_layout.STATE_DIR
    state.mkdir(parents=True, exist_ok=True)
    record = {"schema": 1, "project": forge.identity(), "backend": backend_dir,
              "fingerprint": profile["fingerprint"], "status": profile["status"], "resolved_by": resolved_by,
              "resolved_at": project_layout._now(), "profile": profile}
    target = _record_file()
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    project_layout._adopt(target, state)


def _cached(profile: dict, backend_dir: str) -> dict | None:
    """The recorded sign-in contract for this very profile (same project, backend and fingerprint)."""
    record = load_record() or {}
    saved = record.get("profile") if isinstance(record.get("profile"), dict) else {}
    if (record.get("project") == forge.identity() and record.get("backend") == backend_dir
            and record.get("fingerprint") == profile["fingerprint"] and profile["fingerprint"]
            and record.get("status") in ("llm", "cached") and isinstance(saved.get("spa"), dict)):
        return saved["spa"]
    return None


def resolve(backend: Path, backend_dir: str, llm=None) -> dict:
    """
    The authentication profile of *backend* (the clone's *backend_dir*), recorded when non-standard.

    A standard profile and any Laravel for Rust app are returned as scanned.  Otherwise a recorded sign-in
    contract for the same fingerprint is reused (``cached``, no call); with
    *llm* given (the starter SPA is added), a backend without a sign-in route is
    ``unresolved`` at once and one with a route costs at most two planner calls
    (``llm``, or ``unresolved`` with the reason).  Without *llm* the status
    stays ``deterministic``.  Never raises.
    """
    profile = scan(backend)
    if profile["standard"] or profile["status"] == "unresolved" or backend_preset.detect(backend) == "rust":
        return profile
    try:
        cached = _cached(profile, backend_dir)
        if cached:
            return {**profile, "status": "cached", "spa": cached}
        resolved_by = "deterministic"
        if llm is not None and profile["routes"]["login"] is None:
            profile = {**profile, "status": "unresolved", "unresolved": "no sign-in route found"}
        elif llm is not None:
            contract, why = _ask(backend, profile, llm)
            if contract:
                resolved_by = str(getattr(llm, "last_planner_label", "") or "llm")
                profile = {**profile, "status": "llm", "spa": contract}
            else:
                profile = {**profile, "status": "unresolved", "unresolved": why}
        _save(profile, backend_dir, resolved_by)
    except Exception as exc:  # pylint: disable=broad-except
        logger.warning("Authentication profile of %s not recorded: %s", backend, exc)
    return profile


# ---------------------------------------------------------------------------
# Consumers: SPA wiring, prompt block, log summary
# ---------------------------------------------------------------------------

def spa_config(profile: dict | None) -> dict:
    """The starter SPA's sign-in wiring: the resolved contract, else Nesti's defaults (``DEFAULT_SPA``)."""
    spa = (profile or {}).get("spa")
    if not spa or (profile or {}).get("standard"):
        return json.loads(json.dumps(DEFAULT_SPA))
    routes = profile["routes"]
    current, logout = routes["current_user"], routes["logout"]
    return {
        "apiPrefix": "/" + profile["api_prefix"] if profile["api_prefix"] else "",
        "login": {"path": routes["login"]["uri"], "identifierField": spa["identifier_field"],
                  "passwordField": spa["password_field"], "tokenPath": spa["token_path"],
                  "userPath": spa["user_path"]},
        "currentUser": ({"path": current["uri"], "userPath": spa["current_user_path"]}
                        if current and spa["current_user_path"] is not None else None),
        "logout": {"path": logout["uri"], "method": logout["method"]} if logout else None,
        "user": {"nameField": spa["user_name_field"], "emailField": spa["user_email_field"]},
    }


def _model_text(model: dict) -> str:
    parts = []
    if model["table"]:
        parts.append(f"table {model['table']}")
    if model["primary_key"] or model["key_type"] or model["incrementing"] is False:
        key = f"primary key {model['primary_key'] or 'id'}"
        details = [d for d in (model["key_type"], "not incrementing" if model["incrementing"] is False else "") if d]
        parts.append(key + (f" ({', '.join(details)})" if details else ""))
    parts.append(f"password column {model['password_column']}")
    if model["timestamps"] is False:
        parts.append("no timestamps")
    return ", ".join(parts)


def _model_name(profile: dict) -> str:
    model = profile.get("model")
    return model["class"] if model else "no authenticatable model"


def _value(path: str | None) -> str:
    return "the top level" if path == "" else path or "-"


def prompt_block(profile: dict | None) -> str:
    """The prompts' authentication facts; "" for a standard (or absent) profile and for a Rust backend."""
    if not profile or profile.get("standard") or backend_preset.current().key == "rust":
        return ""
    model = profile.get("model")
    lines = [f"- Authenticatable model: {model['class']} ({model['path'] or 'file not found'}): {_model_text(model)}."
             if model else "- Authenticatable model: none found."]
    lines.append(f"- Tokens: {profile['driver']}.")
    prefix = profile["api_prefix"]
    lines.append(f"- API prefix: {'/' + prefix if prefix else 'none (routes/api.php is served at /)'}.")
    routes = [_route_text(k, r).replace(" → ", " via ") for k, r in profile["routes"].items() if r]
    lines.append("- Authentication routes: " + ("; ".join(routes) if routes else "no sign-in route found") + ".")
    spa = profile.get("spa")
    if spa:
        user = (f"user at {_value(spa['user_path'])}" if spa["user_path"] is not None
                else "no user in the login response")
        if spa["current_user_path"] is not None:
            user += f"; current-user response user at {_value(spa['current_user_path'])}"
        lines.append(
            f"- Sign-in contract: request {{{spa['identifier_field']}, {spa['password_field']}}}; access token at "
            f"{spa['token_path']}; {user} (name {_value(spa['user_name_field'])}, e-mail "
            f"{_value(spa['user_email_field'])})"
            + (f"; refresh token at {spa['refresh_token_path']}" if spa["refresh_token_path"] else "") + ".")
    lines.append(
        "- Follow this authentication: never add App\\Models\\User, a users table, a second sign-in route or "
        "another token package; backend tests and factories use this model and its columns, and the SPA signs "
        "in through the routes above.")
    return "\n".join(lines)


def summary(profile: dict) -> str:
    """One line for the run's ``AUTH:`` log line."""
    if profile.get("standard"):
        return f"standard {_model_name(profile)}"
    model = profile.get("model")
    login = profile["routes"]["login"]
    if login and login["action"] == _RUST_AUTH_ROUTES["login"][1]:
        text = f"Nesti starter {_model_name(profile)}"
    else:
        text = f"custom {model['class']} ({_model_text(model)})" if model else "custom: no authenticatable model"
    text += f", {profile['driver']}, " + (f"login {login['method']} {login['path']}" if login else "no sign-in route")
    if profile.get("unresolved"):
        text += f"; unresolved: {profile['unresolved']}"
    return text
