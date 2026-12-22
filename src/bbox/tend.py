"""Run or wait for something, and speak up only when an agent should look."""

import argparse
from collections import deque, namedtuple
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import time

FIRST_LOOK = 600
LONGEST_LOOK = 2400
STILL = 300
SHORTEST_OVERDUE = 60
KEEP_ENDED = 24 * 3600
KEEP_DURATIONS = 10
SHOWN_LINES = 20
AGENTS = {"claude", "codex", "pi", "agy", "opencode", "grok"}
OWNER = "TEND_OWNER"
TROUBLE = re.compile(
    r"Traceback \(most recent call last\)|\bpanic: |\bfatal( error)?: |\bFATAL\b|Segmentation fault"
    r"|panicked at |out of memory|EADDRINUSE|[Aa]ddress already in use|ModuleNotFoundError|Cannot find module|ENOSPC|No space left on device|Permission denied|command not found"
)


def home():
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "tend"


def seconds(text):
    found = re.fullmatch(r"(\d+)([smh]?)", text)
    if not found or int(found[1]) == 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a duration such as 90s, 20m or 1h")
    return int(found[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[found[2]]


def pattern(text):
    try:
        re.compile(text)
    except re.error as error:
        raise argparse.ArgumentTypeError(f"{text!r} is not a regular expression: {error}") from error
    return text


def duration(value):
    value = int(value)
    if value < 60:
        return f"{value}s"
    if value < 3600:
        return f"{value // 60}m{value % 60:02d}s"
    return f"{value // 3600}h{value % 3600 // 60:02d}m"


class Attention:
    """Decide when a job is worth an agent's attention."""

    def __init__(self, started, match=None, usual=None, look=None, distinct=False):
        self.started = started
        self.match = re.compile(match) if match else None
        self.usual = usual
        self.distinct = distinct
        self.seen = set()
        self.trouble_reported = False
        self.still_reported = False
        self.active_at = started
        self.activity = None
        self.interval = FIRST_LOOK
        self.look_at = started + (look or (max(2 * usual, SHORTEST_OVERDUE) if usual else FIRST_LOOK))

    def output(self, lines, now):
        if lines:
            self.active_at = now
            self.still_reported = False
        matched = [line for line in lines if self.match and self.match.search(line)]
        if self.distinct:
            matched = [line for line in dict.fromkeys(matched) if line not in self.seen]
            self.seen.update(matched)
        events = [("matched", matched)] if matched else []
        trouble = [line for line in lines if TROUBLE.search(line) and line not in matched]
        if trouble and not self.trouble_reported:
            self.trouble_reported = True
            events.append(("possible trouble", trouble))
        return events

    def processes(self, activity, sleeping, now):
        if activity != self.activity or sleeping:
            self.activity = activity
            self.active_at = now
            self.still_reported = False
        if now - self.active_at < STILL or self.still_reported:
            return []
        self.still_reported = True
        return [(f"may be stuck: no output, CPU use or new process for {duration(now - self.active_at)}", [])]

    def clock(self, now):
        if now < self.look_at:
            return []
        self.look_at = now + self.interval
        self.interval = min(self.interval * 2, LONGEST_LOOK)
        usual = f", usually {duration(self.usual)}" if self.usual else ""
        return [(f"still running after {duration(now - self.started)}{usual}", [])]

    def look_after(self, delay, now):
        self.look_at = now + delay


def write(path, text):
    draft = path.with_name(f".{path.name}.{os.getpid()}")
    draft.write_text(text)
    draft.replace(path)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


Process = namedtuple("Process", "parent group cpu name")


def processes():
    table = {}
    listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,time=,comm="], capture_output=True, text=True, check=True)
    for row in listing.stdout.splitlines():
        pid, parent, group, cpu, name = row.split(None, 4)
        table[int(pid)] = Process(int(parent), int(group), cpu, os.path.basename(name).lstrip("-"))
    return table


def tree(root, table):
    children = {}
    for pid, process in table.items():
        children.setdefault(process.parent, []).append(pid)
    found, pending = [], [root]
    while pending:
        pid = pending.pop()
        if pid in table:
            found.append(pid)
            pending.extend(children.get(pid, []))
    return found


def owner():
    table = processes()
    pid = os.getppid()
    outermost = pid
    while pid in table and pid > 1:
        if table[pid].name in AGENTS:
            return pid
        outermost = pid
        pid = table[pid].parent
    return int(os.environ.get(OWNER, outermost))


def writers(path):
    listing = subprocess.run(["lsof", "-F", "pa", "--", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    pid, found = None, set()
    for field in listing.stdout.splitlines():
        if field[0] == "p":
            pid = int(field[1:])
        elif field in ("aw", "au"):
            found.add(pid)
    return found


def terminate(child):
    table = processes()
    detached = [pid for pid, process in table.items() if process.group == child.pid]
    pids = {*tree(child.pid, table), *detached}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 5
        while pids and time.monotonic() < deadline:
            child.poll()
            pids = [pid for pid in pids if alive(pid)]
            time.sleep(0.05)


class Job:
    def __init__(self, directory):
        self.directory = directory
        self.id = directory.name
        self.log = directory / "log"
        self.events = directory / "events"
        self.cursor = directory / "cursor"
        self.look = directory / "look"
        self.stop = directory / "stop"
        self.supervisor = directory / "supervisor"

    @classmethod
    def find(cls, name):
        job = cls(home() / "jobs" / name)
        if not re.fullmatch(r"[0-9a-f]{6}", name) or not job.directory.is_dir():
            sys.exit(f"tend: no job {name}")
        return job

    @property
    def spec(self):
        return json.loads((self.directory / "spec").read_text())

    def recorded(self):
        return [json.loads(line) for line in self.events.read_text().splitlines()]

    def record(self, title, lines=(), status=None):
        with open(self.events, "a") as handle:
            handle.write(json.dumps({"title": title, "lines": list(lines), "status": status}) + "\n")

    def ended(self):
        return next((event for event in self.recorded() if event["status"] is not None), None)

    def supervised(self):
        return alive(int(self.supervisor.read_text()))

    def tail(self, count):
        with open(self.log, errors="replace") as handle:
            return [line.rstrip("\n") for line in deque(handle, maxlen=count)]


def history(spec):
    key = hashlib.sha256(f"{spec['cwd']}\0{spec['command']}".encode()).hexdigest()[:16]
    return home() / "history" / key


def past_durations(spec):
    path = history(spec)
    return json.loads(path.read_text()) if path.exists() else []


def known():
    found = []
    for directory in (home() / "jobs").glob("[0-9a-f]*"):
        try:
            job = Job(directory)
            found.append((job.events.stat().st_mtime, job))
        except FileNotFoundError:
            continue
    return [job for _, job in sorted(found, key=lambda entry: entry[0])]


def prune():
    with open(home() / "prune", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for job in known():
            if job.events.stat().st_mtime < time.time() - KEEP_ENDED and (job.ended() or not job.supervised()):
                removed = job.directory.with_name(f".{job.id}")
                job.directory.rename(removed)
                shutil.rmtree(removed)


def start(command, label, args, repeats):
    jobs = home() / "jobs"
    home().mkdir(mode=0o700, parents=True, exist_ok=True)
    jobs.mkdir(exist_ok=True)
    (home() / "history").mkdir(exist_ok=True)
    prune()
    name = secrets.token_hex(3)
    job = Job(jobs / f".{name}")
    job.directory.mkdir()
    spec = {
        "command": command,
        "label": label,
        "cwd": os.getcwd(),
        "match": args.match,
        "look": args.look,
        "repeats": repeats,
        "owner": owner(),
        "started": time.time(),
    }
    write(job.directory / "spec", json.dumps(spec))
    write(job.cursor, "0")
    job.log.touch()
    job.events.touch()
    write(job.supervisor, str(os.getpid()))
    job.directory.rename(jobs / name)
    job = Job(jobs / name)
    subprocess.run(
        [sys.executable, "-P", "-m", "bbox.tend", str(job.directory)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=open(job.directory / "supervisor.log", "w"),
        start_new_session=True,
        check=True,
    )
    print(f"[tend {job.id}] started: {label}\nFull output: {job.log}", file=sys.stderr if args.follow else sys.stdout, flush=True)
    return job


def supervise(directory):
    job = Job(Path(directory))
    supervisor = os.fork()
    if supervisor:
        write(job.supervisor, str(supervisor))
        return
    spec = job.spec
    past = past_durations(spec)
    attention = Attention(
        spec["started"],
        match=spec["match"],
        usual=statistics.median(past) if past else None,
        look=spec["look"],
        distinct=spec["repeats"],
    )
    with open(job.log, "ab") as log:
        child = subprocess.Popen(
            ["bash", "-c", spec["command"]],
            cwd=spec["cwd"],
            env={**os.environ, OWNER: str(spec["owner"])},
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            process_group=0,
        )
    sampled = 0
    with open(job.log, errors="replace") as output:
        partial = ""
        while True:
            status = child.poll()
            now = time.time()
            text = partial + output.read()
            *lines, partial = text.split("\n")
            if status is not None and partial:
                lines.append(partial)
            for title, shown in attention.output(lines, now):
                job.record(title, shown)
            if status is not None:
                return finish(job, spec, past, status, now)
            if job.stop.exists() or not alive(spec["owner"]):
                terminate(child)
                reason = "stopped" if job.stop.exists() else "stopped because its agent exited"
                return job.record(f"{reason} after {duration(now - spec['started'])}", status=143)
            if job.look.exists():
                attention.look_after(float(job.look.read_text()), now)
                job.look.unlink()
            events = attention.clock(now)
            if now - sampled >= 10:
                sampled = now
                events += attention.processes(*sample([child.pid]), now)
            for title, shown in events:
                job.record(title, shown or job.tail(5))
            time.sleep(0.2)


def sample(roots):
    table = processes()
    pids = {pid for root in roots for pid in tree(root, table)}
    return sorted((pid, table[pid].cpu) for pid in pids), any(table[pid].name == "sleep" for pid in pids)


def finish(job, spec, past, status, now):
    took = now - spec["started"]
    status = 128 - status if status < 0 else status
    if status == 0 and not spec["repeats"]:
        write(history(spec), json.dumps([*past, took][-KEEP_DURATIONS:]))
    outcome = "finished" if status == 0 else f"failed with status {status}"
    job.record(f"{outcome} after {duration(took)}", job.tail(SHOWN_LINES), status)


def excerpt(lines, source):
    hidden = len(lines) - SHOWN_LINES
    if hidden > 0:
        print(f"  … {hidden} earlier lines, see {source}")
    for line in lines[-SHOWN_LINES:]:
        print(f"  {line[:500]}")


def show(job, number, event, follow):
    print(f"[tend {job.id} #{number}] {event['title']}")
    excerpt(event["lines"], f"tend log {job.id}")
    if event["status"] is None:
        following = "You will be told of its next event." if follow else f"Next event: tend next {job.id}"
        print(f"Still running. {following}   Full output: tend log {job.id}   Stop: tend stop {job.id}")
    else:
        print(f"Full output: tend log {job.id}")
    sys.stdout.flush()


def attend(job, follow):
    while True:
        supervised = job.supervised()
        events = job.recorded()
        position = int(job.cursor.read_text())
        for number, event in enumerate(events[position:], position + 1):
            show(job, number, event, follow)
        write(job.cursor, str(len(events)))
        if events and events[-1]["status"] is not None:
            if position == len(events):
                show(job, len(events), events[-1], follow)
            return events[-1]["status"]
        if not supervised:
            sys.exit(f"tend: job {job.id} lost its supervisor, see {job.directory / 'supervisor.log'}")
        if len(events) > position and not follow:
            return 0
        time.sleep(0.2)


def run(args):
    command = args.command[0] if len(args.command) == 1 else shlex.join(args.command)
    return attend(start(command, command, args, repeats=False), args.follow)


def until(args):
    command = f"""while :; do
( {args.condition}
)
status=$?
case $status in 0|126|127) exit $status ;; esac
sleep {args.every}
done"""
    return attend(start(command, f"until {args.condition}", args, repeats=True), args.follow)


def watch(args):
    if not os.path.isfile(args.output):
        sys.exit(f"tend: no file {args.output}")
    attention = Attention(time.time(), look=args.look)
    recent = deque(maxlen=5)
    sampled = 0
    with open(args.output, errors="replace") as output:
        output.seek(args.after)
        while True:
            now = time.time()
            events = []
            if now - sampled >= 2:
                sampled = now
                roots = writers(args.output)
                if not roots:
                    print(f"tend: nothing writes to {args.output} any more", file=sys.stderr)
                    return 0
                events += attention.processes(*sample(roots), now)
            lines = output.read().splitlines()
            recent.extend(lines)
            events = attention.output(lines, now) + events + attention.clock(now)
            if events:
                for title, shown in events:
                    print(f"[tend] {title}")
                    excerpt(shown or list(recent), args.output)
                if args.follow:
                    print(f"Still running. You will be told of its next event.   Full output: {args.output}", flush=True)
                    continue
                again = shlex.join(["tend", "watch", "--look", "20m", args.output])
                print(f"Still running. Full output: {args.output}   To be told again, run in the background: {again}")
                return 0
            time.sleep(0.2)


def follow_up(args):
    job = Job.find(args.job)
    if args.look:
        write(job.look, str(args.look))
    return attend(job, args.follow)


def log(args):
    job = Job.find(args.job)
    if args.all or args.grep:
        with open(job.log, errors="replace") as handle:
            for number, line in enumerate(handle, 1):
                if args.all or re.search(args.grep, line):
                    print(line if args.all else f"{number}:{line}", end="")
        return 0
    print("\n".join(job.tail(args.lines)))
    return 0


def stop(args):
    job = Job.find(args.job)
    job.stop.touch()
    while not job.ended() and job.supervised():
        time.sleep(0.1)
    attend(job, follow=True)
    return 0


def jobs(_):
    for job in known():
        ended = job.ended()
        if ended:
            state = ended["title"]
        elif job.supervised():
            state = f"running for {duration(time.time() - job.spec['started'])}"
        else:
            state = "lost its supervisor"
        print(f"{job.id}  {state}  {job.spec['label'].splitlines()[0][:100]}")
    return 0


def parser():
    root = argparse.ArgumentParser(prog="tend", description=__doc__)
    commands = root.add_subparsers(dest="action", required=True)

    def add(name, handler, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(handler=handler)
        return sub

    def waiting(sub):
        sub.add_argument("--follow", action="store_true", help="print every event until the job ends, for Claude's Monitor")
        sub.add_argument("--look", type=seconds, metavar="TIME", help="when to report a job that is still running, such as 1h")

    def watching(sub):
        waiting(sub)
        sub.add_argument("--match", type=pattern, metavar="REGEX", help="report output lines that match")

    running = add("run", run, "Run a command and return at its first event")
    watching(running)
    running.add_argument("command", nargs="+", help="the command, or one quoted shell line")
    condition = add("until", until, "Repeat a check until it succeeds")
    watching(condition)
    condition.add_argument("--every", type=seconds, default=30, metavar="TIME", help="time between checks, 30s by default")
    condition.add_argument("condition", help="a quoted shell line that exits 0 once the wait is over")
    outside = add("watch", watch, "Return at the first event of a command that was not started by tend")
    outside.add_argument("--follow", action="store_true", help="print every event until the command ends")
    outside.add_argument("--after", type=int, default=0, metavar="BYTES", help="skip this much of the output")
    outside.add_argument("--look", type=seconds, metavar="TIME", help="when to report that it is still running, 10m by default")
    outside.add_argument("output", help="the file the command writes its output to")
    following = add("next", follow_up, "Return at the job's next event")
    waiting(following)
    following.add_argument("job")
    reading = add("log", log, "Show a job's output, also while it runs")
    reading.add_argument("job")
    selection = reading.add_mutually_exclusive_group()
    selection.add_argument("-n", "--lines", type=int, default=100, help="how many of the last lines, 100 by default")
    selection.add_argument("--grep", type=pattern, metavar="REGEX", help="only matching lines, with their numbers")
    selection.add_argument("--all", action="store_true", help="everything")
    add("stop", stop, "Stop a job and every process it started").add_argument("job")
    add("list", jobs, "List jobs of the last day")
    return root


def main():
    args = parser().parse_args()
    return args.handler(args)


if __name__ == "__main__":
    supervise(sys.argv[1])
