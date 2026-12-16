"""Saltbo's advisor decides the questions agents would otherwise ask him.

  ask-advisor "question" [repo]        decide a question and print the ruling as JSON
  ask-advisor correct <id> "text"      record Saltbo's correction of a ruling
  ask-advisor                          talk to the advisor
"""

from datetime import datetime, timezone
from importlib.resources import as_file, files
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["decision", "reason", "cites", "confidence", "escalate"],
    "properties": {
        "decision": {"type": "string"},
        "reason": {"type": "string"},
        "cites": {"type": "array", "items": {"type": "string"}},
        "confidence": {"enum": ["high", "medium", "low"]},
        "escalate": {"type": "boolean"},
    },
}


def home():
    path = Path(os.environ.get("BBOX_ADVISOR_HOME", "~/.config/bstack/advisor")).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def claude(prompt_file):
    return [
        "claude", "--model", "claude-opus-5-5", "--effort", "high",
        "--permission-mode", "bypassPermissions",
        "--append-system-prompt-file", str(prompt_file),
    ]


def asker():
    if os.environ.get("T3CODE_THREAD_ID"):
        return "t3:" + os.environ["T3CODE_THREAD_ID"]
    if os.environ.get("HC_TERMINAL_ID"):
        return "hc:" + os.environ["HC_TERMINAL_ID"]
    return None


def append(entry):
    with open(home() / "rulings.jsonl", "a") as log:
        log.write(json.dumps(entry, ensure_ascii=False) + "\n")


def ask(question, repo):
    with as_file(files("bbox").joinpath("advisor/ADVISOR.md")) as prompt:
        run = subprocess.run(
            claude(prompt) + ["-p", "--output-format", "json", "--json-schema", json.dumps(SCHEMA),
                              f"repo: {repo}\n{question}"],
            cwd=home(), capture_output=True, text=True,
        )
    try:
        ruling = json.loads(run.stdout)["structured_output"]
        if not isinstance(ruling, dict):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        sys.exit(f"ask-advisor: the advisor gave no ruling. Ask Saltbo instead.\n{run.stdout}{run.stderr}")
    ruling = {"id": "r-" + secrets.token_hex(3), **ruling}
    append({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "asker": asker(), "repo": repo, "question": question, **ruling})
    print(json.dumps(ruling, ensure_ascii=False, indent=2))


def correct(ruling_id, text):
    log = home() / "rulings.jsonl"
    lines = log.read_text().splitlines() if log.exists() else []
    if ruling_id not in {json.loads(line).get("id") for line in lines if line.strip()}:
        sys.exit(f"ask-advisor: no ruling {ruling_id} in {log}")
    append({"time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "correction": ruling_id, "by": "saltbo", "text": text})
    print(f"recorded: {ruling_id} corrected")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if not args:
        os.chdir(home())
        with as_file(files("bbox").joinpath("advisor/ADVISOR.md")) as prompt:
            os.execvp("claude", claude(prompt))
    if args[0] in ("-h", "--help"):
        print(__doc__.strip())
    elif args[0] == "correct":
        if len(args) != 3:
            sys.exit(__doc__.strip())
        correct(args[1], args[2])
    elif len(args) > 2:
        sys.exit(__doc__.strip())
    else:
        ask(args[0], args[1] if len(args) == 2 else os.getcwd())
