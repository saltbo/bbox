import { createBashToolDefinition, createLocalBashOperations } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { closeSync, fstatSync, mkdtempSync, openSync, readSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const EVENT = /^\[tend [0-9a-f]{6} #(\d+)\] [^\n]*\n(?:  [^\n]*\n)*(?:Still running\.|Full output:)[^\n]*/gm;
const STARTED = /^\[tend ([0-9a-f]{6})\] started: /m;

const WATCHED = /^\[tend\] [^\n]*\n(?:(?:  |\[tend\] )[^\n]*\n)*Still running\.[^\n]*/gm;
const FOREGROUND_MS = Number(process.env.TEND_FOREGROUND_MS ?? 120_000);
const SHOWN_LINES = 20;

const DELEGATED = process.env.T3CODE_THREAD_ID?.startsWith("thread:delegated-task:") ?? false;

const since = (started: number): string => {
  const seconds = Math.round((Date.now() - started) / 1000);
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m${String(seconds % 60).padStart(2, "0")}s`;
};

const lastLines = (path: string): string[] => {
  const file = openSync(path, "r");
  const end = Buffer.alloc(16384);
  const size = readSync(file, end, 0, end.length, Math.max(0, fstatSync(file).size - end.length));
  closeSync(file);
  const shown = String(end.subarray(0, size)).trimEnd();
  return shown ? shown.split("\n").slice(-SHOWN_LINES).map((line) => line.slice(0, 500)) : [];
};

const text = (result: any): string => result.content.map((part: any) => part.text ?? "").join("");

export default function (pi: any) {
  const running = new Map<string, () => Promise<unknown>>();
  let undelivered = 0;
  let outputs: string | undefined;
  let commands = 0;

  const wake = (content: string) => {
    undelivered++;
    pi.sendMessage({ customType: "monitor", content, display: true }, { triggerTurn: true, deliverAs: "steer" });
  };

  pi.on("message_start", (event: any) => {
    if (event.message.customType === "monitor") undelivered--;
  });

  pi.on("turn_end", async (event: any, ctx: any) => {
    const answersOnce = DELEGATED || ctx.mode === "print" || ctx.mode === "json";
    if (!answersOnce || event.outcome !== "completed" || event.toolResults.length > 0) return;
    while (running.size > 0 && undelivered === 0 && !ctx.hasPendingMessages() && !ctx.signal?.aborted) {
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
  });

  pi.on("session_shutdown", async () => {
    await Promise.all([...running.values()].map((stop) => stop()));
    if (outputs) rmSync(outputs, { recursive: true, force: true });
  });

  pi.registerTool({
    name: "tend",
    label: "tend",
    description: "Runs one job for the monitor tool, which is the one to call.",
    exposure: "deferred",
    parameters: {
      type: "object",
      properties: { args: { type: "array", items: { type: "string" } } },
      required: ["args"],
    },
    execute: (_id: string, { args }: any, signal: any, onUpdate: any, ctx: any) =>
      new Promise((resolve, reject) => {
        let output = "";
        const result = () => ({ content: [{ type: "text", text: output }], details: {} });
        const read = (chunk: string) => {
          output += chunk;
          onUpdate?.(result());
        };
        const follow = (command: string[]) => {
          const child = spawn("tend", command, { cwd: ctx.cwd, signal, stdio: ["ignore", "pipe", "pipe"] });
          child.stdout.setEncoding("utf8").on("data", read);
          child.stderr.setEncoding("utf8").on("data", read);
          child.on("error", (error: Error) => (signal?.aborted ? resolve(result()) : reject(error)));
          child.on("close", (_status: number, killedBy: string) => {
            const job = output.match(STARTED)?.[1];
            if (killedBy && job && !signal?.aborted) follow(["next", "--follow", job]);
            else resolve(result());
          });
        };
        follow(args);
      }),
  });

  const watchToTheEnd = (ctx: any, ending: Promise<any>, stop: () => void, report: { command: string; started: number; output: string; seen: number; group?: string }) => {
    const { command, started, output, seen, group } = report;
    const watching = new AbortController();
    let reported = 0;
    ctx.executeTool("tend", { args: ["watch", "--follow", "--after", String(seen), output] }, {
      signal: watching.signal,
      onUpdate: (result: any) => {
        const events = text(result).match(WATCHED) ?? [];
        events.slice(reported).forEach((event) => wake(`${event}   Stop: kill -- -${group}`));
        reported = events.length;
      },
    });
    const ended = (outcome: string) => {
      running.delete(output);
      watching.abort();
      const title = `[bash] ${outcome} after ${since(started)}: ${command.split("\n", 1)[0].slice(0, 200)}`;
      wake([title, ...lastLines(output).map((line) => `  ${line}`), `Full output: ${output}`].join("\n"));
    };
    const finishing = ending.then(
      ({ exitCode }) => ended(exitCode === 0 ? "finished" : `failed with status ${exitCode}`),
      () => ended("was stopped"),
    );
    running.set(output, () => {
      stop();
      return finishing;
    });
  };

  const handingOver = (ctx: any) => ({
    exec: async (command: string, cwd: string, { onData, signal, timeout, env }: any) => {
      outputs ??= mkdtempSync(join(tmpdir(), "pi-bash-"));
      const output = join(outputs, String(++commands));
      const started = Date.now();
      const file = openSync(output, "a+");
      const chunk = Buffer.alloc(65536);
      let seen = 0;
      const passOn = () => {
        for (let size; (size = readSync(file, chunk, 0, chunk.length, seen)) > 0; seen += size) onData(Buffer.from(chunk.subarray(0, size)));
      };

      const stopping = new AbortController();
      const stop = () => stopping.abort();
      if (signal?.aborted) stop();
      signal?.addEventListener("abort", stop);

      let group: string | undefined;
      const ending = createLocalBashOperations().exec(`echo $$; exec >>'${output}' 2>&1; ${command}`, cwd, {
        onData: (data: Buffer) => {
          const announced = group ? null : String(data).match(/^(\d+)\n/);
          if (announced) group = announced[1];
          onData(announced ? data.subarray(announced[0].length) : data);
        },
        signal: stopping.signal,
        env,
      });

      let limit: any;
      const passing = setInterval(passOn, 100);
      const overdue = new Promise<undefined>((resolve) => {
        limit = setTimeout(resolve, timeout > 0 ? Math.min(timeout * 1000, FOREGROUND_MS) : FOREGROUND_MS);
      });
      let result: any;
      try {
        result = await Promise.race([ending, overdue]);
      } catch (error) {
        rmSync(output, { force: true });
        throw error;
      } finally {
        clearInterval(passing);
        clearTimeout(limit);
        signal?.removeEventListener("abort", stop);
        passOn();
        closeSync(file);
      }
      if (result) {
        rmSync(output, { force: true });
        return result;
      }

      watchToTheEnd(ctx, ending, stop, { command, started, output, seen, group });
      onData(
        Buffer.from(
          `\n[Still running after ${since(started)}, so it moved to the background. A message will wake you with its result when it ends, and before that if it needs a look. ` +
            `Do not run it again, watch it, or sleep until then: go on with other work, or end your turn. Output: ${output}   Stop: kill -- -${group}]`,
        ),
      );
      return { exitCode: 0 };
    },
  });

  const bash = createBashToolDefinition(process.cwd());
  pi.registerTool({
    ...bash,
    description:
      `${bash.description.replace(" Optionally provide a timeout in seconds.", "")} A command that takes longer than ${FOREGROUND_MS / 1000} seconds, ` +
      "or than its timeout, is not stopped: it moves to the background, and you are woken when it ends or needs a look.",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string", description: "Shell command to execute" },
        timeout: { type: "number", description: `Seconds to wait before it moves to the background, at most ${FOREGROUND_MS / 1000} (the default)` },
      },
      required: ["command"],
    },
    execute: (id: string, params: any, signal: any, onUpdate: any, ctx: any) => {
      const calledByATool = id.includes("/");
      const tool = calledByATool ? bash : createBashToolDefinition(ctx.cwd, { operations: handingOver(ctx) });
      return tool.execute(id, params, signal, onUpdate, ctx);
    },
  });

  pi.registerTool({
    name: "monitor",
    label: "monitor",
    description:
      "Run a command or a wait in the background and be woken when there is something to look at: a line that matches, " +
      "a sign of trouble, a job that seems stuck or takes longer than usual, and the end. One call reports all of them. Use it for builds, tests, CI, " +
      "deployments and any other long wait. It returns at once, so go on with other work or end your turn. " +
      "Do not poll. To bring up a server, use bash instead with `tend run --match '<ready line>' -- <command>`, which " +
      "returns once the server is ready and keeps it up. Read the full output with `tend log <id>` and stop the job with `tend stop <id>`.",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string", description: "A shell command to run once, such as a build. Give either this or check" },
        check: { type: "string", description: "A shell command to repeat until it exits 0, such as one that asks whether a deployment is done" },
        every: { type: "string", description: "Time between two runs of check, such as 30s (the default)" },
        match: { type: "string", description: "Regular expression for output lines to wake you for, such as ERROR|FAILED. Without it, only a crash or a similar failure wakes you before the end" },
        look: { type: "string", description: "When to report a job that is still running, such as 1h" },
      },
    },
    async execute(_id: string, params: any, _signal: any, _onUpdate: any, ctx: any) {
      if (!params.command === !params.check) throw new Error("Give either command or check.");
      const args = [params.check ? "until" : "run", "--follow"];
      if (params.match) args.push("--match", params.match);
      if (params.look) args.push("--look", params.look);
      if (params.check && params.every) args.push("--every", params.every);
      args.push("--", params.check || params.command);

      let job: string | undefined;
      let reported = 0;
      let ended = false;
      const id = await new Promise<string>((resolve, reject) => {
        const read = (result: any) => {
          const output = text(result);
          job ??= output.match(STARTED)?.[1];
          if (!job) return;
          const started = job;
          running.set(started, () => pi.exec("tend", ["stop", started]));
          resolve(job);
          for (const [event, number] of output.matchAll(EVENT)) {
            if (Number(number) <= reported) continue;
            reported = Number(number);
            ended = !event.includes("\nStill running.");
            wake(event);
          }
        };
        ctx
          .executeTool("tend", { args }, { signal: new AbortController().signal, onUpdate: read })
          .then(({ result }: any) => {
            read(result);
            if (!job) return reject(new Error(text(result)));
            running.delete(job);
            if (!ended) wake(`[tend ${job}] can no longer be watched\n${text(result).slice(-2000)}`);
          }, reject);
      });
      return {
        content: [{ type: "text", text: `Job ${id} is running. Each of its events will wake you until it ends, so do not watch it again. Full output: tend log ${id}` }],
        details: {},
      };
    },
  });
}
