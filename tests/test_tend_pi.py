import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest

from bbox import tend

EXTENSION = Path(tend.__file__).parent / "pi" / "tend.ts"
PI = """
import { spawn } from "node:child_process";
const { default: extension } = await import(process.argv[1]);
const tools = {};
const handlers = {};
const say = (kind, value) => console.log(JSON.stringify([kind, value]));
const result = (text) => ({ content: [{ type: "text", text }] });
extension({
  on: (name, handler) => { handlers[name] = handler; },
  registerTool: (registered) => { tools[registered.name] = registered; },
  sendMessage: (message, options) => say(options.triggerTurn ? "woken" : "ignored", message.content),
  exec: (command, args) => new Promise((done) => spawn(command, args).on("close", done)),
});
const executeTool = async (name, args, { signal, onUpdate }) =>
  ({ result: await tools[name].execute("1/1", args, signal, onUpdate, { cwd: process.cwd() }) });
try {
  say("returned", (await tools.monitor.execute("1", JSON.parse(process.argv[2]), undefined, undefined, { executeTool })).content[0].text);
} catch (error) {
  say("refused", error.message);
}
const ending = new AbortController();
const context = { mode: process.argv[3], signal: ending.signal, hasPendingMessages: () => false };
handlers.turn_end({ outcome: "completed", toolResults: [] }, context).then(() => say("settled", null));
process.stdin.on("data", (line) => String(line).trim() === "abort" ? ending.abort() : handlers.session_shutdown());
"""


class PiExtensionTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.gate = Path(state.name) / "gate"
        self.held = f"until [ -e {self.gate} ]; do sleep 0.1; done"
        self.env = {
            **os.environ,
            "T3CODE_THREAD_ID": "thread:1",
            "XDG_STATE_HOME": state.name,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        }

    def monitor(self, mode="rpc", **params):
        pi = subprocess.Popen(
            ["node", "--input-type=module", "-e", PI, EXTENSION.as_uri(), json.dumps(params), mode],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(pi.wait)
        self.addCleanup(pi.stdout.close)
        self.addCleanup(pi.stdin.close)
        self.addCleanup(self.gate.touch)
        return pi

    def next(self, pi):
        return json.loads(pi.stdout.readline())

    def test_the_tool_returns_at_once_and_every_event_wakes_the_agent_once(self):
        pi = self.monitor(command=f"echo \"it's READY\"; {self.held}; exit 3", match="it's READY")
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        kind, event = self.next(pi)
        self.assertEqual(kind, "woken")
        self.assertIn("matched\n  it's READY\nStill running", event)
        self.gate.touch()
        kind, event = self.next(pi)
        self.assertEqual(kind, "woken")
        self.assertIn("failed with status 3", event)
        self.assertNotIn("matched", event)

    def test_a_check_is_repeated_until_it_succeeds(self):
        pi = self.monitor(check=f"[ -e {self.gate} ]", every="1s")
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        self.gate.touch()
        self.assertIn("finished", self.next(pi)[1])

    def test_a_job_that_cannot_start_is_refused(self):
        kind, message = self.next(self.monitor(command="true", look="soon"))
        self.assertEqual(kind, "refused")
        self.assertIn("'soon' is not a duration", message)

    def test_a_job_is_either_a_command_or_a_check(self):
        for given in ({}, {"command": "true", "check": "true"}):
            with self.subTest(given=given):
                self.assertEqual(self.next(self.monitor(**given)), ["refused", "Give either command or check."])

    def test_a_one_shot_agent_does_not_finish_before_the_next_event(self):
        pi = self.monitor(mode="print", command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.gate.touch()
        self.assertEqual([self.next(pi)[0], self.next(pi)[0]], ["woken", "settled"])

    def test_a_delegated_agent_does_not_finish_before_the_next_event(self):
        self.env["T3CODE_THREAD_ID"] = "thread:delegated-task:1"
        pi = self.monitor(command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.gate.touch()
        self.assertEqual([self.next(pi)[0], self.next(pi)[0]], ["woken", "settled"])

    def test_a_one_shot_agent_that_is_stopped_finishes_at_once(self):
        pi = self.monitor(mode="print", command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        pi.stdin.write("abort\n")
        pi.stdin.flush()
        self.assertEqual(self.next(pi)[0], "settled")

    def test_a_killed_follower_does_not_end_the_watch(self):
        pi = self.monitor(command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        table = tend.processes()
        (follower,) = (pid for pid in tend.tree(pi.pid, table) if table[pid].name.lower().startswith("python"))
        os.kill(follower, signal.SIGKILL)
        self.gate.touch()
        self.assertIn("finished", self.next(pi)[1])

    def test_jobs_stop_when_the_session_ends(self):
        pi = self.monitor(command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        pi.stdin.write("end\n")
        pi.stdin.flush()
        self.assertIn("stopped after", self.next(pi)[1])


if __name__ == "__main__":
    unittest.main()
