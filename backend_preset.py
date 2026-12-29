"""
Backend presets: the Laravel framework (PHP or Rust) Nesti develops with.

``NESTI_BACKEND`` selects one preset (empty = ``php``); every module that needs
a backend literal (marker, source folder, layer label, corpus section) reads it
through :func:`current` at call time.  :func:`detect` instead names the kind of
an application folder, whatever the installation is set to.
"""

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT = "php"
# Dockerfile.sandbox.rust's LARAVEL_RUST and the laravel-rust branch in skills/registry.json change with it.
RUST_RELEASE = "0.7.0"


@dataclass(frozen=True)
class BackendPreset:
    """Every backend literal the pipeline needs for one Laravel framework."""

    key: str
    display: str
    registry_key: str         # section of skills/registry.json
    stack: str                # stack detection label and Qdrant ``stack`` payload
    layer: str                # backend test layer in logs, MR/PR bodies and failures
    marker_text: str          # what makes a folder this kind of application
    src_dir: str
    api_routes: str
    openapi: bool             # the OpenAPI layer exists for this backend
    plan_topics: int          # reference documents per prompt when the scope includes the backend
    code_topics: int
    extra_catalog_chars: int  # added to the prompts' reference documentation budget

    def is_app(self, folder: Path) -> bool:
        """True when *folder* holds an application of this kind."""
        return detect(folder) == self.key


PRESETS: dict[str, BackendPreset] = {
    "php": BackendPreset(
        key="php",
        display="Laravel 13",
        registry_key="laravel",
        stack="php",
        layer="PHPUnit",
        marker_text="artisan and composer.json",
        src_dir="app",
        api_routes="routes/api.php",
        openapi=True,
        plan_topics=2,
        code_topics=1,
        extra_catalog_chars=0,
    ),
    # More documentation than PHP: models have no training data on this framework.
    "rust": BackendPreset(
        key="rust",
        display="Laravel for Rust 0.7",
        registry_key="laravel-rust",
        stack="rust",
        layer="cargo test",
        marker_text="Cargo.toml requiring laravel-rust",
        src_dir="src",
        api_routes="src/routes/api.rs",
        openapi=False,
        plan_topics=3,
        code_topics=3,
        extra_catalog_chars=8_000,
    ),
}


def current() -> BackendPreset:
    """The preset ``NESTI_BACKEND`` selects (empty = php); raises ``ValueError`` for an unknown value."""
    value = os.environ.get("NESTI_BACKEND", "").strip().lower() or DEFAULT
    preset = PRESETS.get(value)
    if preset is None:
        raise ValueError(f"NESTI_BACKEND must be one of {', '.join(PRESETS)}, got {value!r}")
    return preset


def detect(folder: Path) -> str | None:
    """The preset key of the Laravel application in *folder*, or None when it holds none."""
    if (folder / "artisan").is_file():
        return "php"
    return "rust" if laravel_dependency(folder) is not None else None


def cargo_dependencies(folder: Path) -> dict[str, dict]:
    """``[dependencies]`` of *folder*'s Cargo.toml, each as a table; {} when the file is missing or invalid."""
    try:
        manifest = tomllib.loads((folder / "Cargo.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("No usable Cargo.toml in %s: %s", folder, exc)
        return {}
    dependencies = manifest.get("dependencies")
    if not isinstance(dependencies, dict):
        return {}
    return {name: value if isinstance(value, dict) else {"version": value} for name, value in dependencies.items()}


def laravel_dependency(folder: Path) -> dict | None:
    """The ``laravel-rust`` dependency table of *folder*'s Cargo.toml (renamed entries included), or None."""
    for name, table in cargo_dependencies(folder).items():
        if table.get("package", name) == "laravel-rust":
            return table
    return None


def database_driver(folder: Path) -> str:
    """The database the Rust app in *folder* is built for: "postgres", "sqlite", "mysql" or ""."""
    features = (laravel_dependency(folder) or {}).get("features") or []
    return next((name for name in ("postgres", "sqlite", "mysql") if f"database-{name}" in features), "")
