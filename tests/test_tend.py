from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from bbox import tend


class AttentionTests(unittest.TestCase):
    def test_only_lines_that_match_are_reported(self):
        attention = tend.Attention(0, match="FAIL|ok")
        self.assertEqual(attention.output(["compiling"], 1), [])
        self.assertEqual(attention.output(["test a ok", "noise", "test b FAIL"], 2), [("matched", ["test a ok", "test b FAIL"])])

    def test_trouble_is_reported_once_without_being_asked_for(self):
        attention = tend.Attention(0, match="ok")
        self.assertEqual(attention.output(["panic: boom"], 1), [("possible trouble", ["panic: boom"])])
        self.assertEqual(attention.output(["panic: again"], 2), [])
        for line in ("bind: Address already in use", "Error: Cannot find module 'x'", "thread 'main' panicked at src/main.rs:2"):
            self.assertEqual(tend.Attention(0).output([line], 1), [("possible trouble", [line])])

    def test_a_repeated_check_reports_each_line_once(self):
        attention = tend.Attention(0, match="fail", distinct=True)
        self.assertEqual(attention.output(["lint fail", "lint fail"], 1), [("matched", ["lint fail"])])
        self.assertEqual(attention.output(["lint fail", "test fail"], 2), [("matched", ["test fail"])])

    def test_looks_at_an_unknown_command_grow_further_apart(self):
        attention = tend.Attention(0)
        looks = [now for now in range(0, 9001, 10) if attention.clock(now)]
        self.assertEqual(looks, [600, 1200, 2400, 4800, 7200])

    def test_a_known_command_is_reported_once_it_takes_twice_as_long_as_usual(self):
        attention = tend.Attention(0, usual=200)
        self.assertEqual(attention.clock(399), [])
        self.assertEqual(attention.clock(400), [("still running after 6m40s, usually 3m20s", [])])
        self.assertEqual(tend.Attention(0, usual=2).clock(59), [])

    def test_the_agent_can_put_the_next_look_off(self):
        self.assertEqual(tend.Attention(0, usual=10, look=3600).clock(3599), [])
        attention = tend.Attention(0)
        attention.look_after(3600, 100)
        self.assertEqual(attention.clock(3699), [])
        self.assertEqual(len(attention.clock(3700)), 1)

    def test_a_job_without_any_activity_is_reported_once(self):
        attention = tend.Attention(0)
        self.assertEqual(attention.processes([(1, "0:01")], False, 10), [])
        self.assertEqual(attention.processes([(1, "0:01")], False, 309), [])
        self.assertIn("may be stuck", attention.processes([(1, "0:01")], False, 310)[0][0])
        self.assertEqual(attention.processes([(1, "0:01")], False, 900), [])

    def test_cpu_use_output_and_sleep_count_as_activity(self):
        for name, act in {
            "cpu": lambda attention: attention.processes([(1, "0:02")], False, 200),
            "output": lambda attention: attention.output(["line"], 200),
            "sleep": lambda attention: attention.processes([(1, "0:01")], True, 200),
        }.items():
            with self.subTest(activity=name):
                attention = tend.Attention(0)
                attention.processes([(1, "0:01")], False, 10)
                act(attention)
                self.assertEqual(attention.processes(attention.activity, False, 400), [])


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.env = dict(os.environ, XDG_STATE_HOME=self.state)
        self.gate = Path(self.state) / "gate"
        self.held = f"until [ -e {self.gate} ]; do sleep 0.05; done"

    def tearDown(self):
        for directory in (Path(self.state) / "tend" / "jobs").glob("*"):
            self.tend("stop", directory.name)
        shutil.rmtree(self.state)

    def tend(self, *args):
        code = "import sys; from bbox.tend import main; sys.exit(main())"
        return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, env=self.env, cwd=self.state, timeout=30)

    def job(self, result):
        return re.search(r"\[tend (\w+)\] started", result.stdout)[1]

    def test_a_command_ends_with_its_own_status_and_output(self):
        result = self.tend("run", "--", "echo out; echo err >&2; exit 3")
        self.assertEqual(result.returncode, 3)
        self.assertIn("failed with status 3", result.stdout)
        self.assertIn("  out\n  err\n", result.stdout)

    def test_arguments_reach_the_command_unchanged(self):
        self.assertIn("  a  b|$HOME\n", self.tend("run", "--", "printf", "%s|%s\\n", "a  b", "$HOME").stdout)

    def test_an_event_returns_while_the_command_runs_on(self):
        first = self.tend("run", "--match", "READY", "--", f"echo secret; echo READY; {self.held}; echo bye")
        self.assertEqual(first.returncode, 0)
        self.assertIn("READY", first.stdout.split("matched")[1])
        self.assertNotIn("  bye", first.stdout)
        job = self.job(first)
        self.assertEqual(self.tend("log", job, "--all").stdout, "secret\nREADY\n")
        self.assertEqual(self.tend("log", job, "--grep", "READ").stdout, "2:READY\n")
        self.assertEqual(self.tend("log", job, "-n", "1").stdout, "READY\n")
        self.gate.touch()
        last = self.tend("next", job)
        self.assertEqual(last.returncode, 0)
        self.assertIn("finished", last.stdout)
        self.assertNotIn("matched", last.stdout)

    def test_follow_prints_every_event_until_the_end(self):
        result = self.tend("run", "--follow", "--match", "tick", "--", "echo tick 1; sleep 1; echo tick 2; exit 4")
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout.count("matched"), 2)
        self.assertNotIn("started", result.stdout)
        self.assertIn("Still running. You will be told of its next event.", result.stdout)
        self.assertNotIn("tend next", result.stdout)

    def test_until_ends_when_the_check_succeeds(self):
        first = self.tend("until", "--every", "1s", "--match", "pending", f"echo pending; [ -e {self.gate} ]")
        self.assertIn("pending", first.stdout)
        self.gate.touch()
        last = self.tend("next", self.job(first))
        self.assertEqual(last.returncode, 0)
        self.assertIn("finished", last.stdout)

    def test_until_ends_when_the_check_cannot_run(self):
        self.assertEqual(self.tend("until", "no-such-command-here").returncode, 127)

    def test_a_look_can_be_asked_for_and_uses_past_durations(self):
        first = self.tend("run", "--look", "1s", "--", self.held)
        self.assertEqual(first.returncode, 0)
        self.assertIn("still running after 1s", first.stdout)
        self.gate.touch()
        self.assertEqual(self.tend("next", self.job(first)).returncode, 0)
        (record,) = (Path(self.state) / "tend" / "history").iterdir()
        self.assertEqual(len(json.loads(record.read_text())), 1)

    def test_stop_ends_every_process_of_the_job(self):
        job = self.job(self.tend("run", "--match", "up", "--", "(sleep 61 &); echo up; sleep 61 | cat"))
        table = tend.processes()
        supervisor = int((Path(self.state) / "tend" / "jobs" / job / "supervisor").read_text())
        (command,) = (pid for pid, process in table.items() if process.parent == supervisor)
        pids = [pid for pid, process in table.items() if process.group == command]
        self.assertEqual([table[pid].name for pid in pids].count("sleep"), 2)
        self.assertEqual(self.tend("stop", job).returncode, 0)
        self.assertFalse(any(tend.alive(pid) for pid in pids))

    def test_a_job_outlives_the_process_tree_that_started_it(self):
        ready = Path(self.state) / "ready"
        code = "import sys; from bbox.tend import main; sys.exit(main())"
        started = subprocess.Popen(
            [sys.executable, "-c", code, "run", "--", f"touch {ready}; {self.held}"],
            env=self.env, cwd=self.state, stdout=subprocess.PIPE, text=True,
        )
        job = re.search(r"\[tend (\w+)\]", started.stdout.readline())[1]
        while not ready.exists():
            time.sleep(0.02)
        tend.terminate(started)
        started.communicate()
        self.gate.touch()
        self.assertIn("finished", self.tend("next", job).stdout)

    def test_agents_can_start_and_list_jobs_at_the_same_time(self):
        with ThreadPoolExecutor(12) as pool:
            started = [pool.submit(self.tend, "run", "--", "true") for _ in range(6)]
            listed = [pool.submit(self.tend, "list") for _ in range(6)]
        self.assertEqual([(run.result().returncode, run.result().stderr) for run in started + listed], [(0, "")] * 12)

    def test_only_the_owner_can_read_jobs(self):
        self.tend("run", "--", "true")
        self.assertEqual((Path(self.state) / "tend").stat().st_mode & 0o777, 0o700)

    def test_ended_jobs_are_removed_after_a_day(self):
        old = self.job(self.tend("run", "--", "true"))
        directory = Path(self.state) / "tend" / "jobs" / old
        os.utime(directory / "events", (0, 0))
        new = self.job(self.tend("run", "--", "true"))
        self.assertEqual([entry.name for entry in directory.parent.iterdir()], [new])

    def test_the_output_of_a_job_that_ran_for_days_is_kept(self):
        job = self.job(self.tend("run", "--match", "up", "--", f"echo up; {self.held}"))
        directory = Path(self.state) / "tend" / "jobs" / job
        os.utime(directory, (0, 0))
        self.gate.touch()
        self.tend("next", job)
        os.utime(directory, (0, 0))
        self.tend("run", "--", "true")
        self.assertEqual(self.tend("log", job).stdout, "up\n")

    def test_a_job_without_its_supervisor_is_not_listed_as_running(self):
        job = self.job(self.tend("run", "--match", "up", "--", f"echo up; {self.held}"))
        supervisor = int((Path(self.state) / "tend" / "jobs" / job / "supervisor").read_text())
        os.kill(supervisor, 9)
        while tend.alive(supervisor):
            time.sleep(0.02)
        self.assertIn(f"{job}  lost its supervisor", self.tend("list").stdout)
        self.gate.touch()

    def test_a_job_started_inside_another_job_outlives_it(self):
        code = "import sys; from bbox.tend import main; sys.exit(main())"
        nested = shlex.join([sys.executable, "-c", code, "run", "--match", "READY", "--", f"echo READY; {self.held}"])
        outer = self.tend("run", nested)
        self.assertEqual(outer.returncode, 0)
        inner = re.findall(r"\[tend (\w+)\] started", outer.stdout)[1]
        time.sleep(1)
        self.assertIn(f"{inner}  running", self.tend("list").stdout)

    def test_a_job_ends_with_the_agent_that_started_it(self):
        job = self.job(self.tend("run", "--match", "up", "--", f"echo up; {self.held}"))
        directory = Path(self.state) / "tend" / "jobs" / job
        agent = subprocess.Popen(["sleep", "60"])
        started = subprocess.Popen(
            [sys.executable, "-c", "from unittest.mock import patch; from bbox import tend; import sys\n"
             f"with patch.object(tend, 'owner', return_value={agent.pid}): sys.exit(tend.main())",
             "run", "--", self.held],
            env=self.env, cwd=self.state, stdout=subprocess.PIPE, text=True,
        )
        started.stdout.readline()
        agent.kill()
        agent.wait()
        output, _ = started.communicate(timeout=20)
        self.assertIn("its agent exited", output)
        self.assertIsNone(tend.Job(directory).ended())

    def test_a_command_started_elsewhere_can_be_watched(self):
        output = Path(self.state) / "output"
        with open(output, "w") as handle:
            other = subprocess.Popen(["bash", "-c", f"echo quiet; {self.held}"], stdout=handle)
        first = self.tend("watch", "--look", "1s", str(output))
        self.assertIn("[tend] still running after 1s\n  quiet\nStill running.", first.stdout)
        code = "import sys; from bbox.tend import main; sys.exit(main())"
        follower = subprocess.Popen(
            [sys.executable, "-c", code, "watch", "--follow", "--after", "6", str(output)],
            env=self.env, stdout=subprocess.PIPE, text=True,
        )
        with open(output, "a") as handle:
            handle.write("panic: one\n")
        self.assertEqual([follower.stdout.readline() for _ in range(2)], ["[tend] possible trouble\n", "  panic: one\n"])
        self.assertIn("You will be told of its next event.", follower.stdout.readline())
        self.gate.touch()
        other.wait()
        self.assertEqual((follower.communicate(timeout=20)[0], follower.returncode), ("", 0))
        last = self.tend("watch", str(output))
        self.assertEqual((last.returncode, last.stdout), (0, ""))

    def test_an_unknown_job_is_refused(self):
        result = self.tend("next", "ffffff")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no job ffffff", result.stderr)


if __name__ == "__main__":
    unittest.main()
