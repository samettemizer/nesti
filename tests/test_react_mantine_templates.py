"""React + Mantine templates: pinned versions, top-up copies and the Vitest e2e exclusion."""

import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "templates" / "frontend" / "react-mantine"
STARTER = TEMPLATES / "starter" / "base"
TOPUP = TEMPLATES / "topup"
REGISTRY = json.loads((REPO / "skills" / "registry.json").read_text(encoding="utf-8"))
PACKAGE = json.loads((STARTER / "package.json").read_text(encoding="utf-8"))
IDENTICAL_TOPUP_FILES = ("vitest.setup.mjs", "playwright.config.js", "test-utils/index.ts", "test-utils/render.tsx")
E2E_EXCLUDE = "exclude: [...configDefaults.exclude, 'e2e/**']"


class ReactMantineTemplateTests(unittest.TestCase):
    """The starter and top-up stay pinned to the vendored corpus and the sandbox contracts."""

    def test_mantine_packages_match_the_vendored_docs(self) -> None:
        mantine = {name: version for name, version in PACKAGE["dependencies"].items()
                   if name.startswith("@mantine/")}
        self.assertTrue(mantine)
        for name, version in mantine.items():
            self.assertEqual(version, REGISTRY["mantine"]["version"], name)

    def test_mantine_packages_are_locked_to_the_same_version(self) -> None:
        lock = json.loads((STARTER / "package-lock.json").read_text(encoding="utf-8"))
        for name in PACKAGE["dependencies"]:
            if name.startswith("@mantine/"):
                self.assertEqual(lock["packages"][f"node_modules/{name}"]["version"],
                                 REGISTRY["mantine"]["version"], name)

    def test_lockfile_root_matches_package_json(self) -> None:
        root = json.loads((STARTER / "package-lock.json").read_text(encoding="utf-8"))["packages"][""]
        for section in ("dependencies", "devDependencies"):
            self.assertEqual(root[section], PACKAGE[section], section)

    def test_playwright_is_pinned_exactly(self) -> None:
        self.assertEqual(PACKAGE["devDependencies"]["@playwright/test"], "1.50.0")

    def test_topup_files_equal_the_starter(self) -> None:
        for name in IDENTICAL_TOPUP_FILES:
            self.assertEqual((TOPUP / name).read_bytes(), (STARTER / name).read_bytes(), name)

    def test_vitest_configs_exclude_e2e(self) -> None:
        for config in (STARTER / "vitest.config.js", TOPUP / "vitest.config.js"):
            self.assertIn(E2E_EXCLUDE, config.read_text(encoding="utf-8"), config)

    def test_topup_vitest_config_needs_no_alias(self) -> None:
        self.assertNotIn("alias", (TOPUP / "vitest.config.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    sys.exit(unittest.main())
