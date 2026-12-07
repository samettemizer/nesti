"""Mantine corpus: concept map integrity, the Props-first doc transform and the vendored registry section."""

from collections import Counter
import json
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import fetch_skills  # noqa: E402
import skill_catalog  # noqa: E402
import skill_concepts  # noqa: E402

REGISTRY = json.loads((REPO / "skills" / "registry.json").read_text(encoding="utf-8"))
MANTINE = REGISTRY["mantine"]

PREAMBLE = (
    "# Button\nPackage: @mantine/core\nImport: import { Button } from '@mantine/core';\n"
    "Description: Button component\n\nIntro text.\n\n"
)
USAGE = "## Usage\n\nUsage text.\n\n```tsx\n<Button>Go</Button>\n```\n\n"
STYLES = "#### Styles API\n\nSelectors live here.\n"


def _props(rows: int, width: int = 0) -> str:
    """A ``#### Props`` block with ``rows`` rows, each padded to ``width`` chars."""
    lines = ["#### Props\n", "\n", "**Button props**\n", "\n",
             "| Prop | Type | Default | Description |\n", "|------|------|---------|-------------|\n"]
    for index in range(rows):
        row = f"| prop{index:03d} | string | - | Description {index} "
        lines.append(row.ljust(max(width - 2, len(row))) + "|\n")
    return "".join(lines) + "\n"


def _promoted(text: str) -> Counter:
    """Line multiset with the Props heading normalised to its promoted form."""
    return Counter("## Props" if line == "#### Props" else line for line in text.splitlines())


def _headings(text: str) -> list[str]:
    """Unfenced level-2 headings."""
    return [heading.strip() for heading, _ in fetch_skills._split_level2(text)[1]]


class ConceptMapTest(unittest.TestCase):
    """The neutral concept map stays consistent with both vendored corpora."""

    def test_aliases_are_lowercase_and_unique(self):
        self.assertGreaterEqual(len(skill_concepts.CONCEPTS), 25)
        aliases = [alias for concept in skill_concepts.CONCEPTS for alias in concept.aliases]
        self.assertEqual([a for a in aliases if a != a.lower()], [])
        self.assertEqual([a for a, n in Counter(aliases).items() if n > 1], [])

    def test_every_slug_is_vendored(self):
        primevue = {c["slug"] for c in REGISTRY["primevue"]["components"]}
        mantine = {c["slug"] for c in MANTINE["components"]}
        for concept in skill_concepts.CONCEPTS:
            if concept.primevue:
                self.assertIn(concept.primevue, primevue, concept.name)
            if concept.mantine:
                self.assertIn(concept.mantine, mantine, concept.name)

    def test_claimed_words_move_to_the_concept_slug(self):
        aliases = {c["slug"]: c["aliases"] for c in MANTINE["components"]}
        moves = {"dialog": ("core-dialog", "core-modal"),
                 "notification": ("core-notification", "x-notifications"),
                 "calendar": ("dates-calendar", "dates-date-picker-input"),
                 "date picker": ("dates-date-picker", "dates-date-picker-input"),
                 "color picker": ("core-color-picker", "core-color-input")}
        for word, (loser, winner) in moves.items():
            self.assertNotIn(word, aliases[loser], word)
            self.assertIn(word, aliases[winner], word)

    def test_vocabulary_hint_lists_only_mantine_backed_concepts(self):
        hint = skill_concepts.vocabulary_hint()
        self.assertIn("Issue vocabulary → Mantine: dialog/modal/popup window → Modal;", hint)
        self.assertIn("No Mantine component exists for: tree table, org chart, gallery, chart, "
                      "carousel, split button, speed dial, command palette, listbox, pick list, "
                      "order list — ", hint)


class TransformTest(unittest.TestCase):
    """``transform_mantine_doc`` on synthetic docs."""

    def test_small_props_follow_usage_and_keep_every_line(self):
        doc = PREAMBLE + USAGE + "## Sizes\n\nSizes text.\n\n" + _props(2) + STYLES
        out = fetch_skills.transform_mantine_doc(doc)
        self.assertTrue(out.startswith(PREAMBLE + USAGE + "## Props\n"))
        self.assertTrue(out.endswith(STYLES))
        self.assertEqual(_promoted(out), _promoted(doc))
        self.assertEqual(fetch_skills.transform_mantine_doc(out), out)

    def test_large_props_are_capped_and_kept_whole_at_the_end(self):
        props = _props(120, width=100)
        doc = PREAMBLE + USAGE + "## Sizes\n\nSizes text.\n\n" + props
        out = fetch_skills.transform_mantine_doc(doc)
        start = out.index("\n## Props\n")
        head = out[: out.index("\n## ", start + 1)]
        self.assertLessEqual(len(head), 6_500)
        self.assertTrue(out.endswith(props))
        kept = {line.split("|")[1].strip() for line in head.splitlines() if line.startswith("| prop")}
        overflow = next(line for line in head.splitlines() if line.startswith("More props"))
        named = overflow.split(": ", 1)[1].split(", ")
        self.assertEqual(Counter(named), Counter(f"prop{i:03d}" for i in range(120)
                                                 if f"prop{i:03d}" not in kept))
        self.assertTrue(kept)
        self.assertEqual(fetch_skills.transform_mantine_doc(out), out)

    def test_heading_inside_a_fence_is_not_a_section(self):
        usage = "## Usage\n\n```md\n## Fake\ntext\n```\n\n"
        doc = PREAMBLE + usage + "## Sizes\n\nSizes text.\n\n" + _props(2) + STYLES
        out = fetch_skills.transform_mantine_doc(doc)
        self.assertEqual(_headings(out), ["## Usage", "## Props", "## Sizes"])
        self.assertEqual(_promoted(out), _promoted(doc))
        self.assertEqual(fetch_skills.transform_mantine_doc(out), out)

    def test_fence_inside_props_leaves_the_doc_verbatim(self):
        props = _props(2).replace("**Button props**\n", "```tsx\n<Button />\n```\n")
        doc = PREAMBLE + USAGE + "## Sizes\n\nSizes text.\n\n" + props + STYLES
        self.assertEqual(fetch_skills.transform_mantine_doc(doc), doc)

    def test_without_usage_props_follow_the_preamble(self):
        doc = PREAMBLE + "## Long section\n\n" + "x" * 4_000 + "\n\n" + _props(3) + STYLES
        out = fetch_skills.transform_mantine_doc(doc)
        self.assertTrue(out.startswith(PREAMBLE + "## Props\n"))
        self.assertEqual(_promoted(out), _promoted(doc))

    def test_doc_without_props_is_verbatim(self):
        doc = PREAMBLE + USAGE + "## Sizes\n\nSizes text.\n"
        self.assertEqual(fetch_skills.transform_mantine_doc(doc), doc)


class RegistryTest(unittest.TestCase):
    """The vendored ``mantine`` registry section and its files."""

    def test_section_shape(self):
        self.assertEqual(MANTINE["version"], "9.9.0")
        self.assertEqual(MANTINE["framework"], "react")
        self.assertGreaterEqual(len(MANTINE["components"]), 150)
        rows = MANTINE["components"] + MANTINE["pages"] + MANTINE["practices"]
        self.assertEqual([r["path"] for r in rows if not (skill_catalog.CATALOG_DIR / r["path"]).is_file()], [])
        known = {d["slug"] for d in REGISTRY["practices"]["documents"]}
        self.assertEqual({p["replaces"] for p in MANTINE["practices"]}, known)

    def test_plain_english_list_is_no_component_alias(self):
        self.assertEqual([c["slug"] for c in MANTINE["components"] if "list" in c.get("aliases", [])], [])

    def test_crud_table_pattern_is_never_truncated(self):
        pattern = next(c for c in MANTINE["components"] if c["slug"] == "nesti-crud-table")
        self.assertLessEqual(pattern["chars"], 7_000)
        self.assertNotIn(skill_catalog._TRUNCATION_MARKER, skill_catalog._load_document(pattern["path"]))

    def test_catalog_cut_keeps_the_props_block(self):
        missing = []
        for component in MANTINE["components"]:
            if "\n## Props\n" in (skill_catalog.CATALOG_DIR / component["path"]).read_text(encoding="utf-8"):
                if "\n## Props\n" not in skill_catalog._load_document(component["path"]):
                    missing.append(component["slug"])
        self.assertEqual(missing, [])

    def test_no_section_boundary_inside_a_fence(self):
        broken = []
        for row in MANTINE["components"] + MANTINE["pages"]:
            fences = 0
            for line in (skill_catalog.CATALOG_DIR / row["path"]).read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith(("```", "~~~")):
                    fences += 1
                elif line.startswith("## ") and fences % 2:
                    broken.append(row["path"])
        self.assertEqual(broken, [])


if __name__ == "__main__":
    unittest.main()
