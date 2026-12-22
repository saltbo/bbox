import { spawn } from "node:child_process";

const EVENT = /^\[tend [0-9a-f]{6} #(\d+)\] [^\n]*\n(?:  [^\n]*\n)*(?:Still running\.|Full output:)[^\n]*/gm;
const STARTED = /^\[tend ([0-9a-f]{6})\] started: /m;

const DELEGATED = process.env.T3CODE_THREAD_ID?.startsWith("thread:delegated-task:") ?? false;

const text = (result: any): string => result.content.map((part: any) => part.text ?? "").join("");

export default function (pi: any) {
  const running = new Set<string>();
  let undelivered = 0;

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
    await Promise.all([...running].map((id) => pi.exec("tend", ["stop", id])));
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
          child.on("error", reject);
          child.on("close", (_status: number, killedBy: string) => {
            const job = output.match(STARTED)?.[1];
            if (killedBy && job && !signal?.aborted) follow(["next", "--follow", job]);
            else resolve(result());
          });
        };
        follow(args);
      }),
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

      const wake = (content: string) => {
        undelivered++;
        pi.sendMessage({ customType: "monitor", content, display: true }, { triggerTurn: true, deliverAs: "steer" });
      };

      let job: string | undefined;
      let reported = 0;
      let ended = false;
      const id = await new Promise<string>((resolve, reject) => {
        const read = (result: any) => {
          const output = text(result);
          job ??= output.match(STARTED)?.[1];
          if (!job) return;
          running.add(job);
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
