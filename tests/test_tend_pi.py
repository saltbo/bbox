import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from bbox import tend

EXTENSION = Path(tend.__file__).parent / "pi" / "tend.ts"
PI = """
import { spawn } from "node:child_process";
const { default: extension } = await import(process.argv[1]);
let tool;
const handlers = {};
const say = (kind, value) => console.log(JSON.stringify([kind, value]));
const result = (text) => ({ content: [{ type: "text", text }] });
extension({
  on: (name, handler) => { handlers[name] = handler; },
  registerTool: (registered) => { tool = registered; },
  sendMessage: (message, options) => say(options.triggerTurn ? "woken" : "ignored", message.content),
  exec: (command, args) => new Promise((done) => spawn(command, args).on("close", done)),
});
const executeTool = (_name, { command }, { onUpdate }) => new Promise((done) => {
  let output = "";
  const child = spawn("bash", ["-c", command]);
  const read = (chunk) => { output += chunk; onUpdate(result(output)); };
  child.stdout.on("data", read);
  child.stderr.on("data", read);
  child.on("close", () => done({ result: result(output + "\\n\\nCommand exited") }));
});
try {
  say("returned", (await tool.execute("1", JSON.parse(process.argv[2]), undefined, undefined, { executeTool })).content[0].text);
} catch (error) {
  say("refused", error.message);
}
const ending = new AbortController();
const context = { mode: "rpc", signal: ending.signal, hasPendingMessages: () => false };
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
            "XDG_STATE_HOME": state.name,
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        }

    def monitor(self, delegated=False, **params):
        pi = subprocess.Popen(
            ["node", "--input-type=module", "-e", PI, EXTENSION.as_uri(), json.dumps(params)],
            env={**self.env, "T3CODE_THREAD_ID": "thread:delegated-task:1" if delegated else "thread:1"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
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
        pi = self.monitor(command=f"[ -e {self.gate} ]", until=True, every="1s")
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        self.gate.touch()
        self.assertIn("finished", self.next(pi)[1])

    def test_a_job_that_cannot_start_is_refused(self):
        kind, message = self.next(self.monitor(command="true", look="soon"))
        self.assertEqual(kind, "refused")
        self.assertIn("'soon' is not a duration", message)

    def test_a_delegated_agent_does_not_finish_before_the_next_event(self):
        pi = self.monitor(delegated=True, command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.gate.touch()
        self.assertEqual([self.next(pi)[0], self.next(pi)[0]], ["woken", "settled"])

    def test_a_delegated_agent_that_is_stopped_finishes_at_once(self):
        pi = self.monitor(delegated=True, command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        pi.stdin.write("abort\n")
        pi.stdin.flush()
        self.assertEqual(self.next(pi)[0], "settled")

    def test_jobs_stop_when_the_session_ends(self):
        pi = self.monitor(command=self.held)
        self.assertEqual(self.next(pi)[0], "returned")
        self.assertEqual(self.next(pi)[0], "settled")
        pi.stdin.write("end\n")
        pi.stdin.flush()
        self.assertIn("stopped after", self.next(pi)[1])


if __name__ == "__main__":
    unittest.main()
