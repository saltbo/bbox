import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import unittest

from bbox import tend

EXTENSION = Path(tend.__file__).parent / "pi" / "tend.ts"
PI_PACKAGE = """
import { spawn } from "node:child_process";
export const createLocalBashOperations = () => ({
  exec: (command, cwd, { onData, signal, timeout }) => new Promise((resolve, reject) => {
    const child = spawn("bash", ["-c", command], { cwd, detached: true, stdio: ["ignore", "pipe", "pipe"] });
    const kill = (reason) => { process.kill(-child.pid); reject(new Error(reason)); };
    if (timeout) setTimeout(kill, timeout * 1000, `timeout:${timeout}`).unref();
    signal?.addEventListener("abort", () => kill("aborted"));
    child.stdout.on("data", onData);
    child.stderr.on("data", onData);
    child.on("close", (exitCode) => resolve({ exitCode }));
  }),
});
export const createBashToolDefinition = (cwd, { operations = createLocalBashOperations() } = {}) => ({
  name: "bash",
  description: "Execute a bash command.",
  execute: async (id, { command, timeout }, signal) => {
    let output = "";
    const { exitCode } = await operations.exec(command, cwd, { onData: (data) => { output += data; }, signal, timeout });
    return { content: [{ type: "text", text: `${output}|${exitCode}` }] };
  },
});
"""
PI = """
import { spawn } from "node:child_process";
import { registerHooks } from "node:module";
registerHooks({
  resolve: (name, context, next) => name === "@earendil-works/pi-coding-agent"
    ? { url: `data:text/javascript,${encodeURIComponent(process.env.PI_PACKAGE)}`, shortCircuit: true }
    : next(name, context),
});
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
const executeTool = async (name, args, { signal, onUpdate }) => {
  try {
    return { result: await tools[name].execute("1/1", args, signal, onUpdate, { cwd: process.cwd() }) };
  } catch (error) {
    if (name === "tend" && signal.aborted) say("failed", error.message);
    return { result: result(error.message), isError: true };
  }
};
try {
  const [tool, id, params] = JSON.parse(process.argv[2]);
  say("returned", (await tools[tool].execute(id, params, undefined, undefined, { executeTool, cwd: process.cwd() })).content[0].text);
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
            "TMPDIR": state.name,
            "PI_PACKAGE": PI_PACKAGE,
            "TEND_FOREGROUND_MS": "1000",
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        }

    def monitor(self, mode="rpc", **params):
        return self.call("monitor", params, mode)

    def bash(self, command, mode="rpc", id="1", **params):
        return self.call("bash", {"command": command, **params}, mode, id)

    def call(self, tool, params, mode, id="1"):
        pi = subprocess.Popen(
            ["node", "--input-type=module", "-e", PI, EXTENSION.as_uri(), json.dumps([tool, id, params]), mode],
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

    def test_a_short_bash_command_answers_as_usual(self):
        pi = self.bash("echo out; echo err >&2; printf end; exit 3")
        self.assertEqual(self.next(pi), ["returned", "out\nerr\nend|3"])
        self.assertEqual(self.next(pi)[0], "settled")
        self.assertEqual(self.next(self.bash("echo 'open"))[1][-2:], "|2")

    def test_a_bash_command_that_takes_long_moves_to_the_background(self):
        pi = self.bash(f"echo early; {self.held}; echo 'panic: late'; sleep 1; exit 3")
        kind, answer = self.next(pi)
        self.assertEqual(kind, "returned")
        self.assertRegex(answer, r"^early\n\n\[Still running after 1s, so it moved to the background")
        self.assertEqual(self.next(pi)[0], "settled")
        self.gate.touch()
        kind, event = self.next(pi)
        self.assertEqual(kind, "woken")
        self.assertRegex(event, r"^\[tend\] possible trouble\n  panic: late\nStill running\.")
        kind, end = self.next(pi)
        self.assertEqual(kind, "woken")
        self.assertRegex(end, r"^\[bash\] failed with status 3 after \ds: echo early")
        self.assertIn("  early\n  panic: late\nFull output: ", end)

    def test_the_agent_can_stop_a_command_that_moved_to_the_background(self):
        pi = self.bash("sleep 60")
        stop = re.search(r"Stop: (kill -- -\d+)", self.next(pi)[1])[1]
        self.assertEqual(self.next(pi)[0], "settled")
        subprocess.run(stop, shell=True, check=True)
        self.assertIn("[bash] ", self.next(pi)[1])

    def test_a_timeout_moves_a_command_to_the_background_instead_of_ending_it(self):
        self.env["TEND_FOREGROUND_MS"] = "60000"
        pi = self.bash(f"{self.held}; echo done", timeout=1)
        self.assertIn("Still running after 1s", self.next(pi)[1])
        self.assertEqual(self.next(pi)[0], "settled")
        self.gate.touch()
        self.assertRegex(self.next(pi)[1], r"^\[bash\] finished after ")

    def test_a_one_shot_agent_waits_for_a_command_that_moved_to_the_background(self):
        pi = self.bash(self.held, mode="print")
        self.assertEqual(self.next(pi)[0], "returned")
        self.gate.touch()
        self.assertEqual([self.next(pi)[0], self.next(pi)[0]], ["woken", "settled"])

    def test_commands_in_the_background_stop_when_the_session_ends(self):
        pi = self.bash(f"{self.held}; sleep 60")
        self.assertEqual([self.next(pi)[0], self.next(pi)[0]], ["returned", "settled"])
        pi.stdin.write("end\n")
        pi.stdin.flush()
        self.assertIn("was stopped after", self.next(pi)[1])
        self.assertEqual(list(self.gate.parent.glob("pi-bash-*")), [])

    def test_a_script_that_calls_bash_gets_the_whole_result(self):
        self.assertEqual(self.next(self.bash("sleep 1.5; echo done", id="1/1")), ["returned", "done\n|0"])


if __name__ == "__main__":
    unittest.main()
