"""
Frontend presets: the SPA framework and component library Nesti builds with.

``NESTI_FRONTEND`` selects one preset (empty = ``primevue``); every module that
needs a frontend literal (package names, file suffixes, template folders, labels)
reads it through :func:`current` at call time.  Prompt text stays in
``prompt_builder``, keyed by :attr:`FrontendPreset.key`.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

_TEMPLATES = Path(__file__).resolve().parent / "templates" / "frontend"

DEFAULT = "primevue"


@dataclass(frozen=True)
class FrontendPreset:
    """Every frontend literal the pipeline needs for one SPA framework + component library."""

    key: str
    registry_key: str              # section of skills/registry.json
    stack: str                     # stack detection label and Qdrant ``stack`` payload
    display: str                   # component library with its major version
    framework: str
    spa_label: str
    note_label: str                # the SPA named in the unsupported-project note
    starter_label: str
    component_label: str
    spa_packages: tuple[str, ...]  # every one must be a package.json dependency
    component_suffixes: tuple[str, ...]
    source_suffixes: tuple[str, ...]
    session_markers: tuple[str, ...]
    quoted_files: tuple[str, ...]
    version_packages: tuple[str, ...]
    summary_required: tuple[str, ...]
    summary_optional: tuple[tuple[str, str], ...]  # (package, label)
    starter_dir: Path
    roles_marker: str
    topup_dir: Path
    topup_files: tuple[str, ...]
    superseded_vitest_configs: frozenset[str]  # sha256 of earlier vitest.config.js versions
    package_dependencies: dict[str, str]
    package_dev_dependencies: dict[str, str]
    boost_skill_dir: Path


PRESETS: dict[str, FrontendPreset] = {
    "primevue": FrontendPreset(
        key="primevue",
        registry_key="primevue",
        stack="vue",
        display="PrimeVue 5",
        framework="Vue",
        spa_label="Vue SPA",
        note_label="PrimeVue SPA",
        starter_label="Sakai SPA",
        component_label=".vue",
        spa_packages=("vue",),
        component_suffixes=(".vue",),
        source_suffixes=(".js", ".ts", ".vue"),
        session_markers=("localStorage.", "sessionStorage.", "createRouter("),
        quoted_files=(
            "src/main.ts", "src/main.js", "src/App.vue", "index.html", "vite.config.ts",
            "vite.config.js", "vitest.config.js", "vitest.config.ts", "vitest.setup.js", "playwright.config.js",
            "playwright.config.ts", "package.json", "src/router/index.js", "src/router/index.ts",
            "src/layout/AppMenu.vue", "src/service/api.js", "e2e/support/session.js", "e2e/support/session.ts",
        ),
        version_packages=("vue", "primevue", "@primeuix/themes", "vue-router", "pinia", "typescript", "axios"),
        summary_required=("vue", "primevue"),
        summary_optional=(("vue-router", "vue-router"), ("pinia", "Pinia")),
        starter_dir=_TEMPLATES / "primevue" / "starter",
        roles_marker="src/views/pages/Roles.vue",
        topup_dir=_TEMPLATES / "primevue" / "topup",
        topup_files=("vitest.config.js", "vitest.setup.js", "playwright.config.js"),
        superseded_vitest_configs=frozenset({"f4c1fb28348a6682d655e8ed89421e76fd55c50624ae735b49625fc9e1e29f54"}),
        package_dependencies={
            "vue": "^3.5.0",
            "primevue": "^5.0.0",
            # @primevue/themes is deprecated; @primeuix/themes is the PrimeVue 5 home
            # of the Aura preset an SPA's src/main.* registers.
            "@primeuix/themes": "^3.0.0",
            "primeicons": "^8.0.0",
        },
        package_dev_dependencies={
            "@vitejs/plugin-vue": "^6.0.0",
            "@vue/test-utils": "^2.5.0",
            "vitest": "^5.0.0",
            "jsdom": "^30.0.0",
            # Exact, never a caret: nesti-sandbox-e2e bakes the Playwright 1.50
            # browsers, and ^1.50.0 resolves past them — Playwright then refuses to
            # launch with "Executable doesn't exist at /ms-playwright/…".
            "@playwright/test": "1.50.0",
        },
        boost_skill_dir=_TEMPLATES / "primevue" / "boost" / "spa-infer-conventions",
    ),
}


def current() -> FrontendPreset:
    """The preset ``NESTI_FRONTEND`` selects (empty = primevue); raises ``ValueError`` for an unknown value."""
    value = os.environ.get("NESTI_FRONTEND", "").strip().lower() or DEFAULT
    preset = PRESETS.get(value)
    if preset is None:
        raise ValueError(f"NESTI_FRONTEND must be one of {', '.join(PRESETS)}, got {value!r}")
    return preset
