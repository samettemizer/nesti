"""
scaffold_project.py – install.sh's one-shot scaffold of an empty project checkout.

Runs inside the orchestrator image (``compose run --rm --no-deps``) before the
orchestrator polls: the greenfield Laravel API (``NESTI_BACKEND``) in ``webservice/``
through ``tool_laravel_bootstrap`` and, under ``NESTI_APP_MODE=spa``, the active
preset's starter kit in ``frontend/`` through ``tool_starter_kit``, exactly as
``node_bootstrap`` scaffolds an empty clone, without any LLM call. install.sh
commits and pushes the result on the host.

    python -m scripts.scaffold_project [--domain-focused]    (--domain-focused: PHP only)
"""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
from pathlib import Path

# scripts/ is sys.path[0] when run as a file; the project modules live one up.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import auth_profile  # noqa: E402
import backend_preset  # noqa: E402
import project_layout  # noqa: E402
from graph.tools import tool_laravel_bootstrap, tool_starter_kit  # noqa: E402
from project_layout import SCAFFOLD_BACKEND_DIR, LayoutError, spa_dir_for  # noqa: E402

logger = logging.getLogger(__name__)


def _adopt_tree(path: Path, ref: Path) -> None:
    """Give *path* and everything below it the owner of *ref* when running as root."""
    if os.geteuid() != 0:
        return
    st = ref.stat()
    try:
        os.chown(path, st.st_uid, st.st_gid, follow_symlinks=False)
        for top, dirs, files in os.walk(path):
            for name in dirs + files:
                os.chown(os.path.join(top, name), st.st_uid, st.st_gid, follow_symlinks=False)
    except OSError as exc:
        logger.warning("%s keeps the container's owner: %s", path, exc)


def main(argv: list[str] | None = None) -> int:
    """Scaffold ``NESTI_PROJECT_PATH``; 0 on success, 1 with every created folder removed otherwise."""
    parser = argparse.ArgumentParser(prog="python -m scripts.scaffold_project",
                                     description="Scaffold the empty NESTI_PROJECT_PATH checkout.")
    parser.add_argument("--domain-focused", action="store_true",
                        help="Laravel - domain focused blank project (stemizer/laravel-domain-repositories)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        root = project_layout.project_root()
        spa = project_layout.app_mode() == "spa"
        backend_key = backend_preset.current().key
    except (LayoutError, ValueError) as exc:
        logger.error("Scaffold refused: %s", exc)
        return 1
    if args.domain_focused and backend_key == "rust":
        logger.error("Scaffold refused: --domain-focused is PHP only")
        return 1
    spa_dir = spa_dir_for(SCAFFOLD_BACKEND_DIR)
    backend = root / SCAFFOLD_BACKEND_DIR
    created = [backend, root / spa_dir] if spa else [backend]
    existing = [path.name for path in created if os.path.lexists(path)]
    if existing:
        logger.error("Scaffold refused: %s/ already exists in %s", ", ".join(existing), root)
        return 1

    error = ""
    result = tool_laravel_bootstrap(str(backend), domain_focused=args.domain_focused)
    if not result["success"]:
        error = f"Laravel bootstrap failed: {result['error']}"
    else:
        logger.info("%s", result["result"]["reason"])
        if spa:
            profile = auth_profile.resolve(backend, SCAFFOLD_BACKEND_DIR, None)
            starter = tool_starter_kit(str(root), SCAFFOLD_BACKEND_DIR, spa_dir, profile)
            if starter["success"]:
                logger.info("%s", starter["result"]["reason"])
            else:
                error = f"starter kit failed: {starter['error']}"
    if error:
        logger.error("%s", error)
        for path in created:
            shutil.rmtree(path, ignore_errors=True)
        return 1
    for path in created:
        _adopt_tree(path, root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
