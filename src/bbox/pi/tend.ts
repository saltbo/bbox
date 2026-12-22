const EVENT = /^\[tend [0-9a-f]{6} #(\d+)\] [^\n]*\n(?:  [^\n]*\n)*(?:Still running\.|Full output:)[^\n]*/gm;
const STARTED = /^\[tend ([0-9a-f]{6})\] started: /m;

const DELEGATED = process.env.T3CODE_THREAD_ID?.startsWith("thread:delegated-task:") ?? false;

const text = (result: any): string => result.content.map((part: any) => part.text ?? "").join("");
const quote = (value: string): string => `'${value.replaceAll("'", `'\\''`)}'`;

export default function (pi: any) {
  const running = new Set<string>();
  let undelivered = 0;

  pi.on("message_start", (event: any) => {
    if (event.message.customType === "monitor") undelivered--;
  });

  pi.on("turn_end", async (event: any, ctx: any) => {
    const closesWhenDone = DELEGATED || ctx.mode === "print" || ctx.mode === "json";
    if (!closesWhenDone || event.outcome !== "completed" || event.toolResults.length > 0) return;
    while (running.size > 0 && undelivered === 0 && !ctx.hasPendingMessages() && !ctx.signal?.aborted) {
      await new Promise((resolve) => setTimeout(resolve, 200));
    }
  });

  pi.on("session_shutdown", async () => {
    await Promise.all([...running].map((id) => pi.exec("tend", ["stop", id])));
  });

  pi.registerTool({
    name: "monitor",
    label: "monitor",
    description:
      "Run a command or a wait in the background and be woken when there is something to look at: a line that matches, " +
      "a sign of trouble, a job that seems stuck or takes longer than usual, and the end. Use it for builds, tests, CI, " +
      "deployments and any other long wait. It returns at once, so go on with other work or end your turn. " +
      "Do not poll. Read the full output with `tend log <id>` and stop the job with `tend stop <id>`.",
    parameters: {
      type: "object",
      properties: {
        command: { type: "string", description: "The shell command to run" },
        until: { type: "boolean", description: "Repeat the command as a check until it exits 0" },
        every: { type: "string", description: "Time between checks with until, such as 30s (the default)" },
        match: { type: "string", description: "Regular expression for output lines you want to be woken for" },
        look: { type: "string", description: "When to report a job that is still running, such as 1h" },
      },
      required: ["command"],
    },
    async execute(_id: string, params: any, _signal: any, _onUpdate: any, ctx: any) {
      const options = ["--follow"];
      if (params.match) options.push("--match", quote(params.match));
      if (params.look) options.push("--look", quote(params.look));
      if (params.until && params.every) options.push("--every", quote(params.every));
      const command = `tend ${params.until ? "until" : "run"} ${options.join(" ")} -- ${quote(params.command)}`;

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
          .executeTool("bash", { command }, { signal: new AbortController().signal, onUpdate: read })
          .then(({ result }: any) => {
            read(result);
            if (!job) return reject(new Error(text(result)));
            running.delete(job);
            if (!ended) wake(`[tend ${job}] can no longer be watched\n${text(result).slice(-2000)}`);
          }, reject);
      });
      return {
        content: [{ type: "text", text: `Job ${id} is running. You will be woken at its next event. Full output: tend log ${id}` }],
        details: {},
      };
    },
  });
}
