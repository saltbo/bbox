# tend

An agent hands a command or a wait to `tend`, says what it cares about, and is woken only when there is something to look at. It works for any agent that is told when a background command ends. Pi is not, so an extension gives it a `monitor` tool that runs `tend` and wakes it, and takes over its `bash` tool.

## Scenarios

- **An event ends the wait, not the work.** `tend run` and `tend until` return at the first event with status 0 while the job runs on, and `tend next <id>` returns at the next one.
- **The end of a job carries its own status.** The last event shows the final lines of output, and `tend` exits with the command's status.
- **The agent names what it cares about.** Output lines that match `--match` are events. In a repeated check, the same line is an event once.
- **Signs of trouble need no asking.** The first line that looks like a crash, a missing command or module, a refused permission, a taken port, or a full disk or memory is an event.
- **A wait that is longer than expected is reported.** The first look comes at twice the median of past successful runs of the same command in the same directory, but not within the first minute, or after 10 minutes for one never seen. Later looks come 10, 20 and then every 40 minutes. `--look` sets the next one.
- **A job that does nothing is reported.** After 5 minutes without output, CPU use, or a new process, the event says that the job may be stuck. A sleeping process counts as an expected wait.
- **Nothing is hidden for good.** `tend log <id>` reads the full output, during the run and for a day after it.
- **A job outlives the command that started it.** An agent may stop its background commands after a time limit, with every process below them. The job runs on, and `tend next <id>` picks it up again. This also keeps a development server up, even one that another job started.
- **Agents share one machine.** Many of them can start, list, and read jobs at the same time, and other users of the machine cannot read them.
- **`tend` stops a job only when asked, or when its agent is gone.** Both end every process the job started, apart from one that made itself a daemon.
- **A command started without `tend` can still be watched.** `tend watch <output file>` returns at the first sign of trouble, of being stuck, or of taking long, and otherwise ends with the command. The command has to keep that file open, as background commands of an agent do.
- **A check that cannot run ends the wait.** `tend until` fails when its command is not found or not executable, instead of repeating it.
- **Pi's `monitor` tool returns at once, and each event wakes Pi once.** Pi can go on with other work or end its turn. The jobs stop when its session ends.
- **A command that Pi underestimates does not block it.** After 2 minutes in the foreground, or the shorter timeout that Pi set, a `bash` command moves to the background and runs on, because the timeout is only Pi's guess. Pi gets the output so far, and is woken when the command is in trouble, stuck, or slow, and when it ends, with its exit status. A script that calls `bash` as a tool waits for the whole result.
- **Where Pi answers only once, it does not finish while a job or such a command runs.** This holds for a task delegated by T3 Code and for `pi -p`. The turn stays open until the next event, so the answer has the outcome in it. Stopping Pi ends that wait.
- **T3 Code shows a thread as waiting while a job runs**, and keeps its Pi alive.
