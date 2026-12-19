"""Offline prompt composition, budget visibility and measurement regressions."""
from copy import deepcopy
from functools import partial
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import prompt_builder as prompts
from skill_loader import Skill


ISSUE = {"id": 31, "subject": "Add TitleLength", "description": "Show title length; keep the API unchanged."}
SPA = {"backend": "backend", "frontend": "frontend"}
BUILDERS = (
    ("plan", partial(prompts.build_plan_prompt, layout=SPA), (ISSUE,)),
    ("code", partial(prompts.build_code_prompt, layout=SPA), (ISSUE, "SCOPE: frontend\nAdd the column and its tests.")),
)
PLUGINS = [
    {"package": "lazy", "skill": "lazy", "revision": "a" * 40, "ref": "v1", "arguments": {"level": "ultra"},
     "phases": ["plan", "code"], "text": "---\nname: lazy\n---\n# Lazy {mode}\n\n  Keep it small.\n"},
    {"package": "planner", "skill": "outline", "revision": "b" * 40, "ref": "main", "arguments": {},
     "phases": ["plan"], "text": "Outline before you plan.\n"},
    {"package": "coder", "skill": "terse", "revision": "c" * 40, "ref": "v2", "arguments": {},
     "phases": ["code"], "text": "Terse code only.\n"},
]


def chunk(body: str, title: str = "Reference", score: float = 0.9) -> dict:
    """Make an indexed passage with the same context prefix as real retrieval."""
    return {
        "doc_title": title, "heading": "Details", "doc_url": f"https://example.test/{title}",
        "text": f"# {title}\n## Details\n\n{body}", "score": score,
    }


class PromptBuilderTests(unittest.TestCase):
    def test_metrics_match_actual_sections_and_do_not_change_prompts(self) -> None:
        catalog = [Skill("https://example.test/catalog", "catalog passage", "Catalog")]
        skills = [Skill("https://example.test/issue", "issue guidance", "Issue skill")]
        chunks = [chunk("catalog passage", "Duplicate"), chunk("rendered passage")]
        source = deepcopy((catalog, skills, chunks))
        repo = "resources/js/components/Table.vue\nconst label = 'başlık';\n  // retain indentation\n"
        with patch.dict(os.environ, {"INCLUDE_SKILLS_IN_CODE_PROMPT": "1"}):
            for phase, builder, args in BUILDERS:
                for scope in prompts.SCOPES:
                    with self.subTest(phase=phase, scope=scope):
                        kwargs = dict(catalog_skills=catalog, skills=skills, retrieved_chunks=chunks,
                                      repo_context=repo, scope=scope)
                        if phase == "plan":
                            kwargs["past_solutions"] = [{"issue_id": 1, "plan": "Use the existing component."}]
                        else:
                            kwargs["recalled_failures"] = [{"attempt": 1, "layer": "vitest", "summary": "Expected 4, received 0"}]
                        expected = builder(*args, **kwargs)
                        metrics = {}
                        actual = builder(*args, metrics=metrics, **kwargs)
                        self.assertEqual(actual, expected)
                        system, user = actual
                        self.assertEqual(metrics["system_chars"], len(system))
                        self.assertEqual(metrics["user_chars"], len(user))
                        self.assertEqual(sum(value for name, value in metrics.items()
                                             if name.endswith("_chars") and name not in {"system_chars", "user_chars"}), len(user))
                        catalog_text = prompts.format_catalog_for_prompt(catalog, phase, scope)
                        self.assertIn(catalog_text, user)
                        self.assertEqual(metrics["catalog_chars"], len(catalog_text))
                        repo_text = f"\n## Existing Repository State\n{repo.strip()}\n"
                        self.assertIn(repo_text, user)
                        self.assertEqual(metrics["repo_chars"], len(repo_text))
                        rag_text = prompts._format_retrieved_section(
                            chunks, prompts._QDRANT_PLAN_BUDGET if phase == "plan" else prompts._QDRANT_CODE_BUDGET,
                            exclude_text=catalog_text,
                        )
                        self.assertIn(rag_text, user)
                        self.assertEqual(metrics["rag_chars"], len(rag_text))
                        self.assertEqual(metrics["rag_selected"], 2)
                        self.assertEqual(metrics["rag_rendered"], 1)
                        self.assertGreater(metrics["skills_chars"], 0)
        self.assertEqual((catalog, skills, chunks), source)

    def test_catalog_budget_omission_remains_eligible_for_rag(self) -> None:
        for phase, builder, args in BUILDERS:
            with self.subTest(phase=phase):
                budget = prompts._CATALOG_PLAN_BUDGET if phase == "plan" else prompts._CATALOG_CODE_BUDGET
                catalog = [
                    Skill("https://example.test/large", "visible passage\n" + "x" * budget, "Large"),
                    Skill("https://example.test/omitted", "omitted catalog passage", "Omitted"),
                ]
                chunks = [chunk("visible passage", "Large"), chunk("omitted catalog passage", "Omitted")]
                rendered_catalog = prompts.format_catalog_for_prompt(catalog, phase, "frontend")
                self.assertIn("visible passage", rendered_catalog)
                self.assertNotIn("omitted catalog passage", rendered_catalog)
                eligible = prompts.drop_injected_chunks(chunks, rendered_catalog)
                self.assertEqual(eligible, [chunks[1]])
                metrics = {}
                _, user = builder(*args, catalog_skills=catalog, retrieved_chunks=eligible,
                                  scope="frontend", metrics=metrics)
                self.assertIn(rendered_catalog, user)
                self.assertIn("omitted catalog passage", user)
                self.assertEqual(metrics["rag_selected"], 1)
                self.assertEqual(metrics["rag_rendered"], 1)

    def test_catalog_visibility_is_phase_specific(self) -> None:
        catalog = [
            Skill("https://example.test/large", "x" * 14_100, "Large"),
            Skill("https://example.test/last", "planning-only catalog passage", "Last"),
        ]
        passage = chunk("planning-only catalog passage", "Last")
        plan_catalog = prompts.format_catalog_for_prompt(catalog, "plan", "frontend")
        code_catalog = prompts.format_catalog_for_prompt(catalog, "code", "frontend")
        self.assertIn("planning-only catalog passage", plan_catalog)
        self.assertNotIn("planning-only catalog passage", code_catalog)
        self.assertEqual(prompts.drop_injected_chunks([passage], plan_catalog), [])
        self.assertEqual(prompts.drop_injected_chunks([passage], code_catalog), [passage])

    def test_rendered_count_excludes_duplicate_empty_and_oversized_passages(self) -> None:
        chunks = [
            chunk("x" * 7_000, "Oversized", 1.0), chunk("duplicate", "Duplicate"),
            chunk("", "Empty"), chunk("complete small passage", "Small", 0.1),
        ]
        for phase, builder, args in BUILDERS:
            with self.subTest(phase=phase):
                metrics = {"rag_selected": 99, "rag_rendered": 99}
                _, user = builder(*args, catalog_skills=[Skill("https://example.test/dup", "duplicate", "Catalog")],
                                  retrieved_chunks=chunks, metrics=metrics)
                self.assertEqual(metrics["rag_selected"], 4)
                self.assertEqual(metrics["rag_rendered"], 1)
                self.assertIn("complete small passage", user)
                self.assertNotIn("### Oversized", user)
                self.assertNotIn("### Duplicate", user)
                self.assertNotIn("### Empty", user)
                builder(*args, metrics=metrics)
                self.assertEqual(metrics["rag_selected"], 0)
                self.assertEqual(metrics["rag_rendered"], 0)
                self.assertEqual(metrics["rag_chars"], 0)
                self.assertEqual(metrics["catalog_chars"], 0)

    def test_rerank_order_survives_budget_skips_and_counting(self) -> None:
        chunks = [chunk("x" * 7_000, "Oversized"), chunk("second", "Second", 0.1), chunk("third", "Third", 0.9)]
        for index, item in enumerate(chunks):
            item.update(rerank_model="pinned-test-model", rerank_score=3 - index)
        for phase, builder, args in BUILDERS:
            with self.subTest(phase=phase):
                metrics = {}
                _, user = builder(*args, retrieved_chunks=chunks, metrics=metrics)
                self.assertLess(user.index("### Second"), user.index("### Third"))
                self.assertEqual(metrics["rag_selected"], 3)
                self.assertEqual(metrics["rag_rendered"], 2)

    def test_issue_specific_parts_follow_the_cacheable_prefix(self) -> None:
        domain = {"root": "Domains", "selected": ["Members"], "names": ["Bulletins", "Members"],
                  "layers": ["Http", "Models"], "route_files": ["routes/domains/Members.php"],
                  "foreign_route_files": ["routes/domains/Bulletins.php"]}
        for build in (prompts._planning_system_prompt, prompts._coding_system_prompt):
            for scope in prompts.SCOPES:
                with self.subTest(build=build.__name__, scope=scope):
                    plain, specific = build(scope, "", SPA), build(scope, "README", SPA, domain)
                    if scope != "backend":
                        if build is prompts._coding_system_prompt:
                            self.assertIn("PRIMEVUE SPA", plain)
                        self.assertNotIn("Blade", plain)
                        self.assertNotIn("resources/js", plain)
                    cut = plain.index("TASK SCOPE:")
                    self.assertEqual(plain[:cut], specific[:cut])
                    with_plugins = build(scope, "README", SPA, domain, PLUGINS)
                    plugin_cut = with_plugins.index("TASK SCOPE:")
                    self.assertEqual(with_plugins[:plugin_cut], build(scope, "", SPA, None, PLUGINS)[:plugin_cut])
        first = prompts.build_code_prompt(ISSUE, "Add the column.", repo_context="app/A.php", layout=SPA)[1]
        retry = prompts.build_code_prompt(
            ISSUE, "Add the column.", repo_context="app/A.php\napp/B.php",
            recalled_failures=[{"attempt": 1, "layer": "phpunit", "summary": "red"}], layout=SPA)[1]
        cut = first.index("\n## Existing Repository State")
        self.assertEqual(first[:cut], retry[:cut])
        self.assertIn("## Approved Implementation Plan", first[:cut])

    def test_code_output_format_documents_the_forms_the_writer_parses(self) -> None:
        import docker_runner

        for scope in prompts.SCOPES:
            with self.subTest(scope=scope):
                system = prompts._coding_system_prompt(scope, "", SPA)
                found = {name for match in docker_runner._FILE_CHANGE_PATTERN.finditer(system)
                         for name in ("write", "edit", "delete", "keep") if match.group(name)}
                self.assertEqual(found, {"write", "edit", "delete", "keep"})
                edit = next(m for m in docker_runner._FILE_CHANGE_PATTERN.finditer(system) if m.group("edit"))
                self.assertEqual(len(list(docker_runner._EDIT_PAIR.finditer(edit.group("pairs")))), 1)
                self.assertNotIn("### EDIT:", prompts._planning_system_prompt(scope, "", SPA))

    def test_plugin_skills_enter_their_phase_verbatim_before_task_scope(self) -> None:
        for phase, builder, args in BUILDERS:
            bound = [skill for skill in PLUGINS if phase in skill["phases"]]
            unbound = [skill for skill in PLUGINS if phase not in skill["phases"]]
            for scope in prompts.SCOPES:
                with self.subTest(phase=phase, scope=scope):
                    plain_system, plain_user = builder(*args, scope=scope)
                    system, user = builder(*args, scope=scope, plugin_skills=PLUGINS)
                    self.assertEqual(user, plain_user)
                    self.assertNotIn("PLUGIN SKILLS", plain_system)
                    self.assertEqual(system.count("PLUGIN SKILLS"), 1)
                    positions = [system.index(skill["text"]) for skill in bound]
                    self.assertEqual(positions, sorted(positions))
                    for skill in bound:
                        header = system[:system.index(skill["text"])].rsplit("\n### ", 1)[1]
                        for value in (f"{skill['package']}/{skill['skill']}", skill["revision"], skill["ref"]):
                            self.assertIn(value, header)
                    self.assertIn("level=ultra", system)
                    for skill in unbound:
                        self.assertNotIn(skill["text"], system)
                    cut, plugin_cut = plain_system.index("TASK SCOPE:"), system.index("TASK SCOPE:")
                    self.assertLess(positions[-1], plugin_cut)
                    self.assertEqual(system[plugin_cut:], plain_system[cut:])
                    self.assertEqual(system[:system.index("PLUGIN SKILLS")], plain_system[:cut])

    def test_unbound_phase_or_no_plugins_leave_the_prompt_unchanged(self) -> None:
        code_only = [skill for skill in PLUGINS if skill["phases"] == ["code"]]
        plan = partial(prompts.build_plan_prompt, layout=SPA)
        self.assertEqual(plan(ISSUE, plugin_skills=code_only), plan(ISSUE))
        self.assertEqual(plan(ISSUE, plugin_skills=[]), plan(ISSUE))

    def test_domain_repositories_convention_follows_the_backend_package(self) -> None:
        backend = {"backend": "webservice", "frontend": None}
        for phase, builder, args in BUILDERS:
            for scope in prompts.SCOPES:
                with self.subTest(phase=phase, scope=scope):
                    convention = builder(*args, scope=scope, layout={**backend, "domain_repositories": True})[0]
                    plain = builder(*args, scope=scope, layout=backend)[0]
                    self.assertNotIn("DOMAIN REPOSITORIES", plain)
                    if scope == "frontend":
                        self.assertEqual(convention, plain)
                        continue
                    block = convention[convention.index("DOMAIN REPOSITORIES"):]
                    for rule in ("app/Domains/{Domain}/", "RepositoryContract/{Domain}Repository",
                                 "Repository/{Domain}Eloquent", "never bind a repository", "inject the contract"):
                        self.assertIn(rule, block)


if __name__ == "__main__":
    unittest.main()
