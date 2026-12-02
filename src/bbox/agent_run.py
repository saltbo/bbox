"""Run an agent's shell command so that waiting on it never goes on unseen.

An agent harness wakes an agent only when a command it waits on ends, so a
command that stalls keeps the agent waiting until the harness gives up on it.
``agent-run wrap`` turns a command into shell text that runs the command in
the background of the agent's own shell, with its output in a log, and streams
that log while it watches. When the command ends, the wrapper ends with its
output and exit status, as if the command had run directly. When the log has
been silent for ``AGENT_RUN_IDLE`` seconds, or the watch has lasted
``AGENT_RUN_LIMIT`` seconds, the wrapper ends with status 75 and leaves the
command running, which wakes the agent to look at it and decide.

Jobs live in ``$AGENT_RUN_HOME`` (default ``~/.local/state/agent-run/<id>/``)
with ``log``, ``pid``, ``offset``, and, once the command ends, ``rc``. A job
also records its ``owner``, the agent process whose shell started it. The
command outlives that shell on purpose, so a job whose owner has exited is
stopped the next time any job starts, and a command an agent forgot never
outlives the agent by long.
"""

import argparse
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time

STILL_RUNNING = 75
KEEP_FINISHED = 24 * 3600


def home():
    configured = os.environ.get("AGENT_RUN_HOME")
    if configured:
        return Path(configured)
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "agent-run"


def seconds(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def duration(value):
    value = int(value)
    return f"{value // 60}m{value % 60:02d}s" if value >= 60 else f"{value}s"


def wrap(command):
    """Shell text, for bash or zsh, that runs ``command`` under a watch."""
    root = home()
    root.mkdir(parents=True, exist_ok=True)
    template = shlex.quote(str(root / "XXXXXXXX"))
    return f"""__ar_d="$(mktemp -d {template})" || exit 1
echo "$PPID" >| "$__ar_d/owner"
{{ ( trap 'pwd -P >| "$__ar_d/cwd"' EXIT
{command}
); echo $? >| "$__ar_d/rc"; }} >| "$__ar_d/log" 2>&1 </dev/null &
agent-run watch "$__ar_d" "$!"; __ar_rc=$?
if [ -f "$__ar_d/rc" ]; then [ -s "$__ar_d/cwd" ] && cd "$(cat "$__ar_d/cwd")"; rm -rf "$__ar_d"; fi
(exit $__ar_rc)"""


def job_dir(job):
    path = Path(job)
    if path.is_absolute():
        return path
    return home() / job


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_int(path, default=None):
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return default


def finished(directory):
    rc = read_int(directory / "rc")
    if rc is not None:
        return rc
    pid = read_int(directory / "pid")
    if pid is not None and not alive(pid):
        time.sleep(0.1)
        return read_int(directory / "rc", 1)
    return None


def follow(directory, idle, limit):
    """Stream the log until the command ends or the watch should wake the agent."""
    log = directory / "log"
    offset = read_int(directory / "offset", 0)
    start = last_output = time.monotonic()
    pause = 0.02
    out = sys.stdout.buffer
    while True:
        rc = finished(directory)
        with open(log, "rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
        if chunk:
            out.write(chunk)
            out.flush()
            offset += len(chunk)
            last_output = time.monotonic()
            pause = 0.02
        if rc is not None:
            return rc
        now = time.monotonic()
        if now - last_output >= idle or now - start >= limit:
            (directory / "offset").write_text(str(offset))
            if now - last_output >= idle:
                reason = f"no new output for {duration(now - last_output)}"
            else:
                reason = f"still producing output after {duration(now - start)}"
            report_running(directory, reason)
            return STILL_RUNNING
        time.sleep(pause)
        pause = min(pause * 2, 1.0)


def report_running(directory, reason):
    job = directory.name
    print(
        f"""
[agent-run] Job {job} is still running ({reason}). It was left running; nothing was stopped.
A command whose output passes through a pipe such as grep or tail, or through RTK's compression, shows nothing until it ends, so silence alone does not mean it is stuck.
  agent-run status {job}   process tree with CPU use, and the last lines of output
  agent-run wait {job}     keep waiting; it wakes you again the same way
  agent-run stop {job}     stop the command and everything it started
Log: {directory / "log"}""",
        flush=True,
    )


def prune():
    root = home()
    if not root.is_dir():
        return
    cutoff = time.time() - KEEP_FINISHED
    for directory in root.iterdir():
        try:
            if not directory.is_dir():
                continue
            if finished(directory) is None:
                owner = read_int(directory / "owner")
                if owner is not None and not alive(owner):
                    terminate(directory)
            elif directory.stat().st_mtime < cutoff:
                shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            continue


def process_tree(pid):
    rows = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True).stdout.split()
    children = {}
    for child, parent in zip(rows[::2], rows[1::2]):
        children.setdefault(int(parent), []).append(int(child))
    tree, pending = [], [pid]
    while pending:
        current = pending.pop()
        tree.append(current)
        pending.extend(children.get(current, []))
    return tree


def watch(directory, pid):
    directory = Path(directory)
    (directory / "pid").write_text(str(pid))
    prune()
    return follow(directory, seconds("AGENT_RUN_IDLE", 180), seconds("AGENT_RUN_LIMIT", 600))


def wait(job):
    directory = job_dir(job)
    if not directory.is_dir():
        print(f"agent-run: no job {job}", file=sys.stderr)
        return 2
    rc = follow(directory, seconds("AGENT_RUN_IDLE", 180), seconds("AGENT_RUN_LIMIT", 600))
    if rc != STILL_RUNNING or finished(directory) is not None:
        print(f"[agent-run] Job {directory.name} ended with status {rc}.", flush=True)
        shutil.rmtree(directory, ignore_errors=True)
    return rc


def describe(directory):
    pid = read_int(directory / "pid")
    rc = finished(directory)
    log = directory / "log"
    started = (directory / "pid").stat().st_mtime if pid is not None else directory.stat().st_mtime
    state = f"ended with status {rc}" if rc is not None else "running"
    silent = time.time() - log.stat().st_mtime if log.exists() else 0
    print(f"{directory.name}  {state}  pid {pid}  started {duration(time.time() - started)} ago  output last changed {duration(silent)} ago")
    print(f"  log: {log}")
    return pid, rc


def status(job=None):
    if job is None:
        prune()
        root = home()
        jobs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime) if root.is_dir() else []
        if not jobs:
            print("agent-run: no jobs")
        for directory in jobs:
            describe(directory)
        return 0
    directory = job_dir(job)
    if not directory.is_dir():
        print(f"agent-run: no job {job}", file=sys.stderr)
        return 2
    pid, rc = describe(directory)
    if rc is None and pid is not None:
        pids = ",".join(str(p) for p in process_tree(pid))
        table = subprocess.run(["ps", "-o", "pid,ppid,%cpu,state,etime,command", "-p", pids], capture_output=True, text=True).stdout
        for line in table.splitlines():
            print(f"  {line[:160]}")
    lines = (directory / "log").read_text(errors="replace").splitlines()[-20:] if (directory / "log").exists() else []
    print("  last output:" if lines else "  no output yet")
    for line in lines:
        print(f"  | {line}")
    return 0


def terminate(directory):
    pid = read_int(directory / "pid")
    tree = process_tree(pid) if pid is not None and alive(pid) else []
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for member in tree:
            try:
                os.kill(member, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 5
        while any(alive(member) for member in tree) and time.monotonic() < deadline:
            time.sleep(0.1)
        tree = [member for member in tree if alive(member)]
        if not tree:
            break
    shutil.rmtree(directory, ignore_errors=True)


def stop(job):
    directory = job_dir(job)
    if read_int(directory / "pid") is None:
        print(f"agent-run: no job {job}", file=sys.stderr)
        return 2
    terminate(directory)
    print(f"[agent-run] Job {directory.name} stopped.")
    return 0


def main():
    parser = argparse.ArgumentParser(prog="agent-run", description="Run an agent's command so that a long or stuck one wakes the agent")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("wrap", help="Read a command on stdin and print it wrapped for bash or zsh")
    watching = commands.add_parser("watch", help="Stream a job started by wrapped shell text (used by that text)")
    watching.add_argument("directory")
    watching.add_argument("pid", type=int)
    for name, help_text in (("wait", "Keep waiting on a job that is still running"), ("stop", "Stop a job and every process it started")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("job")
    listing = commands.add_parser("status", help="Show a job's processes and recent output, or list all jobs")
    listing.add_argument("job", nargs="?")
    args = parser.parse_args()
    if args.command == "wrap":
        print(wrap(sys.stdin.read().rstrip("\n")))
        return 0
    if args.command == "watch":
        return watch(args.directory, args.pid)
    return {"wait": wait, "stop": stop, "status": status}[args.command](args.job)


if __name__ == "__main__":
    sys.exit(main())
