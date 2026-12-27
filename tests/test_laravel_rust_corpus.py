"""Laravel for Rust corpus: the vendored registry section and its selection per NESTI_BACKEND."""

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import backend_preset  # noqa: E402
import reranker  # noqa: E402
import skill_catalog  # noqa: E402
import vector_store  # noqa: E402
from scripts import index_skills, preflight  # noqa: E402

REGISTRY = json.loads((REPO / "skills" / "registry.json").read_text(encoding="utf-8"))
RUST = REGISTRY["laravel-rust"]
NEUTRAL = {d["slug"]: d for d in REGISTRY["practices"]["documents"]}
SWAP = {"tdd": "testing-laravel-rust-apps", "senior-security": "auth-and-authorization"}
APPENDED = ["writing-laravel-rust-apps", "database-and-models", "validation-and-input", "queues-and-workflows"]


def presets(backend: str, frontend: str = "primevue"):
    """Select both presets for one block."""
    return patch.dict(os.environ, {"NESTI_BACKEND": backend, "NESTI_FRONTEND": frontend})


def practice_slugs(backend: str, frontend: str) -> list[str]:
    with presets(backend, frontend):
        return [d["slug"] for d in skill_catalog.effective_practices(REGISTRY)]


class RegistryTest(unittest.TestCase):
    """The vendored ``laravel-rust`` registry section and its files."""

    def test_branch_is_the_supported_release(self):
        release = "v" + backend_preset.RUST_RELEASE
        self.assertEqual(RUST["branch"], release)
        self.assertEqual({t["branch"] for t in RUST["topics"]}, {release})
        self.assertEqual([p["url"] for p in RUST["practices"] if f"/{release}/" not in p["url"]], [])

    def test_every_row_is_vendored_and_selectable(self):
        rows = RUST["topics"] + RUST["practices"]
        self.assertEqual([r["path"] for r in rows if not (skill_catalog.CATALOG_DIR / r["path"]).is_file()], [])
        self.assertEqual([r["path"] for r in rows if not r["triggers"]], [])
        self.assertTrue((skill_catalog.CATALOG_DIR / "laravel-rust" / "LICENSE.md").is_file())

    def test_replacing_skills_keep_the_replaced_triggers(self):
        replacing = {p["replaces"]: p["triggers"] for p in RUST["practices"] if p["replaces"]}
        self.assertEqual(replacing, {slug: NEUTRAL[slug]["triggers"] for slug in ("tdd", "senior-security")})

    def test_no_section_boundary_inside_a_fence(self):
        broken = []
        for row in RUST["topics"] + RUST["practices"]:
            fenced = False
            for line in (skill_catalog.CATALOG_DIR / row["path"]).read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith(("```", "~~~")):
                    fenced = not fenced
                elif fenced and line.startswith("## "):
                    broken.append(row["path"])
        self.assertEqual(broken, [])


class SelectionTest(unittest.TestCase):
    """``skill_catalog`` follows the active backend."""

    def test_topics_come_from_the_active_backend_only(self):
        for backend, source in (("rust", "/laravel/rust-framework/"), ("php", "/laravel/docs/")):
            with self.subTest(backend=backend), presets(backend):
                skills = skill_catalog.select_skills(
                    "add a migration for a posts table", max_component_docs=0, max_practice_docs=0)
                self.assertTrue(skills)
                self.assertEqual([s.url for s in skills if source not in s.url], [])

    def test_php_practices_are_unchanged(self):
        self.assertEqual(practice_slugs("php", "primevue"), list(NEUTRAL))
        self.assertEqual(practice_slugs("php", "react-mantine"), [f"{slug}-mantine" for slug in NEUTRAL])

    def test_rust_skills_replace_the_neutral_practices(self):
        self.assertEqual(practice_slugs("rust", "primevue"), [SWAP.get(slug, slug) for slug in NEUTRAL] + APPENDED)

    def test_rust_skills_replace_what_the_frontend_already_replaced(self):
        self.assertEqual(practice_slugs("rust", "react-mantine"),
                         [SWAP.get(slug, f"{slug}-mantine") for slug in NEUTRAL] + APPENDED)

    def test_no_php_practice_reaches_a_rust_prompt(self):
        cases = (("Add a regression test for the login validation bug in src/http/handlers/auth.rs",
                  "testing-laravel-rust-apps"),
                 ("Run a security review of the login", "auth-and-authorization"))
        for frontend in ("primevue", "react-mantine"):
            self.assertEqual([s for s in practice_slugs("rust", frontend) if s.startswith(tuple(SWAP))], [])
            for text, slug in cases:
                with self.subTest(frontend=frontend, text=text), presets("rust", frontend):
                    skills = skill_catalog.select_skills(text, max_component_docs=0, max_topic_docs=0)
                    self.assertEqual([s.url.split("/")[-2] for s in skills], [slug])

    def test_own_practice_matching_nothing_is_appended(self):
        own = {"slug": "own", "replaces": "absent"}
        registry = {**REGISTRY, "laravel-rust": {"practices": [own]}}
        with presets("rust"):
            self.assertEqual(skill_catalog.effective_practices(registry), [*NEUTRAL.values(), own])

    def test_catalog_status_reports_the_active_backend(self):
        with presets("rust"):
            status = skill_catalog.catalog_status()
        self.assertEqual((status["topics"], status["laravel_branch"]), (len(RUST["topics"]), RUST["branch"]))


class MemoryTest(unittest.TestCase):
    """Indexing, search lanes and reranking accept the Rust corpus."""

    def test_index_refuses_the_other_backends_corpus(self):
        for backend, only in (("php", "laravel-rust"), ("rust", "laravel")):
            with self.subTest(backend=backend), presets(backend), redirect_stdout(io.StringIO()) as out, \
                    patch.object(index_skills, "load_dotenv"), \
                    patch.object(index_skills, "get_document_memory") as memory:
                self.assertEqual(index_skills.main(["--only", only]), 1)
                memory.assert_not_called()
                self.assertIn("NESTI_BACKEND selects", out.getvalue())

    def test_index_sources_follow_the_backend(self):
        with presets("rust"):
            topics = index_skills.iter_sources("laravel-rust")
            paths = {s["doc_path"] for s in index_skills.iter_sources()}
        self.assertEqual(len(topics), len(RUST["topics"]))
        self.assertEqual({(s["source"], s["stack"], s["version"]) for s in topics},
                         {("laravel-rust", "rust", RUST["branch"])})
        self.assertFalse([p for p in paths if p.startswith("laravel/")])
        self.assertTrue({p["path"] for p in RUST["practices"]} <= paths)

    def test_search_lanes_follow_the_backend(self):
        with presets("rust", "react-mantine"):
            self.assertEqual(vector_store._filterable_stacks(), ("rust", "react"))
        with presets("php"):
            self.assertEqual(vector_store._filterable_stacks(), ("php", "vue"))

    def test_reranker_accepts_the_rust_lane(self):
        rows = [{"stack": "rust", "text": text, "score": 0.5} for text in ("first", "second")]
        runtime = SimpleNamespace(score=lambda query, texts: ([0.1, 0.9], ""),
                                  profile={"model_id": "m", "revision": "r"})
        with patch.object(reranker, "_runtime", runtime):
            selected = reranker.rerank_candidates("posts", rows, ["rust"])
        self.assertEqual([row["text"] for row in selected or []], ["second"])


class PreflightTest(unittest.TestCase):
    """``check_skill_catalog`` checks and names the active backend's section."""

    def _run(self, registry: dict) -> str:
        with presets("rust"), patch.object(skill_catalog, "_REGISTRY_CACHE", registry), \
                redirect_stdout(io.StringIO()) as out:
            try:
                preflight.check_skill_catalog()
            except SystemExit:
                pass
        return out.getvalue()

    def test_names_the_rust_topics(self):
        self.assertIn(f"{len(RUST['topics'])} Laravel for Rust topic(s)", self._run(REGISTRY))

    def test_missing_backend_section_fails(self):
        registry = {key: value for key, value in REGISTRY.items() if key != "laravel-rust"}
        self.assertIn("has no laravel-rust section", self._run(registry))


if __name__ == "__main__":
    unittest.main()
