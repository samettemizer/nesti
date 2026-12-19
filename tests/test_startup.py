"""Startup regressions; Linux images with FASTEMBED_CACHE_PATH also check real embedding memory."""

import hashlib
import io
import logging
import os
import signal
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# Importing the CLI must not load operator credentials or construct the engine.
with (
    patch("dotenv.load_dotenv"),
    patch.dict(sys.modules, {"task_engine": SimpleNamespace(TaskEngine=Mock())}),
):
    import main as startup

import embedding
from scripts import index_skills

logger = logging.getLogger(__name__)
passed_checks = 0
_closed: list[str] = []
_handlers: dict[int, object] = {}


def check(condition: bool, label: str) -> None:
    """Fail immediately, matching the offline graph smoke suite."""
    global passed_checks
    assert condition, f"FAILED: {label}"
    passed_checks += 1
    print(f"  ✓ {label}")


def _run_startup(
    *, enabled: str | None = None, index_status: int = 0,
    index_error: Exception | None = None, ready_error: Exception | None = None,
    loop: bool = False, app_mode: str | None = None, frontend: str | None = None,
    owner_login: str | None = None, owner_error: Exception | None = None,
    terminate: bool = False,
) -> tuple[list[str], int | None]:
    events: list[str] = []
    _closed.clear()
    _handlers.clear()

    def ready() -> None:
        events.append("ready")
        if ready_error:
            raise ready_error

    def index(argv: list[str]) -> int:
        assert argv == [], "startup must use the ordinary hash-based index command"
        events.append("index")
        if index_error:
            raise index_error
        return index_status

    def poll() -> bool:
        events.append("poll")
        if terminate:
            _handlers[signal.SIGTERM](signal.SIGTERM, None)
        if loop:
            raise KeyboardInterrupt
        return True

    def engine(poll_interval: int) -> SimpleNamespace:
        assert poll_interval == (60 if loop else 0), "loop mode passes its poll interval; a single run passes 0"
        events.append("engine")
        return SimpleNamespace(run_once=poll, close=lambda: _closed.append("close"))

    environment = {} if enabled is None else {"NESTI_MEMORY_ENABLED": enabled}
    if app_mode is not None:
        environment["NESTI_APP_MODE"] = app_mode
    if frontend is not None:
        environment["NESTI_FRONTEND"] = frontend
    owner_client = SimpleNamespace(
        project_path="acme/shop",
        personal_owner_login=Mock(return_value=owner_login, side_effect=owner_error),
    )
    with (
        patch.object(startup.forge, "issue_client", return_value=owner_client),
        patch.dict(os.environ, environment, clear=True),
        patch.object(embedding, "_EMBEDDER", None),
        patch.dict(sys.modules, {"task_engine": SimpleNamespace(TaskEngine=engine)}),
        patch.object(sys, "argv", ["main.py", *(["--loop"] if loop else [])]),
        patch.object(startup, "_setup_logging"),
        patch.object(startup.signal, "signal", side_effect=_handlers.__setitem__),
        patch.object(startup, "_wait_for_qdrant", side_effect=ready),
        patch.object(startup, "_prepare_project"),
        patch.object(startup.logger, "exception"),
        patch.object(index_skills, "main", side_effect=index),
    ):
        try:
            startup.main()
        except SystemExit as exc:
            return events, exc.code
    return events, None


check(_run_startup() == (["ready", "index", "engine", "poll"], 0),
      "default-enabled startup indexes before engine construction and polling")
check(_run_startup(loop=True) == (["ready", "index", "engine", "poll"], None),
      "loop startup indexes once before its first poll")
check(_closed == ["close"] and _handlers.get(signal.SIGTERM) is startup._terminate,
      "a loop interrupted by Ctrl-C closes the engine (releasing its lease); SIGTERM is handled")
check(_run_startup() == (["ready", "index", "engine", "poll"], 0) and _closed == ["close"],
      "a single run closes the engine before it exits")
for loop in (False, True):
    check(_run_startup(loop=loop, terminate=True) == (["ready", "index", "engine", "poll"], 143)
          and _closed == ["close"],
          f"SIGTERM during a run exits 143 and still closes the engine (loop={loop})")
for loop in (False, True):
    for options in ({"index_status": 1}, {"index_error": RuntimeError("index failed")}):
        check(_run_startup(loop=loop, **options) == (["ready", "index"], 1),
              f"index failure exits nonzero without constructing or polling engine (loop={loop})")
check(_run_startup(ready_error=RuntimeError("Qdrant not ready"), loop=True)
      == (["ready"], 1), "readiness failure stops before indexing and polling")
for disabled in ("0", "false", "no", "off", " FALSE "):
    check(_run_startup(enabled=disabled) == (["engine", "poll"], 0),
          f"memory disabled ({disabled!r}) skips readiness and indexing")
for mode in ("api", "spa", ""):
    check(_run_startup(app_mode=mode) == (["ready", "index", "engine", "poll"], 0),
          f"NESTI_APP_MODE={mode!r} starts normally")
check(_run_startup(app_mode="website", loop=True) == ([], 1),
      "an invalid NESTI_APP_MODE is a configuration error: exit 1 before indexing and polling")
check(_run_startup(frontend="angular", loop=True) == ([], 1),
      "an invalid NESTI_FRONTEND is a configuration error: exit 1 before indexing and polling")
with patch.object(startup.logger, "info") as _info:
    _started = _run_startup(frontend=" React-Mantine ")
check(_started == (["ready", "index", "engine", "poll"], 0)
      and call("Frontend preset: %s (NESTI_FRONTEND).", "react-mantine") in _info.call_args_list,
      "NESTI_FRONTEND=react-mantine starts normally and logs its frontend preset")


# A personal owner token is warned about once; anyone else's token, or a failed lookup, is not.
for loop in (False, True):
    _code = None if loop else 0
    with patch.object(startup.logger, "warning") as warning:
        _started = _run_startup(loop=loop, owner_login="alice")
    _lines = [c.args[0] % c.args[1:] for c in warning.call_args_list]
    check(_started == (["ready", "index", "engine", "poll"], _code) and len(_lines) == 1
          and "alice owns acme/shop" in _lines[0] and "dedicated bot account" in _lines[0],
          f"an owner token logs exactly one warning naming the login and polling starts (loop={loop})")
    with patch.object(startup.logger, "warning") as warning:
        _started = _run_startup(loop=loop)
    check(_started == (["ready", "index", "engine", "poll"], _code) and not warning.called,
          f"a collaborator/bot token logs no owner warning (loop={loop})")
    with (
        patch.object(startup.logger, "warning") as warning,
        patch.object(startup.logger, "info") as info,
    ):
        _started = _run_startup(loop=loop, owner_error=startup.requests.ConnectionError("down"))
    _skips = [c for c in info.call_args_list if c.args[0].startswith("Token owner check skipped")]
    check(_started == (["ready", "index", "engine", "poll"], _code) and not warning.called and len(_skips) == 1,
          f"a failed owner lookup is skipped with one info line and polling starts (loop={loop})")


# A project that renders its own frontend keeps polling: no Boost, no retry loop.
import project_layout  # noqa: E402

_refusal = project_layout.UnsupportedProjectError(
    "root Laravel app", "routes/web.php renders the Blade view 'home'", {"backend": ".", "frontend": None})
with (
    patch.object(project_layout, "project_root", return_value=Path("/srv/project")),
    patch.object(project_layout, "ensure_layout", side_effect=_refusal) as ensure,
    patch.object(startup.time, "sleep") as sleep,
    patch.dict(sys.modules, {"project_boost": SimpleNamespace(run_boost=Mock())}) as modules,
    patch.object(startup.logger, "warning") as warning,
):
    startup._prepare_project(True, 60)
    check(ensure.call_count == 1 and not sleep.called and not modules["project_boost"].run_boost.called
          and warning.call_count == 1 and "polling continues" in warning.call_args.args[0],
          "an unsupported project returns to polling at once with one warning and no Boost")
with (
    patch.object(project_layout, "project_root", return_value=Path("/srv/project")),
    patch.object(project_layout, "ensure_layout", side_effect=project_layout.LayoutError("layout.json broken")),
    patch.object(startup.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
    patch.object(startup.logger, "exception"),
):
    try:
        startup._prepare_project(True, 60)
    except KeyboardInterrupt:
        pass
    check(sleep.called, "any other layout error still holds polling and retries")


# Only Qdrant's first-start readiness is retried, not indexing itself.
with (
    patch("vector_store.get_document_memory", return_value=SimpleNamespace(url="http://qdrant:6333/")),
    patch.dict(os.environ, {"QDRANT_API_KEY": "test-only-key"}, clear=True),
    patch.object(startup.time, "monotonic", return_value=0),
    patch.object(startup.time, "sleep") as sleep,
    patch.object(startup.requests, "get", side_effect=[
        startup.requests.ConnectionError("starting"),
        SimpleNamespace(status_code=503), SimpleNamespace(status_code=200),
    ]) as get,
):
    startup._wait_for_qdrant()
    check(get.call_count == 3 and sleep.call_count == 2,
          "fresh Qdrant may refuse a connection or report unready before becoming ready")

with (
    patch("vector_store.get_document_memory", return_value=SimpleNamespace(url="http://qdrant:6333")),
    patch.dict(os.environ, {}, clear=True),
    patch.object(startup.time, "monotonic", side_effect=[0, 0, 60, 60]),
    patch.object(startup.time, "sleep"),
    patch.object(startup.requests, "get", side_effect=startup.requests.ConnectionError("down")) as get,
):
    try:
        startup._wait_for_qdrant()
    except RuntimeError as exc:
        check("60 seconds" in str(exc) and get.call_count == 1,
              "unavailable Qdrant fails after the bounded startup window")
    else:
        raise AssertionError("Qdrant readiness timeout must fail startup")


# Exercise the existing indexer, not a second startup ingestion implementation.
with tempfile.TemporaryDirectory() as directory:
    guide = Path(directory) / "guide.md"
    original = "# Guide\n\n## Rules\n\n" + "Keep the rules in the shared code. " * 8
    guide.write_text(original, encoding="utf-8")
    memory = Mock(collection="test_docs", url="http://qdrant:6333")
    memory.ensure_collection.return_value = True
    memory.indexed_doc_hashes.return_value = {
        "guide.md": hashlib.sha256(original.encode("utf-8")).hexdigest(),
    }
    memory.upsert_chunks.side_effect = lambda chunks, vectors: len(chunks)
    embedder = Mock(enabled=True)
    embedder.embed_documents.side_effect = lambda texts: [[0.0] for _ in texts]
    with (
        patch.object(index_skills, "load_dotenv"),
        patch.object(index_skills, "get_document_memory", return_value=memory),
        patch.object(index_skills, "get_embedder", return_value=embedder),
        patch.object(index_skills.skill_catalog, "CATALOG_DIR", Path(directory)),
        patch.object(index_skills, "iter_sources", return_value=[{
            "doc_path": "guide.md", "doc_title": "Guide",
        }]),
        redirect_stdout(io.StringIO()),
    ):
        unchanged_status = index_skills.main([])
        unchanged_calls = embedder.embed_documents.call_args_list[:]
        skipped = not memory.upsert_chunks.called and not memory.delete_doc.called
        guide.write_text(original + "\nChanged guidance.\n", encoding="utf-8")
        changed_status = index_skills.main([])
    check(unchanged_status == 0 and skipped and unchanged_calls == [call(["nesti"])],
          "ordinary indexing skips unchanged hashes without re-embedding documents")
    check(changed_status == 0 and memory.upsert_chunks.call_count == 1
          and memory.delete_doc.call_args == call("guide.md")
          and memory.upsert_chunks.call_args.args[0][0]["doc_hash"]
          == hashlib.sha256(guide.read_bytes()).hexdigest(),
          "changed documents are replaced with their current hash before polling")


# Use the image's cached model, never download weights during a regression check.
if sys.platform == "linux" and os.environ.get("FASTEMBED_CACHE_PATH"):
    import resource

    import numpy as np
    from fastembed import TextEmbedding

    with patch.dict(os.environ, {"NESTI_MEMORY_ENABLED": "true"}):
        bounded = embedding.Embedder()
    bounded._model = TextEmbedding(
        model_name=bounded.model_name, local_files_only=True,
    )
    passages = [
        f"Document {i}: " + "Validate the request before updating the database transaction. " * 80
        for i in range(65)
    ]
    vectors = bounded.embed_documents(passages)
    check(len(vectors) == len(passages) and all(len(v) == bounded.dim for v in vectors),
          "large document input keeps every vector, including the final partial batch")
    for index in (0, 7, 64):
        expected = next(bounded._model.embed([passages[index]], batch_size=1))
        check(np.allclose(vectors[index], expected, rtol=1e-4, atol=1e-5),
              f"batched document {index} matches standalone inference without reordering")
    peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    check(peak_kib < 1024 * 1024,
          f"real embedding stays below 1 GiB peak RSS (observed {peak_kib / 1024:.0f} MiB)")


_record = logging.LogRecord(
    "urllib3", logging.DEBUG, __file__, 1,
    'clone https://oauth2:secret-token@vcs.example/repo.git; POST /bot123:ABC-def/sendMessage', None, None,
)
_line = startup._RedactingFormatter("%(message)s").format(_record)
check("secret-token" not in _line and "ABC-def" not in _line
      and "https://[REDACTED]@vcs.example" in _line and "/bot[REDACTED]/" in _line,
      "log lines keep diagnostics while redacting URL credentials and Telegram bot tokens")
print(f"\n{passed_checks} startup/index checks passed.")
