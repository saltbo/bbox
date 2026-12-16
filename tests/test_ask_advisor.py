"""Exercise ask-advisor with a stubbed Claude and a temporary ruling log."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bbox import ask_advisor

RULING = {"decision": "Use YAML.", "reason": "The repo's config is YAML.", "cites": ["build@7"],
          "confidence": "high", "escalate": False}


def claude_output(structured):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps({"structured_output": structured}), stderr="")


class AskAdvisorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bbox-advisor-test-")
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = patch.dict(os.environ, {"BBOX_ADVISOR_HOME": str(self.home), "T3CODE_THREAD_ID": "thread-1"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("HC_TERMINAL_ID", None)

    def log(self):
        return [json.loads(line) for line in (self.home / "rulings.jsonl").read_text().splitlines()]

    def ask(self, *args, structured=RULING):
        out = io.StringIO()
        with patch("bbox.ask_advisor.subprocess.run", return_value=claude_output(structured)) as run, redirect_stdout(out):
            ask_advisor.main(list(args))
        return run, json.loads(out.getvalue())

    def test_a_question_gets_a_logged_ruling(self):
        run, ruling = self.ask("YAML or TOML?", "/repo")
        command = run.call_args.args[0]
        prompt = Path(command[command.index("--append-system-prompt-file") + 1])
        self.assertIn("Saltbo's advisor", prompt.read_text())
        self.assertEqual(command[-1], "repo: /repo\nYAML or TOML?")
        self.assertEqual(run.call_args.kwargs["cwd"], self.home)
        self.assertRegex(ruling["id"], r"^r-[0-9a-f]{6}$")
        self.assertEqual(ruling["decision"], "Use YAML.")
        entry, = self.log()
        self.assertEqual((entry["id"], entry["asker"], entry["repo"], entry["question"]),
                         (ruling["id"], "t3:thread-1", "/repo", "YAML or TOML?"))

    def test_repository_defaults_to_the_working_directory(self):
        run, _ = self.ask("Which?")
        self.assertEqual(run.call_args.args[0][-1], f"repo: {os.getcwd()}\nWhich?")

    def test_no_ruling_means_ask_saltbo(self):
        with patch("bbox.ask_advisor.subprocess.run", return_value=claude_output(None)):
            with self.assertRaises(SystemExit) as stop:
                ask_advisor.main(["Which?", "/repo"])
        self.assertIn("Ask Saltbo instead", str(stop.exception.code))
        self.assertFalse((self.home / "rulings.jsonl").exists())

    def test_a_correction_names_a_known_ruling(self):
        _, ruling = self.ask("YAML or TOML?", "/repo")
        with redirect_stdout(io.StringIO()):
            ask_advisor.main(["correct", ruling["id"], "TOML, because the tool reads TOML."])
        correction = self.log()[-1]
        self.assertEqual((correction["correction"], correction["by"], correction["text"]),
                         (ruling["id"], "saltbo", "TOML, because the tool reads TOML."))
        with self.assertRaises(SystemExit):
            ask_advisor.main(["correct", "r-000000", "unknown"])
        self.assertEqual(len(self.log()), 2)


if __name__ == "__main__":
    unittest.main()
