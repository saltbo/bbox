"""Exercise the skills store against temporary directories only."""

from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from bbox import skills


def write_skill(directory, name, description):
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\nBody of {name}.\n")
    (directory / "scripts").mkdir()


class SkillsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bbox-skills-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.claude = self.root / "home/.claude/skills"
        self.agents = self.root / "home/.agents/skills"
        self.claude.mkdir(parents=True)
        self.agents.mkdir(parents=True)
        environment = patch.dict(os.environ, {
            "BBOX_SKILLS_HOME": str(self.root / "store"),
            "BBOX_SKILLS_AGENT_DIRS": os.pathsep.join([str(self.claude), str(self.agents)]),
            "BBOX_SKILLS_LOCK": str(self.root / "lock.json"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.root / "toolkit"
        write_skill(self.repo / "skills/pdf-forms", "pdf-forms", "Fill and flatten PDF forms")
        write_skill(self.repo / "skills/chart-maker", "chart-maker", "Draw charts from CSV data")

    def run_skills(self, *arguments):
        output = io.StringIO()
        with patch.object(sys, "argv", ["skills", *arguments]), redirect_stdout(output):
            skills.main()
        return output.getvalue()

    def test_default_agent_dirs(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BBOX_SKILLS_AGENT_DIRS", None)
            self.assertEqual(
                skills.agent_dirs(),
                [
                    Path.home() / ".claude/skills",
                    Path.home() / ".agents/skills",
                    Path.home() / ".gemini/config/skills",
                ],
            )

    def test_local_install_list_search_and_show(self):
        self.run_skills("install", str(self.repo))
        source = self.root / "store/local--toolkit"
        self.assertTrue((source / "pdf-forms").is_symlink())
        self.assertEqual(json.loads((source / ".source.json").read_text())["skills"], ["chart-maker", "pdf-forms"])
        listing = self.run_skills("list")
        self.assertIn("local--toolkit: chart-maker, pdf-forms", listing)
        self.assertNotIn("Fill and flatten", listing)
        found = self.run_skills("list", "--search", "pdf csv")
        self.assertLess(found.index("pdf-forms"), found.index("chart-maker"))
        self.assertNotIn("chart-maker", self.run_skills("list", "--search", "flatten"))
        shown = self.run_skills("show", "pdf-forms")
        self.assertIn(f"Base directory: {self.repo / 'skills/pdf-forms'}", shown)
        self.assertIn("Other files: scripts/", shown)
        self.assertIn("Body of pdf-forms.", shown)

    def test_search_matches_words_and_router_summarises_large_sources(self):
        for name, description in [
            ("react-forms", "Build forms with React components"), ("react-tables", "Render data tables in React"),
            ("react-charts", "Chart rendering for React dashboards"), ("ui-kit", "Shared UI primitives"),
            ("queue-runner", "Guides for rebuilding background queues"),
        ]:
            write_skill(self.repo / "skills" / name, name, description)
        (self.repo / "skills/queue-runner/SKILL.md").write_text(
            "---\nname: queue-runner\ndescription: Guides for rebuilding background queues\n---\n\nKafka topics, kafka consumers and kafka offsets. Mentions helm once.\n")
        self.run_skills("install", str(self.repo))
        found = self.run_skills("list", "--search", "ui")
        self.assertIn("ui-kit", found)
        self.assertNotIn("queue-runner", found)
        self.assertTrue(self.run_skills("list", "--search", "react table").startswith("react-tables "))
        self.assertIn("queue-runner", self.run_skills("list", "--search", "kafka"))
        self.assertIn("No skills match 'helm'", self.run_skills("list", "--search", "helm"))
        missing = self.run_skills("list", "--search", "terraform")
        self.assertIn("No skills match 'terraform'", missing)
        self.assertIn("local--toolkit: 7 skills: chart, pdf, queue, react, ui", missing)
        self.run_skills("init")
        self.run_skills("show", "ui-kit")
        self.run_skills("show", "ui-kit")
        description = skills.frontmatter(self.claude / "skill-finder/SKILL.md")["description"]
        self.assertIn("Often used: ui-kit.", description)
        self.assertIn("local--toolkit (7 skills: chart, pdf, queue, react, ui)", description)
        self.assertNotIn("queue-runner", description)
        self.assertNotIn("react-tables", description)

    def test_human_listing_groups_and_aligns(self):
        self.run_skills("install", str(self.repo))
        self.run_skills("pin", "pdf-forms")
        lines = self.run_skills("list", "--human").splitlines()
        self.assertTrue(lines[0].startswith(f"local--toolkit  2 skills  {self.repo}"))
        self.assertEqual(lines[1], "   chart-maker  Draw charts from CSV data")
        self.assertEqual(lines[2], " * pdf-forms    Fill and flatten PDF forms")
        self.assertIn("2 skills from 1 source ·", lines[-1])
        found = self.run_skills("list", "-H", "--search", "pdf")
        self.assertIn('Results for "pdf"  1 skill', found)
        self.assertIn("pdf-forms  [local--toolkit] Fill and flatten", found)

    def test_top_level_skills_directory_is_preferred(self):
        write_skill(self.repo / ".agents/skills/dev-only", "dev-only", "Repository maintenance helper")
        self.run_skills("install", str(self.repo))
        self.assertEqual([skill["name"] for skill in skills.installed()], ["chart-maker", "pdf-forms"])
        self.run_skills("install", str(self.repo), "-s", "dev-only")
        self.assertIn("dev-only", [skill["name"] for skill in skills.installed()])
        flat = self.root / "flat"
        write_skill(flat / ".claude/skills/hidden-home", "hidden-home", "Only lives in a dot directory")
        self.run_skills("install", str(flat))
        self.assertTrue((self.root / "store/local--flat/hidden-home").is_symlink())

    def test_selective_install_rejects_unknown_skill(self):
        with self.assertRaises(SystemExit):
            self.run_skills("install", str(self.repo), "--skill", "missing")
        self.assertFalse((self.root / "store/local--toolkit").exists())
        self.run_skills("install", str(self.repo), "-s", "pdf-forms")
        self.assertEqual([skill["name"] for skill in skills.installed()], ["pdf-forms"])

    def test_router_pin_and_remove(self):
        self.run_skills("install", str(self.repo))
        self.assertEqual(list(self.claude.iterdir()), [])
        self.run_skills("init")
        router = self.claude / "skill-finder/SKILL.md"
        meta = skills.frontmatter(router)
        self.assertIn("Topics by source: local--toolkit (chart-maker, pdf-forms).", meta["description"])
        self.assertTrue((self.agents / "skill-finder/SKILL.md").is_file())
        self.run_skills("pin", "pdf-forms")
        self.assertTrue((self.claude / "pdf-forms/SKILL.md").is_file())
        self.assertIn("pdf-forms*", self.run_skills("list"))
        self.assertIn("local--toolkit (chart-maker).", skills.frontmatter(router)["description"])
        self.run_skills("remove", "pdf-forms")
        self.assertFalse((self.claude / "pdf-forms").is_symlink())
        self.assertTrue((self.repo / "skills/pdf-forms/SKILL.md").is_file())
        self.run_skills("remove", "local--toolkit")
        self.assertFalse((self.root / "store/local--toolkit").exists())
        self.assertTrue(skills.frontmatter(router)["description"].startswith("0 on-demand skills"))

    def test_well_known_archive_install_verifies_digest(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            archive.add(self.repo / "skills/pdf-forms", arcname="pdf-forms")
        payload = buffer.getvalue()
        index = {"skills": [{"name": "pdf-forms", "type": "archive", "url": "/.well-known/agent-skills/pdf-forms.tar.gz",
                             "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}]}

        class Response:
            ok = True

            def __init__(self, content):
                self.content = content

            def json(self):
                return json.loads(self.content)

            def raise_for_status(self):
                pass

        def get(url, timeout):
            return Response(json.dumps(index).encode() if url.endswith("index.json") else payload)

        with patch("bbox.skills.requests.get", side_effect=get):
            self.run_skills("install", "skills.example.com")
            self.assertTrue((self.root / "store/skills.example.com/pdf-forms/SKILL.md").is_file())
            index["skills"][0]["digest"] = "sha256:" + "0" * 64
            with self.assertRaises(SystemExit):
                self.run_skills("update", "skills.example.com")

    def test_migrate_moves_locked_skills_and_keeps_the_rest(self):
        write_skill(self.agents / "shadcn", "shadcn", "Use shadcn components")
        write_skill(self.agents / "handmade", "handmade", "Not recorded anywhere")
        (self.claude / "shadcn").symlink_to(self.agents / "shadcn")
        (self.claude / "handmade").symlink_to(self.agents / "handmade")
        (self.root / "lock.json").write_text(json.dumps({"skills": {"shadcn": {
            "source": "shadcn/ui", "sourceType": "github", "sourceUrl": "https://github.com/shadcn/ui.git"}}}))
        preview = self.run_skills("migrate")
        self.assertIn("Dry run", preview)
        self.assertTrue((self.agents / "shadcn").is_dir())
        self.run_skills("migrate", "--apply")
        self.assertTrue((self.root / "store/shadcn--ui/shadcn/SKILL.md").is_file())
        self.assertFalse((self.agents / "shadcn").exists())
        self.assertFalse((self.claude / "shadcn").is_symlink())
        self.assertTrue((self.claude / "handmade/SKILL.md").is_file())
        meta = json.loads((self.root / "store/shadcn--ui/.source.json").read_text())
        self.assertEqual(meta, {"type": "git", "url": "https://github.com/shadcn/ui.git", "skills": ["shadcn"]})


if __name__ == "__main__":
    unittest.main()
