# ask-advisor

An agent that would ask Saltbo a question asks his advisor instead, and gets a ruling it can act on, so its work does not stop.

## Scenarios

- **A question gets a ruling.** `ask-advisor "question" [repo]` prints `id`, `decision`, `reason`, `cites`, `confidence` and `escalate` as JSON. The repository defaults to the working directory.
- **Each question is decided alone.** Every call starts a new Claude session with the advisor's prompt, so concurrent questions run side by side and never see each other. Earlier questions reach it only through the ruling log.
- **Every ruling is logged.** One line per ruling in `~/.config/bstack/advisor/rulings.jsonl`, with its time, the asker's T3 thread or hc terminal, the repository and the question. `BBOX_ADVISOR_HOME` moves that directory.
- **What is his to decide comes back to him.** With `escalate: true`, the decision is the advisor's recommendation, and the asker takes it to Saltbo.
- **No ruling, no guess.** When the advisor returns no ruling, the command exits non-zero and tells the asker to ask Saltbo.
- **Saltbo corrects a ruling by its id.** `ask-advisor correct <id> "text"` appends his correction, which later rulings on the same kind of question follow. An unknown id is refused.
- **Saltbo can talk to the advisor.** `ask-advisor` with no arguments opens it in a Claude session.
