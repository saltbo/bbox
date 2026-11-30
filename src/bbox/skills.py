"""Keep agent skills outside agent-scanned directories and load them on demand.

Skills live in ``~/.local/share/bbox/skills/<source>/<skill>/``. Agent skill
directories only hold a small router skill (and any pinned skills), so skill
descriptions stop occupying every session's context.
"""

import argparse
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urljoin, urlparse

import requests
import yaml

ROUTER = "skill-finder"
META = ".source.json"
SKIPPED_DIRECTORIES = {".git", "node_modules", "__pycache__", ".venv"}
SAFE_NAME = re.compile(r"[A-Za-z0-9][\w.-]*")
DESCRIPTION_BUDGET = 1200
USAGE = ".usage.json"
STOPWORDS = frozenset("""
a an and any are as at be by can do does etc for from how in into is it its need needs new not of on or other should
skill skills such than that the their them then these this those to use used user users using via what when which
will with you your ask asks all also more based include includes including code project projects app apps
application applications build building create creating make making work working
""".split())

GENERIC_VERBS = frozenset("add apply collect configure fix generate implement manage migrate resolve run setup write".split())


def fail(message):
    sys.exit(f"skills: {message}")


def store():
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return Path(os.environ.get("BBOX_SKILLS_HOME") or Path(base) / "bbox/skills")


def agent_dirs():
    value = os.environ.get("BBOX_SKILLS_AGENT_DIRS")
    if value:
        return [Path(item).expanduser() for item in value.split(os.pathsep) if item]
    return [
        Path.home() / ".claude/skills",
        Path.home() / ".agents/skills",
        Path.home() / ".gemini/config/skills",
    ]


def lock_file():
    return Path(os.environ.get("BBOX_SKILLS_LOCK") or Path.home() / ".agents/.skill-lock.json")


def frontmatter(manifest):
    text = manifest.read_text(errors="replace")
    match = re.match(r"---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    if not match:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        data = dict(re.findall(r"^(name|description):\s*(.+)$", match.group(1), re.M))
    return data if isinstance(data, dict) else {}


def remove_path(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def load_meta(source_dir):
    try:
        return json.loads((source_dir / META).read_text())
    except (OSError, ValueError):
        return {}


def save_meta(source_dir, meta):
    (source_dir / META).write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")


# --- catalog ---------------------------------------------------------------

def pinned(directory):
    target = directory.resolve()
    for agent in agent_dirs():
        link = agent / directory.name
        if link.is_symlink() and link.resolve() == target:
            return True
    return False


def installed():
    root = store()
    skills = []
    if not root.is_dir():
        return skills
    for source in sorted(item for item in root.iterdir() if item.is_dir()):
        for directory in sorted(source.iterdir()):
            manifest = directory / "SKILL.md"
            if not manifest.is_file():
                continue
            meta = frontmatter(manifest)
            text = " ".join(str(meta.get(key) or "") for key in ("description", "when_to_use"))
            skills.append({
                "name": directory.name,
                "source": source.name,
                "dir": directory,
                "description": " ".join(text.split()),
                "pinned": pinned(directory),
            })
    counts = {}
    for skill in skills:
        counts[skill["name"]] = counts.get(skill["name"], 0) + 1
    for skill in skills:
        unique = counts[skill["name"]] == 1
        skill["ref"] = skill["name"] if unique else f"{skill['source']}/{skill['name']}"
    return skills


def resolve(reference):
    skills = installed()
    matches = [skill for skill in skills if reference in (skill["ref"], f"{skill['source']}/{skill['name']}")]
    if not matches:
        matches = [skill for skill in skills if skill["name"] == reference]
    if not matches:
        fail(f"no skill named {reference!r}; try `skills list --search {reference}`")
    if len(matches) > 1:
        fail(f"{reference!r} is ambiguous, use one of: " + ", ".join(skill["ref"] for skill in matches))
    return matches[0]


def normalize(word):
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith("ss") else word


def words(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def tokens(text):
    return [normalize(word) for word in words(text)]


def search(skills, query):
    """Rank skills by whole-word (or word-prefix) matches, weighting rare terms and names higher."""
    terms = list(dict.fromkeys(tokens(query)))
    terms = [term for term in terms if term not in STOPWORDS] or terms
    documents = []
    for skill in skills:
        try:
            body = (skill["dir"] / "SKILL.md").read_text(errors="replace")
        except OSError:
            body = ""
        mentions = {}
        for word in tokens(body):
            mentions[word] = mentions.get(word, 0) + 1
        documents.append(([(4.0, set(tokens(skill["name"]))), (2.0, set(tokens(skill["description"])))], mentions))

    def weight(term, document):
        fields, mentions = document
        for value, vocabulary in fields:
            if term in vocabulary or (len(term) >= 3 and any(word.startswith(term) for word in vocabulary)):
                return value
        # A passing mention in the instructions is noise; a recurring term is a real topic.
        return 0.5 if mentions.get(term, 0) >= 3 else 0.0

    hits = {term: [weight(term, document) for document in documents] for term in terms}
    rarity = {term: math.log(1 + len(documents) / (sum(1 for hit in hits[term] if hit) or 1)) for term in terms}
    ranked = []
    for index, skill in enumerate(skills):
        matched = [term for term in terms if hits[term][index]]
        if matched:
            # Matching every term counts for more than matching one term strongly.
            coverage = 0.5 + 0.5 * len(matched) / len(terms)
            ranked.append((-coverage * sum(hits[term][index] * rarity[term] for term in matched), skill["ref"], skill))
    ranked.sort(key=lambda item: item[:2])
    # Drop the long tail (mostly body-only mentions) behind a clearly better result.
    return [skill for score, _, skill in ranked if score <= ranked[0][0] * 0.3]


def source_topics(skills, limit=20):
    """Describe each source by its skill names when small, otherwise by the leading word of each name."""
    sources = {}
    for skill in skills:
        sources.setdefault(skill["source"], []).append(skill)
    topics = {}
    for source, members in sorted(sources.items(), key=lambda item: (-len(item[1]), item[0])):
        if len(members) <= 3:
            topics[source] = ", ".join(skill["ref"] for skill in members)
            continue
        ignored = set(tokens(source)) | STOPWORDS | GENERIC_VERBS
        leads = {}
        for skill in members:
            candidates = [word for word in words(skill["name"]) if normalize(word) not in ignored and not word.isdigit()]
            for word in candidates[:1] or words(skill["name"])[:1]:
                leads.setdefault(normalize(word), word)
        if len(leads) < 4:  # names share a prefix (asc-*, use-*): the second word is the topic
            for skill in members:
                candidates = [word for word in words(skill["name"]) if normalize(word) not in ignored and not word.isdigit()]
                for word in candidates[1:2]:
                    leads.setdefault(normalize(word), word)
        shown = list(leads.values())[:limit]
        topics[source] = f"{len(members)} skills: " + ", ".join(shown) + (", ..." if len(leads) > limit else "")
    return topics


def load_usage():
    try:
        return json.loads((store() / USAGE).read_text())
    except (OSError, ValueError):
        return {}


# --- sources ---------------------------------------------------------------

def slugify(text):
    return re.sub(r"[^\w.-]+", "--", text).strip("-") or "unknown"


def parse_source(spec):
    """Return (meta, slug) for a local path, owner/repo, git URL or well-known domain."""
    path = Path(spec).expanduser()
    if path.is_dir():
        path = path.resolve()
        return {"type": "local", "url": str(path)}, f"local--{slugify(path.name)}"
    if re.fullmatch(r"[\w.-]+/[\w.-]+", spec):
        return {"type": "git", "url": f"https://github.com/{spec}.git"}, slugify(spec)
    if re.fullmatch(r"[\w-]+(\.[\w-]+)+", spec):
        return {"type": "well-known", "url": f"https://{spec}"}, spec
    parsed = urlparse(spec)
    if spec.startswith("git@") or spec.endswith(".git") or parsed.netloc in ("github.com", "gitlab.com"):
        repository = re.sub(r"\.git$", "", spec.split(":")[-1] if spec.startswith("git@") else parsed.path)
        return {"type": "git", "url": spec}, slugify(repository.strip("/"))
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return {"type": "well-known", "url": f"{parsed.scheme}://{parsed.netloc}"}, parsed.netloc
    fail(f"cannot understand source {spec!r} (expected a directory, owner/repo, git URL or domain)")


def discover(root, fallback):
    """Map skill names to their directories under root."""
    found = {}
    for current, directories, files in os.walk(root):
        directories[:] = sorted(item for item in directories if item not in SKIPPED_DIRECTORIES)
        if "SKILL.md" not in files:
            continue
        directory = Path(current)
        directories[:] = []
        name = str(frontmatter(directory / "SKILL.md").get("name") or "")
        if not SAFE_NAME.fullmatch(name):
            name = fallback if directory == Path(root) else directory.name
        found.setdefault(name, directory)
    return found


def place(target, origin, link=False):
    remove_path(target)
    if link:
        target.symlink_to(origin, target_is_directory=True)
    else:
        shutil.copytree(origin, target, symlinks=True, ignore=shutil.ignore_patterns(".git"))


def download(url):
    response = requests.get(url, timeout=60)
    response.raise_for_status()
    return response.content


def fetch_well_known(base, wanted, target):
    for prefix in ("agent-skills", "skills"):
        index_url = f"{base}/.well-known/{prefix}/index.json"
        response = requests.get(index_url, timeout=60)
        if response.ok:
            break
    else:
        fail(f"{base} does not publish a skills index under /.well-known/")
    names = []
    for entry in response.json().get("skills", []):
        name = str(entry.get("name") or "")
        if not SAFE_NAME.fullmatch(name) or (wanted and name not in wanted):
            continue
        with tempfile.TemporaryDirectory(prefix="bbox-skills-") as temporary:
            root = Path(temporary)
            if entry.get("url"):
                url = urljoin(index_url, entry["url"])
                content = download(url)
                digest = str(entry.get("digest") or "")
                if digest.startswith("sha256:") and hashlib.sha256(content).hexdigest() != digest[7:]:
                    fail(f"digest mismatch for {name} from {url}")
                if entry.get("type") == "archive" or url.endswith((".tar.gz", ".tgz")):
                    with tarfile.open(fileobj=io.BytesIO(content)) as archive:
                        archive.extractall(root, filter="data")
                else:
                    (root / "SKILL.md").write_bytes(content)
            else:
                for relative in entry.get("files", []):
                    if Path(relative).is_absolute() or ".." in Path(relative).parts:
                        fail(f"unsafe file path {relative!r} in {index_url}")
                    destination = root / relative
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(download(urljoin(index_url, f"{name}/{relative}")))
            found = discover(root, name)
            if not found:
                fail(f"{name} from {base} contains no SKILL.md")
            place(target / name, next(iter(found.values())))
        names.append(name)
    return names


def sync_source(slug, meta, wanted):
    target = store() / slug
    target.mkdir(parents=True, exist_ok=True)
    if meta["type"] == "well-known":
        names = fetch_well_known(meta["url"], wanted, target)
        missing = wanted - set(names)
    else:
        with tempfile.TemporaryDirectory(prefix="bbox-skills-") as temporary:
            if meta["type"] == "git":
                root = Path(temporary) / "repo"
                subprocess.run(["git", "clone", "--depth", "1", "--quiet", meta["url"], str(root)], check=True)
            else:
                root = Path(meta["url"])
                if not root.is_dir():
                    fail(f"local source {root} no longer exists")
            # Prefer the published top-level skills/ directory so a repository's own
            # development skills (.agents/, .claude/) are not installed by accident.
            published = root / "skills"
            found = discover(published, slug.split("--")[-1]) if published.is_dir() else {}
            if not found or wanted - set(found):
                found = discover(root, slug.split("--")[-1])
            missing = wanted - set(found)
            names = [name for name in found if not wanted or name in wanted]
            if not missing:
                for name in names:
                    place(target / name, found[name], link=meta["type"] == "local")
    if missing or not names:
        if not any(target.iterdir()):
            target.rmdir()
        fail(f"{meta['url']} has no skill named " + ", ".join(sorted(missing)) if missing else f"no skills found in {meta['url']}")
    previous = load_meta(target).get("skills", [])
    save_meta(target, {**meta, "skills": sorted(set(previous) | set(names))})
    return names


# --- router skill ----------------------------------------------------------

def router_text():
    skills = [skill for skill in installed() if not skill["pinned"]]
    topics = source_topics(skills)
    description = (
        f"{len(skills)} on-demand skills from {len(topics)} sources that are NOT listed anywhere else in this context. "
        "Before starting a task that involves a specific tool, framework, service, file format or workflow, "
        "or whenever the user or project instructions name a skill you cannot find, run "
        '`skills list --search "<keywords>"` and load a match with `skills show <name>`.'
    )
    usage = load_usage()
    often = sorted((skill for skill in skills if usage.get(f"{skill['source']}/{skill['name']}", 0) >= 2),
                   key=lambda skill: (-usage[f"{skill['source']}/{skill['name']}"], skill["ref"]))[:8]
    if often:
        description += " Often used: " + ", ".join(skill["ref"] for skill in often) + "."
    entries = []
    for source, summary in topics.items():
        entry = f"{source} ({summary})"
        if len(description) + len("; ".join(entries + [entry])) > DESCRIPTION_BUDGET:
            break
        entries.append(entry)
    if entries:
        rest = len(topics) - len(entries)
        description += " Topics by source: " + "; ".join(entries) + (f"; and {rest} more sources." if rest else ".")
    return f"""---
name: {ROUTER}
description: {json.dumps(description, ensure_ascii=False)}
---

# Skill finder

Most skills on this machine are stored outside the agent skill directories so their
descriptions do not occupy context. They are still available through the `skills` command.

1. Search: `skills list --search "<keywords>"`. Try two or three keywords (a tool name, a
   task type). `skills list` prints every installed skill name grouped by source.
2. Load: `skills show <name>`. It prints the skill's instructions and its base directory.
   Follow the instructions exactly as if the skill had been loaded natively, and resolve
   relative paths (scripts, references, assets) against the base directory.
3. If nothing matches, continue without a skill. Do not install or remove skills unless
   the user asks.
"""


def refresh_router(create=False):
    written = []
    for agent in agent_dirs():
        manifest = agent / ROUTER / "SKILL.md"
        if manifest.is_file() or (create and agent.parent.is_dir()):
            manifest.parent.mkdir(parents=True, exist_ok=True)
            text = router_text()
            if not manifest.is_file() or manifest.read_text() != text:
                manifest.write_text(text)
            written.append(manifest)
    return written


# --- commands --------------------------------------------------------------

def command_install(args):
    meta, slug = parse_source(args.source)
    names = sync_source(slug, meta, set(args.skill or []))
    print(f"Installed {len(names)} skill(s) into {store() / slug}: " + ", ".join(sorted(names)))


def print_human(skills, query=None):
    """Aligned, grouped listing for people; agents get the compact form."""
    width = shutil.get_terminal_size((100, 24)).columns
    colored = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def paint(code, text):
        return f"\033[{code}m{text}\033[0m" if colored else text

    usage = load_usage()
    groups = {}
    for skill in skills:
        groups.setdefault(f'Results for "{query}"' if query else skill["source"], []).append(skill)
    for title, members in groups.items():
        origin = "" if query else load_meta(store() / title).get("url", "")
        print(paint("1;36", title) + paint("2", f"  {len(members)} skill{'' if len(members) == 1 else 's'}" + (f"  {origin}" if origin else "")))
        pad = min(max(len(skill["ref"]) for skill in members), 40)
        for skill in members:
            used = usage.get(f"{skill['source']}/{skill['name']}", 0)
            note = (f"[{skill['source']}] " if query else "") + (f"(used {used}x) " if used else "")
            room = max(width - pad - 5 - len(note), 20)
            description = skill["description"]
            if len(description) > room:
                description = description[:room - 1] + "…"
            mark = paint("33", "*") if skill["pinned"] else " "
            print(f" {mark} {paint('1', skill['ref'].ljust(pad))}  {paint('2', note)}{description}")
        print()
    sources = len({skill["source"] for skill in skills})
    print(paint("2", f"{len(skills)} skill{'' if len(skills) == 1 else 's'} from {sources} source{'' if sources == 1 else 's'} · * = pinned · `skills show <name>` prints one"))


def command_list(args):
    skills = installed()
    if args.source:
        skills = [skill for skill in skills if skill["source"] == args.source]
    if args.search:
        skills = search(skills, args.search)[:args.limit]
    if args.json:
        print(json.dumps([{**skill, "dir": str(skill["dir"])} for skill in skills], indent=2, ensure_ascii=False))
        return
    if not skills:
        if not args.search:
            print("No skills match." if args.source else "No skills installed. Use `skills install <source>`.")
            return
        print(f"No skills match {args.search!r}. Try other keywords; installed topics by source:")
        for source, summary in source_topics(installed()).items():
            print(f"{source}: {summary}")
        return
    if args.human or (sys.stdout.isatty() and not args.plain and not args.long):
        print_human(skills, args.search)
        return
    if args.search or args.long:
        for skill in skills:
            description = skill["description"]
            if not args.long and len(description) > 240:
                description = description[:237] + "..."
            print(f"{skill['ref']} [{skill['source']}]: {description}")
        print("\nLoad one with `skills show <name>`.")
        return
    sources = {}
    for skill in skills:
        sources.setdefault(skill["source"], []).append(skill["ref"] + ("*" if skill["pinned"] else ""))
    print(f"{len(skills)} skills from {len(sources)} sources (* = pinned). "
          "`skills list --search <keywords>` shows descriptions, `skills show <name>` loads one.")
    for source, names in sources.items():
        print(f"{source}: " + ", ".join(names))


def command_show(args):
    skill = resolve(args.name)
    directory = skill["dir"].resolve()
    files = sorted(item.name + ("/" if item.is_dir() else "") for item in directory.iterdir() if item.name != "SKILL.md")
    print(f"Skill: {skill['name']} (source: {skill['source']})")
    print(f"Base directory: {directory}")
    if files:
        print("Other files: " + ", ".join(files))
    print("Relative paths below resolve against the base directory.\n")
    print((directory / "SKILL.md").read_text(errors="replace"))
    usage, key = load_usage(), f"{skill['source']}/{skill['name']}"
    usage[key] = usage.get(key, 0) + 1
    (store() / USAGE).write_text(json.dumps(usage, indent=2, sort_keys=True) + "\n")


def command_update(args):
    root = store()
    sources = [root / args.source] if args.source else sorted(item for item in root.iterdir() if item.is_dir()) if root.is_dir() else []
    for source in sources:
        meta = load_meta(source)
        if not meta.get("type"):
            print(f"{source.name}: no recorded origin, skipped")
            continue
        wanted = set(meta.pop("skills", []))
        names = sync_source(source.name, meta, wanted)
        print(f"{source.name}: updated {len(names)} skill(s)")


def unpin(skill):
    removed = []
    for agent in agent_dirs():
        link = agent / skill["name"]
        if link.is_symlink() and link.resolve() == skill["dir"].resolve():
            link.unlink()
            removed.append(link)
    return removed


def command_remove(args):
    source = store() / args.name
    if "/" not in args.name and source.is_dir() and not any(skill["ref"] == args.name for skill in installed()):
        targets = [skill for skill in installed() if skill["source"] == args.name]
    else:
        targets = [resolve(args.name)]
    for skill in targets:
        unpin(skill)
        remove_path(skill["dir"])
        directory = skill["dir"].parent
        meta = load_meta(directory)
        if meta:
            meta["skills"] = [name for name in meta.get("skills", []) if name != skill["name"]]
            save_meta(directory, meta)
        if not any(item.name != META for item in directory.iterdir()):
            shutil.rmtree(directory)
        print(f"Removed {skill['source']}/{skill['name']}")


def command_pin(args):
    skill = resolve(args.name)
    for agent in agent_dirs():
        link = agent / skill["name"]
        if link.is_symlink():
            link.unlink()
        elif link.exists():
            fail(f"{link} already exists and is not managed by skills")
        if agent.parent.is_dir():
            agent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(skill["dir"].resolve(), target_is_directory=True)
            print(f"Pinned {link}")


def command_unpin(args):
    removed = unpin(resolve(args.name))
    print("\n".join(f"Unpinned {link}" for link in removed) or "Not pinned.")


def command_init(args):
    for manifest in refresh_router(create=True):
        print(f"Wrote {manifest}")


def lock_source(entry):
    kind, source = entry.get("sourceType"), str(entry.get("source") or "unknown")
    if kind == "github":
        return {"type": "git", "url": entry.get("sourceUrl") or f"https://github.com/{source}.git"}, slugify(source)
    if kind == "well-known":
        return {"type": "well-known", "url": entry.get("sourceBaseUrl") or f"https://{source}"}, slugify(source)
    if kind == "local":
        return {"type": "local", "url": source}, f"local--{slugify(Path(source).name)}"
    if kind == "git":
        return {"type": "git", "url": entry.get("sourceUrl") or source}, slugify(source)
    return {}, slugify(source)


def command_migrate(args):
    try:
        locked = json.loads(lock_file().read_text()).get("skills", {})
    except (OSError, ValueError):
        locked = {}
    root = store().resolve()
    moves, links, kept = {}, [], []
    entries = [item for agent in agent_dirs() if agent.is_dir() for item in sorted(agent.iterdir())]
    for item in entries:
        if item.name.startswith(".") or item.name == ROUTER or not (item / "SKILL.md").is_file():
            continue
        real = item.resolve()
        if root in real.parents:
            continue  # pinned
        if item.is_symlink() and any(agent.resolve() in real.parents for agent in agent_dirs()):
            links.append(item)
        elif item.name in locked or args.all:
            meta, slug = lock_source(locked[item.name]) if item.name in locked else ({}, "unmanaged")
            if real in moves or (store() / slug / item.name).exists():
                links.append(item) if item.is_symlink() else kept.append((item, "already in the store"))
            else:
                moves[real] = (item, slug, meta)
        else:
            kept.append((item, "not in the skills lock file"))
    links = [link for link in links if link.resolve() in moves or not link.exists()]
    verb = "Moved" if args.apply else "Would move"
    for real, (item, slug, meta) in moves.items():
        destination = store() / slug / item.name
        print(f"{verb} {item} -> {destination}")
        if args.apply:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if item.is_symlink():
                destination.symlink_to(real, target_is_directory=True)
                item.unlink()
            else:
                shutil.move(str(item), str(destination))
            previous = load_meta(destination.parent)
            save_meta(destination.parent, {**previous, **meta, "skills": sorted({*previous.get("skills", []), item.name})})
    for link in links:
        print(f"{'Removed' if args.apply else 'Would remove'} duplicate link {link}")
        if args.apply:
            link.unlink()
    for item, reason in kept:
        print(f"Kept {item} ({reason})")
    if not args.apply:
        print("\nDry run. Re-run with --apply to perform these changes.")


def main():
    parser = argparse.ArgumentParser(prog="skills", description="Store agent skills by source and load them on demand")
    commands = parser.add_subparsers(dest="command", required=True)

    install = commands.add_parser("install", help="Install skills from a directory, owner/repo, git URL or well-known domain")
    install.add_argument("source")
    install.add_argument("-s", "--skill", action="append", help="Only install this skill (repeatable); default is all")
    install.set_defaults(run=command_install, refresh=True)

    listing = commands.add_parser("list", help="List installed skills")
    listing.add_argument("--search", help="Keywords matched against names and descriptions")
    listing.add_argument("--source", help="Only skills from this source directory")
    listing.add_argument("--limit", type=int, default=10, help="Maximum search results (default 10)")
    listing.add_argument("--long", action="store_true", help="Show full descriptions")
    listing.add_argument("-H", "--human", action="store_true", help="Aligned listing with descriptions, grouped by source (default in a terminal)")
    listing.add_argument("--plain", action="store_true", help="Compact listing even in a terminal")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(run=command_list)

    show = commands.add_parser("show", help="Print a skill's instructions and base directory")
    show.add_argument("name")
    show.set_defaults(run=command_show, refresh=True)

    update = commands.add_parser("update", help="Re-fetch installed skills from their sources")
    update.add_argument("source", nargs="?")
    update.set_defaults(run=command_update, refresh=True)

    remove = commands.add_parser("remove", help="Remove a skill or a whole source")
    remove.add_argument("name")
    remove.set_defaults(run=command_remove, refresh=True)

    pin = commands.add_parser("pin", help="Expose a skill natively in agent skill directories")
    pin.add_argument("name")
    pin.set_defaults(run=command_pin, refresh=True)

    unpin_parser = commands.add_parser("unpin", help="Stop exposing a skill natively")
    unpin_parser.add_argument("name")
    unpin_parser.set_defaults(run=command_unpin, refresh=True)

    init = commands.add_parser("init", help=f"Write the {ROUTER} router skill into agent skill directories")
    init.set_defaults(run=command_init)

    migrate = commands.add_parser("migrate", help="Move skills out of agent skill directories into the store")
    migrate.add_argument("--apply", action="store_true", help="Perform the moves (default is a dry run)")
    migrate.add_argument("--all", action="store_true", help="Also move skills that the skills lock file does not record")
    migrate.set_defaults(run=command_migrate, refresh=True)

    args = parser.parse_args()
    try:
        args.run(args)
    except subprocess.CalledProcessError as error:
        fail(f"command failed: {' '.join(error.cmd)}")
    except requests.RequestException as error:
        fail(f"download failed: {error}")
    if getattr(args, "refresh", False):
        refresh_router()


if __name__ == "__main__":
    main()
