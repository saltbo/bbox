# agent-run

An agent runs shell commands through `agent-run`, and is never left waiting on one without knowing what it is doing.

## Scenarios

- **A command that finishes behaves as if run directly.** Its output, exit status, and any change of directory reach the agent unchanged, and no job is left behind.
- **A silent command wakes the agent.** After `AGENT_RUN_IDLE` seconds without new output, the agent gets the output so far, status 75, the job's id, and how to check, keep waiting on, or stop it. The command keeps running.
- **A command that keeps talking still wakes the agent** after `AGENT_RUN_LIMIT` seconds of one wait.
- **Waiting again resumes where the last wait stopped.** `agent-run wait <id>` prints only the output since then, and ends with the command's status once it finishes.
- **The agent can look before deciding.** `agent-run status <id>` shows the process tree with CPU use and the last lines of output.
- **Stopping ends everything the command started**, including the processes of a pipeline.
- **A job does not outlive its agent.** Once the agent process that started a job has exited, the job is stopped when the next job starts.
