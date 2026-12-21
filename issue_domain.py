"""
issue_domain.py – which domains of a domain-split Laravel backend an issue changes.

A backend whose code lives in ``app/<Root>/<Domain>/…`` vertical slices (see
``project_layout._scan_backend``) must receive each change in its owning
domains.  ``detect`` decides deterministically: every domain stated in the
issue plus every domain owning a route the issue names (each route owned by
exactly one domain).  ``classify`` then lets the planner LLM (passed in; this
module never calls a provider itself) pick, and its answer counts only when
exactly one domain is plausible.  A uniform edit applied across the whole
codebase (``codebase_wide``: "rename … across the entire codebase",
"replace … project-wide", "rename … everywhere", …), or one the planner marks
so in its classification reply, needs no domain at all and is never asked.

Question protocol: when nothing decides, Nesti posts one note
"Which domain is this request for?" listing the domains, carrying a hidden
``NESTI_DOMAIN_QUESTION_V1`` marker with the options, and pauses the issue.
``reconcile`` resumes it once a human reply names one or more options, and asks
again once per unmatched reply.  The same protocol carries the greenfield
scaffold question (``SCAFFOLD_QUESTION``, ``NESTI_SCAFFOLD_QUESTION_V1``): an
empty target repository is asked which API skeleton to create, and only a
reply naming exactly one option answers it.  Each ``Question`` spec holds a
kind's marker, wording and answer rule; every function takes one.

Trust rule: only notes authored by Nesti's own forge user count as questions,
and only notes the forge client marks ``trusted``, by anyone else and newer
than the latest question, count as answers.  A pause without a Nesti question
is never lifted here.
"""

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import forge
import frontend_preset
import project_layout
from issue_scope import _not_negated

logger = logging.getLogger(__name__)

QUESTION_MARKER = "NESTI_DOMAIN_QUESTION_V1"
QUESTION = "Which domain is this request for?"
_URL_RE = re.compile(r"https?://\S+")
_TOKENS = re.compile(r"""
  (?P<comment>//[^\n]*|\#(?!\[)[^\n]*|/\*.*?\*/)
| (?:Route::|->)\s*(?P<method>prefix|get|post|put|patch|delete|options|any|match|resource|apiResource)\s*\(\s*(?:\[[^\]]*\]\s*,\s*)?(?P<q>['"])(?P<uri>[^'"]*)(?P=q)
| (?P<string>'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")
| (?P<group>->\s*group\s*\(\s*(?:static\s+)?function\b[^{;]*\{)
| (?P<open>\{)
| (?P<close>\})
| (?P<end>;)
""", re.S | re.X)
_USE_RE = re.compile(r"^\s*use\s+\\?([\w\\]+?)(?:\s+as\s+(\w+))?\s*;", re.M)
_ACTION_RE = re.compile(r"\\?([A-Za-z_][\w\\]*)::class(?:\s*,\s*['\"](\w+)['\"])?")
_ROUTE_PATH_RE = re.compile(r"(?<![\w.:/\\-])/[\w{}:.-]+(?:/[\w{}:.-]+)*")
# A route-like hit whose last segment carries a letter-led extension (optionally a stack trace's
# :line[:col]) names a file; version segments (/api/v1.0) and parameters (/members/{id}) stay routes.
_FILE_SUFFIX_RE = re.compile(r"\.[A-Za-z][\w-]*(?::\d+)*$")
# A path token with a known extension, or a lowercase dotfile (.gitignore, .env.example); route paths and URLs never match.
_FILE_TARGET_PATTERN = r"""
(?<![\w./\\-])(?:[\w.-]+/)*
(?: \.[a-z][\w-]*(?:\.[\w-]+)*
  | [\w-]+(?:\.[\w-]+)*\.(?i:php|vue|%sjs|mjs|cjs|ts|json|md|css|scss|html|xml|ya?ml|txt|lock|ini|toml|neon|sh|dist|example)
)(?![\w/-]|\.\w)
"""
_FILE_TARGET_RE = re.compile(_FILE_TARGET_PATTERN % "", re.X)
_REACT_FILE_TARGET_RE = re.compile(_FILE_TARGET_PATTERN % "tsx|jsx|", re.X)
_FILE_TARGET_RES = {"react-mantine": _REACT_FILE_TARGET_RE}
_LARAVEL_DIR_RE = re.compile(r"(?:^|/)(?:app|bootstrap|config|database|lang|public|resources|routes|tests)/")

# Separators are mutually exclusive (comma / "and" / bare whitespace), so a long gap cannot backtrack exponentially.
_NUMBERS_RE = re.compile(r"\s*\d+[.)]?(?:(?:\s*,\s*|\s+and\s+|\s+)\d+[.)]?)*\s*(?:,\s*)?", re.I)
# A closed list of whole-codebase nouns, each ending its phrase (punctuation, end of text or a clause
# word), so "across the entire Members domain", "in the full project list" or "across the project
# tasks" never match.
_WHOLE = r"(?:code[\s-]?base|source\s+code|project|repo(?:sitory)?)"
_PHRASE_END = r"(?=\s*(?:[.,;:!?)\"'`]|$|(?:and|or|but|so|to|with|for|as|including|except)\b))"
_WHOLE_SCOPE = rf"(?:(?:the|this|our)\s+)?(?:(?:entire|whole|full|complete)\s+)?{_WHOLE}{_PHRASE_END}"
_EVERY_FILE = rf"(?:every|all(?:\s+the)?)\s+files?{_PHRASE_END}"
_CODEBASE_WIDE_RE = re.compile(rf"""
  \b(?:in|within|over)\s+(?:(?:the|this|our)\s+)?(?:entire|whole|full|complete)\s+{_WHOLE}{_PHRASE_END}
| \b(?:across|throughout|all\s+over)\s+{_WHOLE_SCOPE}
| \b(?:code[\s-]?base|project|repo(?:sitory)?)[\s-]wide\b
| \beverywhere(?:{_PHRASE_END}|\s+in\s+{_WHOLE_SCOPE})
| \bin\s+{_EVERY_FILE}
""", re.I | re.M | re.X)
# A codebase-wide scope counts only in a clause that carries a uniform-edit verb and no new-work verb.
_EDIT_VERB_RE = re.compile(
    r"\b(?:replace|rename|change|update|remove|delete|rewrite|swap|reformat"
    r"|fix\s+(?:(?:a|the|all|every)\s+)?typos?)\b", re.I)
_NEW_WORK_RE = re.compile(r"\b(?:add|create|implement|build|introduce|make\s+(?:an?\s+)?new)\b", re.I)
# "replace all occurrences of X" counts only when no narrower "in/within …" scope follows in its clause.
_ALL_OCCURRENCES_RE = re.compile(
    r"\b(?:replace|rename|change|update|remove|delete|rewrite|swap)\s+(?:every|all(?:\s+the)?)\s+"
    r"(?:occurrences?|instances?|usages?|uses|references?|mentions?)\s+of\b", re.I)
_SCOPE_WORD_RE = re.compile(r"\b(?:in|within|inside|under)\s+", re.I)
_WHOLE_SCOPE_RE = re.compile(rf"{_WHOLE_SCOPE}|{_EVERY_FILE}", re.I | re.M)
_CLAUSE_END_RE = re.compile(r"[.;!?](?!\w)|\n")
_QUOTED_RE = re.compile(r"\"[^\"\n]*\"|`[^`\n]*`|(?<!\w)'[^'\n]*'(?!\w)")
_CLASSIFY_SYSTEM = (
    "You decide which backend domain of a Laravel application a %s issue changes. The backend "
    "splits its code into the domains the user lists. Answer with ONE JSON object and nothing else: "
    '{"domains": ["<name>", ...], "codebase_wide": false, "reason": "<one sentence>"}. List every domain '
    "the requested backend change could plausibly belong to, with names exactly as listed: several when it "
    "fits more than one, none when no listed domain fits. Never pick a single domain you are unsure of. "
    "Set codebase_wide to true only when the request applies one uniform change across the whole codebase "
    "regardless of domain, such as renaming or replacing a term everywhere or reformatting every file; "
    "never for a new feature, endpoint, model or behaviour change."
)


# ---------------------------------------------------------------------------
# Route parsing
# ---------------------------------------------------------------------------


def _file_target_re() -> re.Pattern[str]:
    """The file-target pattern for the active frontend preset's component files."""
    return _FILE_TARGET_RES.get(frontend_preset.current().key, _FILE_TARGET_RE)


def _join(*parts: str) -> str:
    return "/".join(p.strip("/") for p in parts if p.strip("/"))


def route_entries(text: str) -> list[tuple[str, str, str | None, str | None]]:
    """
    Every route of one route file: ``(method, uri, controller, action)``.

    *controller* is the fully qualified class of a ``[X::class, 'm']`` or
    invokable ``X::class`` action (``use`` aliases resolved; None for a
    closure), *action* its method (``__invoke`` when invokable).  Prefixes of
    ``Route::prefix(…)->group`` chains are joined into *uri*.
    """
    # shortcut: array-style Route::group(['prefix' => …]) and named arguments are not followed; extend the tokenizer when a project uses them.
    uses = {alias or fq.rsplit("\\", 1)[-1]: fq for fq, alias in _USE_RE.findall(text)}
    routes: list[tuple[str, str, str | None, str | None]] = []
    stack, chain = [""], ""
    for m in _TOKENS.finditer(text):
        kind = m.lastgroup
        if m.group("method"):
            uri = m.group("uri")
            if m.group("method") == "prefix":
                chain = _join(chain, uri)
                continue
            stop = text.find(";", m.end())
            action = _ACTION_RE.search(text, m.end(), stop if stop >= 0 else len(text))
            fq = method = None
            if action:
                name = action.group(1)
                fq = name.lstrip("\\") if "\\" in name else uses.get(name)
                method = action.group(2) or "__invoke"
            routes.append((m.group("method"), _join(stack[-1], chain, uri), fq, method if fq else None))
        elif kind == "group":
            stack.append(_join(stack[-1], chain))
            chain = ""
        elif kind == "open":
            stack.append(stack[-1])
        elif kind == "close":
            if len(stack) > 1:
                stack.pop()
        elif kind == "end":
            chain = ""
    return routes


def _route_owners(text: str, root: str, names: list[str]) -> list[tuple[str, set[str]]]:
    """Every route URI of one route file with the domains owning its action."""
    uses = {alias or fq.rsplit("\\", 1)[-1]: fq for fq, alias in _USE_RE.findall(text)}
    domain_re = re.compile(rf"App\\{re.escape(root)}\\(\w+)\\")

    def domain_of(fq: str) -> str | None:
        match = domain_re.match(fq.lstrip("\\"))
        return match.group(1) if match and match.group(1) in names else None

    file_owners = {d for d in map(domain_of, uses.values()) if d}
    file_owners |= {d for d in domain_re.findall(text) if d in names}
    return [(uri, {d for d in [domain_of(fq)] if d} if fq else set(file_owners))
            for _, uri, fq, _ in route_entries(text)]


def _segments(path: str) -> list[str]:
    return ["{}" if s[:1] in "{:" else s for s in path.lower().strip("/").split("/") if s]


def _route_owner(path: str, routes: list) -> tuple[set[str], bool]:
    """(domains owning *path*, whether it matches a route outside every domain)."""
    segs = _segments(path)
    parsed = [(_segments(uri), set(owners)) for uri, owners in routes]
    # drop strips a leading api/ or v1/ the route files do not carry.
    for drop in range(min(2, len(segs) - 1) + 1):
        wanted = segs[drop:]
        best, owners, unowned = 0, set(), False
        for route_segs, route_owners in parsed:
            shared = 0
            for a, b in zip(wanted, route_segs):
                if a != b:
                    break
                shared += 1
            if shared and shared >= best:
                if shared > best:
                    best, owners, unowned = shared, set(), False
                owners |= route_owners
                unowned = unowned or not route_owners
        if best:
            return owners, unowned
    return set(), True


def _name_pattern(name: str) -> str:
    parts = re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z0-9]+", name) or [name]
    return r"(?<![^\W_])" + r"[\s_-]*".join(map(re.escape, parts)) + r"(?![^\W_])"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DomainDecision:
    """The deterministic domain decision for one issue."""

    domains: tuple[str, ...]  # decided domains, () = undecided
    ask: bool            # evidence conflicts or points outside every domain: ask now
    basis: str           # reason, for the DOMAIN: log line


def domain_catalog(backend: Path) -> dict | None:
    """The domains of *backend* with their routes and classes; None without a domain architecture."""
    scan = project_layout._scan_backend(backend)
    root = scan["domain_root"]
    if not root:
        return None
    names = [d["name"] for d in scan["domains"]]
    base = backend.resolve()
    routes: list[tuple[str, set[str]]] = []
    files: dict[str, list[tuple[str, set[str]]]] = {}
    for path in sorted((backend / "routes").rglob("*.php")):
        try:
            if not path.is_file() or not path.resolve().is_relative_to(base):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parsed = _route_owners(text, root, names)
        files[path.relative_to(backend).as_posix()] = parsed
        routes += parsed
    domains = []
    for name in names:
        folder = backend / "app" / root / name
        domains.append({
            "name": name,
            "route_files": sorted(f for f, parsed in files.items()
                                  if any(owners == {name} for _, owners in parsed)),
            "uris": sorted(uri for uri, owners in routes if name in owners)[:20],
            "classes": sorted(f.stem for f in project_layout._walk_files(folder)
                              if f.suffix == ".php")[:20],
        })
    file_owners = {f: sorted({o for _, owners in parsed for o in owners}
                             | ({""} if any(not owners for _, owners in parsed) else set()))
                   for f, parsed in files.items()}
    return {"root": root, "layers": scan["common_layers"], "domains": domains,
            "routes": [[uri, sorted(owners)] for uri, owners in routes], "file_owners": file_owners}


def route_paths(text: str) -> list[str]:
    """Route-like paths named in *text* (URLs and file names excluded), in order."""
    found: list[str] = []
    for hit in _ROUTE_PATH_RE.findall(_URL_RE.sub(" ", text)):
        hit = hit.rstrip(".:")
        if hit and not _FILE_SUFFIX_RE.search(hit) and hit not in found:
            found.append(hit)
    return found


def detect(subject: str, description: str, catalog: dict) -> DomainDecision:
    """Decide the domains: every one stated in the issue plus the owner of each route it names."""
    text = _URL_RE.sub(" ", f"{subject}\n{description}")
    root = re.escape(catalog["root"])
    names = [d["name"] for d in catalog["domains"]]
    stated = []
    for name in names:
        n, p = re.escape(name), _name_pattern(name)
        pattern = rf"app/{root}/{n}(?!\w)|App\\{root}\\{n}(?!\w)|\bdomain\s*[:=]\s*{p}|{p}\s+domain\b"
        if re.search(pattern, text, re.I):
            stated.append(name)
    paths = route_paths(text)
    owners = set(stated)
    for path in paths:
        found, unowned = _route_owner(path, catalog["routes"])
        if unowned:
            return DomainDecision((), True, f"route {path} belongs to no domain")
        if len(found) > 1:
            ordered = [n for n in names if n in found]
            return DomainDecision((), True, f"route {path} belongs to several domains: {', '.join(ordered)}")
        owners |= found
    if owners:
        basis = "; ".join(["stated in the issue"] * bool(stated) + ["route " + ", ".join(paths)] * bool(paths))
        return DomainDecision(tuple(n for n in names if n in owners), False, basis)
    return DomainDecision((), False, "no route or domain named in the issue")


def file_targets(subject: str, description: str, catalog: dict) -> list[str]:
    """Explicit file targets the issue names when they alone show no domain is involved; [] otherwise."""
    decision = detect(subject, description, catalog)
    if decision.domains or decision.ask:
        return []
    text = _URL_RE.sub(" ", f"{subject}\n{description}")
    in_root = re.compile(rf"(?:^|/)app/{re.escape(catalog['root'])}/", re.I)
    owned = [f for f, owners in catalog["file_owners"].items() if any(owners)]
    found: list[str] = []
    for match in _file_target_re().finditer(text):
        target = match.group(0)
        if not _not_negated(text, match.start()):
            continue
        if "/" not in target and target.lower().endswith(".js") and target[:1].isupper():
            continue  # Vue.js, Node.js: framework names, not files
        if (in_root.search(target) or any(target == f or target.endswith("/" + f) for f in owned)
                or (target.lower().endswith(".php") and not _LARAVEL_DIR_RE.search(target))):
            return []  # inside a domain, or a bare/partial PHP path that may be
        if target not in found:
            found.append(target)
    return found


def codebase_wide(subject: str, description: str, catalog: dict) -> bool:
    """
    True when one clause of the issue applies a uniform edit (rename, replace, …)
    across the whole codebase, the issue asks for no new work (add, create, …)
    and names no domain or route.  Quoted terms are ignored.
    """
    decision = detect(subject, description, catalog)
    if decision.domains or decision.ask:
        return False
    text = _QUOTED_RE.sub(" ", _URL_RE.sub(" ", f"{subject}\n{description}"))
    if _NEW_WORK_RE.search(text):
        return False
    for clause in _CLAUSE_END_RE.split(text):
        if not _EDIT_VERB_RE.search(clause):
            continue
        if any(_not_negated(clause, m.start()) for m in _CODEBASE_WIDE_RE.finditer(clause)):
            return True
        # An "all occurrences of" hit counts only after the clause's last narrower "in/within …" scope.
        narrow = max((s.start() for s in _SCOPE_WORD_RE.finditer(clause)
                      if not _WHOLE_SCOPE_RE.match(clause, s.end())), default=-1)
        if any(m.end() > narrow and _not_negated(clause, m.start()) for m in _ALL_OCCURRENCES_RE.finditer(clause)):
            return True
    return False


def classify(subject: str, description: str, catalog: dict, llm) -> tuple[list[str], str, bool]:
    """
    The domains the planner LLM finds plausible for the issue, its reason, and
    whether it marked the request as one uniform change across the whole codebase.
    """
    names = [d["name"] for d in catalog["domains"]]
    lines = [f"Domains under app/{catalog['root']}/:"]
    for d in catalog["domains"]:
        lines.append(f"- {d['name']}: routes {', '.join(d['uris'][:12]) or 'none'}; "
                     f"classes {', '.join(d['classes'][:12]) or 'none'}")
    unowned = [uri for uri, owners in catalog["routes"] if not owners][:20]
    lines.append(f"Routes outside every domain: {', '.join(unowned) or 'none'}")
    user = "\n".join(lines) + f"\n\n{forge.term('forge')} issue: {subject}\n{description}"
    try:
        reply = llm.generate_plan(_CLASSIFY_SYSTEM % forge.term("forge"), user)
    except Exception as exc:  # pylint: disable=broad-except
        return [], f"classification failed: {exc}", False
    match = re.search(r"\{.*\}", reply or "", re.S)
    try:
        data = json.loads(match.group(0)) if match else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    raw = data.get("domains")
    wanted = {x.casefold() for x in (raw if isinstance(raw, list) else []) if isinstance(x, str)}
    return ([n for n in names if n.casefold() in wanted], str(data.get("reason") or "")[:200],
            data.get("codebase_wide") is True)


def selection(catalog: dict, names: list[str]) -> dict:
    """The IssueState ``domain`` value for the chosen *names* ([] = not chosen: nothing is filtered)."""
    selected = [d["name"] for d in catalog["domains"] if d["name"] in names]
    route_files = sorted({f for d in catalog["domains"] if d["name"] in selected for f in d["route_files"]})
    foreign = sorted(f for f, owners in catalog["file_owners"].items()
                     if selected and owners and "" not in owners and not set(owners) & set(selected))
    return {"root": catalog["root"], "layers": catalog["layers"],
            "names": [d["name"] for d in catalog["domains"]],
            "selected": selected, "route_files": route_files, "foreign_route_files": foreign}


@dataclass(frozen=True)
class Question:
    """One kind of Nesti question note: its hidden marker, wording and answer rule."""

    name: str            # "domain" | "scaffold", for log and error text
    marker: str          # hidden HTML-comment marker carrying the options
    text: str            # first line of the note
    reply: str           # reply instruction under the options
    retry: str           # line added when the question is asked again
    single: bool         # an answer must name exactly one option


DOMAIN_QUESTION = Question(
    "domain", QUESTION_MARKER, QUESTION, "Reply with the names or numbers of one or more options.",
    "_The previous reply did not match any option._", False)
SCAFFOLD_QUESTION = Question(
    "scaffold", "NESTI_SCAFFOLD_QUESTION_V1",
    "Your project's git repository target appears to be empty. Please add your code if you have any. "
    "If you are starting from scratch, which of these would you like for the API?",
    "Reply with the name or number of one option.",
    "_The previous reply did not name exactly one option._", True)
QUESTIONS = (DOMAIN_QUESTION, SCAFFOLD_QUESTION)
# Scaffold option → the variant tool_laravel_bootstrap builds; insertion order = option numbers.
SCAFFOLD_VARIANTS = {
    "Laravel - default blank project": "default",
    "Laravel - domain focused blank project": "domain",
}


def format_question(options: list[str], retry: bool = False, question: Question = DOMAIN_QUESTION) -> str:
    """The *question* note listing *options*, with the hidden marker."""
    lines = [question.text, ""]
    lines += [f"{i}. `{name}`" for i, name in enumerate(options, 1)]
    lines += ["", question.reply]
    if retry:
        lines.append(question.retry)
    lines += ["", f"<!-- {question.marker} {json.dumps(options, ensure_ascii=False)} -->"]
    return "\n".join(lines)


def question_options(body: str, question: Question = DOMAIN_QUESTION) -> list[str] | None:
    """The options of a Nesti *question* note, else None."""
    try:
        match = re.search(rf"<!-- {question.marker} (\[.*?\]) -->", body or "", re.S)
        options = json.loads(match.group(1)) if match else None
    except Exception:  # pylint: disable=broad-except
        return None
    if isinstance(options, list) and options and all(isinstance(o, str) and o for o in options):
        return options
    return None


def parse_answer(body: str, options: list[str], question: Question = DOMAIN_QUESTION) -> list[str]:
    """
    The options a human reply names (a bare list of numbers, else names); [] when none, out of
    range, or more than one for a single-choice *question*.
    """
    text = re.sub(r"<!--.*?-->", " ", body or "", flags=re.S)
    text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))
    text = text.replace("`", " ").replace("*", " ")
    if _NUMBERS_RE.fullmatch(text):
        numbers = {int(n) for n in re.findall(r"\d+", text)}
        if not all(1 <= n <= len(options) for n in numbers):
            return []
        chosen = [o for i, o in enumerate(options, 1) if i in numbers]
    else:
        chosen = [o for o in options if re.search(_name_pattern(o), text, re.I)]
    return [] if question.single and len(chosen) > 1 else chosen


def answer(notes: list[dict], user_id: int, options: list[str], question: Question = DOMAIN_QUESTION) -> list[str]:
    """The options the newest matching human reply to Nesti's latest *question* names, else []."""
    questions = [n for n in notes
                 if n.get("author_id") == user_id and question_options(n.get("body") or "", question) is not None]
    if not questions:
        return []
    question_id = max(n["id"] for n in questions)
    replies = sorted((n for n in notes
                      if n.get("trusted") is True and n.get("author_id") != user_id and n["id"] > question_id),
                     key=lambda n: n["id"], reverse=True)
    for note in replies:
        chosen = parse_answer(note.get("body") or "", options, question)
        if chosen:
            return chosen
    return []


def ask(client, iid: int, options: list[str], question: Question = DOMAIN_QUESTION) -> None:
    """Post *question* on *iid* and pause it. Raises RuntimeError."""
    client.post_note(iid, format_question(options, question=question))
    if not client.pause_issue(iid):
        raise RuntimeError(f"issue #{iid} was not paused after the {question.name} question")


def _asked(body: str) -> tuple[Question, list[str]] | None:
    """The kind and options of a Nesti question note, else None."""
    for question in QUESTIONS:
        options = question_options(body, question)
        if options is not None:
            return question, options
    return None


def _self_reply(mine: list[dict]) -> dict | None:
    """
    The newest note by the token's own account answering its latest open question, else None.

    Nesti's own notes carry a marker comment or name Nesti; anything else naming an option is a human
    reply posted with Nesti's token, which ``answer`` can never accept.
    """
    questions = [(n, _asked(n.get("body") or "")) for n in mine]
    questions = [(n, asked) for n, asked in questions if asked is not None]
    if not questions:
        return None
    latest, (question, options) = max(questions, key=lambda pair: pair[0]["id"])
    for note in sorted(mine, key=lambda n: n["id"], reverse=True):
        body = note.get("body") or ""
        if note["id"] <= latest["id"]:
            return None
        if "<!--" not in body and "nesti" not in body.lower() and parse_answer(body, options, question):
            return note
    return None


def reconcile(client) -> dict:
    """
    Resume answered domain and scaffold questions, re-ask unmatched replies, report the waiting ones
    and the replies posted with Nesti's own token (``self_replies``), which never resume an issue.
    """
    summary: dict = {"resumed": [], "asked": [], "waiting": [], "errors": [], "self_replies": []}
    issues = client.list_issues(state="opened", labels=[client.issue_label, client.pause_label])
    if not issues:
        return summary
    user_id = client.current_user_id()
    for issue in issues:
        iid = issue["iid"]
        try:
            notes = client.list_notes(iid)
            mine = [n for n in notes if n.get("author_id") == user_id]
            latest = max(mine, key=lambda n: n["id"]) if mine else None
            asked = _asked(latest.get("body") or "") if latest else None
            if asked is None:
                own = _self_reply(mine)
                if own is not None:
                    summary["self_replies"].append(
                        {"issue_id": iid, "note_id": own["id"], "author": own.get("author")})
                continue
            question, options = asked
            if not any(n.get("trusted") is True and n.get("author_id") != user_id and n["id"] > latest["id"]
                       for n in notes):
                summary["waiting"].append(iid)
            elif answer(notes, user_id, options, question):
                # shortcut: a manual pause added between this resume and the claim is lifted again while the question is still Nesti's latest note; mark the question answered if that ever matters.
                if not client.resume_issue(iid):
                    raise RuntimeError("resume was not verified")
                summary["resumed"].append(iid)
            else:
                client.post_note(iid, format_question(options, retry=True, question=question))
                summary["asked"].append(iid)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning("Question reconcile failed for issue #%s: %s", iid, exc)
            summary["errors"].append({"issue_id": iid, "error": str(exc)})
    return summary
