"""Run wrapped commands in real shells and check what the agent sees."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from bbox import agent_run

SHELLS = [shell for shell in ("bash", "zsh") if shutil.which(shell)]


class AgentRunTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        bin_dir = Path(self.home) / "bin"
        bin_dir.mkdir()
        entry = bin_dir / "agent-run"
        entry.write_text(f"#!{sys.executable}\nimport sys\nfrom bbox.agent_run import main\nsys.exit(main())\n")
        entry.chmod(0o755)
        self.env = dict(
            os.environ,
            AGENT_RUN_HOME=str(Path(self.home) / "jobs"),
            AGENT_RUN_IDLE="1",
            AGENT_RUN_LIMIT="30",
            PATH=f"{bin_dir}:{os.environ['PATH']}",
            PYTHONPATH=str(Path(agent_run.__file__).parents[1]),
        )

    def tearDown(self):
        for job in self.jobs():
            self.agent_run("stop", job.name)
        shutil.rmtree(self.home, ignore_errors=True)

    def jobs(self):
        root = Path(self.env["AGENT_RUN_HOME"])
        return sorted(root.iterdir()) if root.is_dir() else []

    def agent_run(self, *args, stdin=None):
        return subprocess.run(["agent-run", *args], input=stdin, capture_output=True, text=True, env=self.env)

    def run_wrapped(self, shell, command, after=""):
        wrapped = self.agent_run("wrap", stdin=command).stdout
        return subprocess.run([shell, "-c", wrapped + after], capture_output=True, text=True, env=self.env, cwd=self.home)

    def test_finished_command_keeps_output_status_and_directory(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_wrapped(shell, "echo out\ncd /\necho err >&2\n(exit 3)", '\necho "rc=$? pwd=$(pwd -P)"')
                self.assertEqual(result.stdout.splitlines(), ["out", "err", "rc=3 pwd=/"])
                self.assertEqual(self.jobs(), [])

    def test_silent_command_wakes_the_agent_and_keeps_running(self):
        for shell in SHELLS:
            with self.subTest(shell=shell):
                result = self.run_wrapped(shell, "echo start\nsleep 3\necho done")
                self.assertEqual(result.returncode, agent_run.STILL_RUNNING)
                self.assertIn("start", result.stdout)
                self.assertIn("no new output", result.stdout)
                (job,) = self.jobs()
                self.assertIn("running", self.agent_run("status", job.name).stdout)
                time.sleep(3)
                waited = self.agent_run("wait", job.name)
                self.assertEqual(waited.returncode, 0)
                self.assertIn("done", waited.stdout)
                self.assertNotIn("start", waited.stdout)
                self.assertEqual(self.jobs(), [])

    def test_stop_ends_the_whole_process_tree(self):
        marker = "agent-run-test-marker"
        result = self.run_wrapped(SHELLS[0], f"sleep 60 | cat # {marker}\n")
        self.assertEqual(result.returncode, agent_run.STILL_RUNNING)
        (job,) = self.jobs()
        pid = int((job / "pid").read_text())
        tree = agent_run.process_tree(pid)
        self.assertGreater(len(tree), 1)
        self.assertEqual(self.agent_run("stop", job.name).returncode, 0)
        self.assertFalse(any(agent_run.alive(member) for member in tree))
        self.assertEqual(self.jobs(), [])

    def test_job_of_an_exited_agent_is_stopped_when_the_next_job_starts(self):
        agent = subprocess.Popen(
            [SHELLS[0], "-c", self.agent_run("wrap", stdin="sleep 60 | cat").stdout],
            stdout=subprocess.DEVNULL, env=self.env, cwd=self.home,
        )
        self.assertEqual(agent.wait(timeout=20), agent_run.STILL_RUNNING)
        (job,) = self.jobs()
        owner = subprocess.Popen(["sleep", "60"])
        (job / "owner").write_text(str(owner.pid))
        tree = agent_run.process_tree(int((job / "pid").read_text()))
        self.run_wrapped(SHELLS[0], "true")
        self.assertTrue(all(agent_run.alive(member) for member in tree))
        owner.kill()
        owner.wait()
        self.run_wrapped(SHELLS[0], "true")
        self.assertFalse(any(agent_run.alive(member) for member in tree))
        self.assertEqual(self.jobs(), [])


if __name__ == "__main__":
    unittest.main()
