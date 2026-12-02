# The architect server (docs/MCP_DESIGN_BOOKLET.md, Table 4.1): the tools of the architect of a swarm, and of nobody else
# (architect_manager.py). It reads the patterns the miner found in the journals of the project (pattern_digest.py), writes the wheels
# (wheel_store.py, after the checks of wheel_checks.py), and keeps the notes the architects of all projects share (pattern_registry.py).
# Its tools change nothing outside SwarmUP: the wheels and the notes are in the hidden folders of the long-term memory, and the user is told
# of each wheel the architect saves or retires.
import re

from call_arguments import coerceArguments
from mcp_kit import ServerSpec, ToolProblem, ToolSpec
from pattern_digest import describeRow, describeWheels, maximal, renderBrief, renderPattern, searchJournal
from pattern_registry import describeNote, findNotes, saveNote
from pattern_store import ACTIONABLE
from wheel_checks import checkWheel, cleanCode, cleanSteps
from wheel_store import catalogFor, describeWheel, loadWheel, realName, retireWheel, saveWheel


VERSION = "1.3.0"
MOST_LISTS = 2
PATTERN_ID = re.compile(r"\W*(?:pattern|id)?\s*#?\s*(\d+)\b.*", re.IGNORECASE | re.DOTALL)
FINGERPRINT = re.compile(r"[0-9a-f]{20}")
TEXT = {"type": "string"}
WHEEL_NAME = {"type": "string", "description": "The name of the wheel, like run_unit_tests."}
WHY = {"type": "string", "description": "Why, in a sentence."}
PATTERN_IDS = {"type": "array", "items": {"type": "string"}, "description": "The ids of the patterns it covers, like #12, as the brief shows them. Without it: the pattern to decide about first."}
WHEEL_FIELDS = {"name": {"type": "string", "description": "The name of the wheel, like run_unit_tests, as in its WHEEL."},
                "kind": {"type": "string", "enum": ["script", "steps"], "description": "script: Python with WHEEL and run(args, folder). steps: JSON with steps."},
                "code": {"type": "string", "description": "The whole text of the wheel."},
                "covers": {**PATTERN_IDS, "description": PATTERN_IDS["description"] + " A new version of a wheel keeps what it covered."},
                "scope": {"type": "string", "enum": ["project", "global"], "description": "project (the default for a new wheel), or global for a pattern that repeats across projects."},
                "replaces": {"type": "array", "items": TEXT, "description": "The wheels this one merges: they are retired, and their names lead to it."}}


def isArchitect(agent):
    return bool(getattr(agent.loop, "isArchitect", False))


def deskOf(work):
    desk = getattr(work.loop, "desk", None)
    if desk is None:
        raise ToolProblem("only the architect of a swarm has this tool.")
    return desk


def storeOf(work):
    store = deskOf(work).store()
    if store is None:
        raise ToolProblem("the miner has not read the journals of this project yet. Wait for the next pass.")
    return store


# A small model can list patterns, kind after kind, until its steps are over: after a few lists, it is told to decide.
def readPatterns(work, status="", kind="", limit=20):
    desk, store = deskOf(work), storeOf(work)
    desk.listings = getattr(desk, "listings", 0) + 1
    if desk.listings > MOST_LISTS:
        raise ToolProblem("you have read enough lists for this pass. Decide now about a pattern of your brief: write a wheel (architect__check_wheel, then architect__save_wheel), "
                          "keep a note (architect__save_note), dismiss it (architect__dismiss_pattern), or give your report.")
    if not status and not kind:
        return renderBrief(store, desk.project, desk.since, claimedBy=desk.passId)
    kinds = (kind,) if kind else ACTIONABLE
    rows = maximal(store.patterns(kinds, (status,) if status else None, limit=max(1, min(int(limit), 50))))
    return "\n".join(describeRow(store, row) for row in rows) or "No pattern matches."


def readPattern(work, id, examples=3):
    return renderPattern(storeOf(work), patternKey(id), max(1, min(int(examples), 6)))


def searchTheJournal(work, text, agent="", kind="", limit=10):
    return searchJournal(deskOf(work).project, text, agent or None, kind or None, max(1, min(int(limit), 30)))


def readWheels(work, query=""):
    desk, store = deskOf(work), storeOf(work)
    words = {word for word in str(query).lower().split() if len(word) > 2}
    lines = [line for line in describeWheels(store, desk.project) if not words or words & set(line.lower().replace("_", " ").split())]
    return "\n".join(lines) or ("No wheel matches." if words else "No wheel yet in this project.")


def readWheel(work, name):
    wheel = loadWheel(realName(str(name).strip()))
    if wheel is None:
        raise ToolProblem(f"there is no wheel {name}. See them with architect__read_wheels.")
    return f"{describeWheel(wheel)}\nIt covers the patterns: {', '.join(wheel.get('covers') or []) or 'none recorded'}\n\n{wheel['text']}"


# The id of a pattern as a model writes it: 12, "#12", "pattern 12", "#12 (the sequence)", or its fingerprint.
def patternKey(value):
    text = str(value).strip()
    found = PATTERN_ID.fullmatch(text)
    return found.group(1) if found and not FINGERPRINT.fullmatch(text) else text.lstrip("#")


# The patterns a model names, as a list or in one text ("#12, #13"): (their rows, the ones that do not exist).
def coveredRows(store, covers):
    rows, missing = [], []
    named = [covers] if isinstance(covers, (str, int)) else covers or []
    for ident in [part for item in named for part in (item.split(",") if isinstance(item, str) else [item]) if str(part).strip()]:
        row = store.pattern(patternKey(ident))
        (rows.append(row) if row else missing.append(str(ident).strip()))
    return rows, missing


# The tools a wheel of steps calls, as SwarmUP describes them: they exist, and they are given what they need. A tool of a server of another
# program is not known here: it answers when the wheel runs.
def checkStepTools(manifest):
    from mcp_gateway import builtinServers
    servers = {server.name: {tool.name: tool for tool in server.tools} for server in builtinServers()}
    problems = []
    for number, step in enumerate(manifest.get("steps") or [], 1):
        server, _, name = str(step.get("tool") or "").partition("__") if isinstance(step, dict) else ("", "", "")
        if server not in servers:
            continue
        if name not in servers[server]:
            problems.append(f"Step {number}: {server} has no tool {name}. Its tools: {', '.join(sorted(servers[server]))}.")
            continue
        given = coerceArguments(servers[server][name].schema(), step.get("arguments") or {}) if isinstance(step.get("arguments"), dict) else {}
        missing = [key for key in servers[server][name].required if key not in given]
        if missing:
            problems.append(f"Step {number} calls {step['tool']} without {', '.join(missing)}, which it needs: give it in arguments.")
    return problems


# A small model often leaves out which patterns its wheel covers: it is then the pattern it was asked to decide about first.
# A new version of a wheel still covers what it covered (in a real pass, a repair would have lost them): what went wrong with a wheel, its failures
# and its work done by hand, is what the new version repairs, never a pattern to cover.
def checkProblems(work, name, kind, code, covers, scope, replaces):
    desk, store = deskOf(work), storeOf(work)
    catalog = catalogFor(desk.project)
    rows, missing = coveredRows(store, covers or ([desk.focus] if getattr(desk, "focus", "") else ()))
    rows = [row for row in rows if row["kind"] not in ("wheelfail", "redo")]
    kept = coveredRows(store, (catalog.get(name) or {}).get("covers") or [])[0]
    rows += [row for row in kept if row["fp"] not in {known["fp"] for known in rows}]
    live = {fp: wheel for wheel, entry in catalog.items() for fp in entry.get("covers") or []}
    manifest, problems = checkWheel(code, kind, name, rows, scope or scopeOf(desk, name), live, tuple(replaces or ()), current=catalog.get(name))
    if kind == "steps" and manifest:
        problems += checkStepTools(manifest)
    if missing:
        problems.insert(0, f"There is no pattern {', '.join(missing)}: give the ids of the brief, like #12.")
    return manifest, rows, problems


# The scope of a wheel when the architect does not say it: the one it has, or this project for a new wheel.
def scopeOf(desk, name):
    return (catalogFor(desk.project).get(name) or {}).get("scope") or "project"


def checkTheWheel(work, name, kind, code, covers=(), scope="", replaces=()):
    code = cleanSteps(code) if kind == "steps" else cleanCode(code)
    manifest, rows, problems = checkProblems(work, name, kind, code, covers, scope, replaces)
    return "It passes the checks: save it with architect__save_wheel." if not problems else "Not ready yet:\n- " + "\n- ".join(problems)


def saveTheWheel(work, name, kind, code, covers=(), scope="", replaces=(), why=""):
    desk = deskOf(work)
    scope = scope or scopeOf(desk, name)
    code = cleanSteps(code) if kind == "steps" else cleanCode(code)
    manifest, rows, problems = checkProblems(work, name, kind, code, covers, scope, replaces)
    if problems:
        raise ToolProblem("the wheel is not saved:\n- " + "\n- ".join(problems))
    manager = desk.manager
    before = catalogFor(desk.project).get(name) or {}
    entry, changed = saveWheel(name, kind, code, manifest["summary"], [*(row["fp"] for row in rows), *(before.get("covers") or [])], scope, desk.project,
                               {"mission": manager.missionId, "model": manager.modelName}, [str(old) for old in replaces or ()])
    if not changed:
        return f"{name} is already saved as it is: nothing changed. To repair it, change its code."
    store = desk.store()
    for row in rows:
        store.setStatus(row["id"], "covered", wheel=name)
    manager.onWheel("saved" if entry["version"] == 1 else "updated", entry, why)
    covered = f" It covers {', '.join('#' + str(row['id']) for row in rows)}." if rows else ""
    return (f"Saved {name} v{entry['version']} ({entry['kind']}, {'every project' if scope == 'global' else 'this project'}).{covered} "
            + ("Leaders can give it to agents from now on." if entry["version"] == 1 else "The agents that have it get this version from their next request."))


def retireTheWheel(work, name, why):
    desk = deskOf(work)
    entry = retireWheel(realName(str(name).strip()), str(why).strip() or "retired by the architect")
    if entry is None:
        raise ToolProblem(f"there is no live wheel {name}.")
    desk.manager.onWheel("retired", entry, why)
    return f"{name} is retired: no agent gets it anymore."


def saveTheNote(work, patterns, text):
    desk, store = deskOf(work), storeOf(work)
    rows, missing = coveredRows(store, patterns)
    if missing:
        raise ToolProblem(f"there is no pattern {', '.join(missing)}: give the ids of the brief, like #12.")
    if len(str(text).strip()) < 20:
        raise ToolProblem("a note says in a few sentences what the pattern is and why it may repeat elsewhere.")
    note = saveNote(desk.project, desk.manager.projectName, desk.manager.missionId, rows, text, desk.manager.modelName)
    for row in rows:
        store.setStatus(row["id"], row["status"], note=note["id"])
    desk.manager.onNote(note)
    return f"Kept the note {note['id']}: the architects of the next swarms, of every project, read it."


def readTheNotes(work, query="", limit=10):
    notes = findNotes(query, limit=max(1, min(int(limit), 30)))
    return "\n".join(f"- {describeNote(note)}" for note in notes) or "No note of an architect matches."


def dismissPattern(work, id, why):
    row = storeOf(work).setStatus(patternKey(id), "dismissed", note=f"dismissed: {str(why).strip()[:300]}")
    if row is None:
        raise ToolProblem(f"there is no pattern {id}.")
    return f"#{row['id']} is dismissed: it comes back only if it repeats twice as much."


TOOLS = [
    ToolSpec("read_patterns", "Read the patterns the agents of this project repeat, the best first: without filters, the brief of your pass (what repeats and "
             "is not automated, the emerging patterns, the wheels and how they do, the notes that may match). It changes nothing.",
             {"status": {"type": "string", "description": "Only this status: new, emerging, repeating, cross, covered, noted or dismissed."},
              "kind": {"type": "string", "description": "Only this kind, like sequence, error, fix, reasoning, decision, command."},
              "limit": {"type": "integer", "description": "How many, 20 by default, 50 at most."}}, [], readPatterns, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("read_pattern", "Read one pattern in detail: where and how often it was seen, what it is linked to (its fixes, its decisions), and examples taken "
             "from the journals with what led to them. Read a pattern before you automate it. It changes nothing.",
             {"id": {"type": "string", "description": "Its id, like #12."}, "examples": {"type": "integer", "description": "How many examples, 3 by default, 6 at most."}},
             ["id"], readPattern, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("search_journal", "Search the journals of the missions of this project for a text, the newest first: what the agents wrote, called and got. Use it "
             "to check a pattern. It changes nothing.", {"text": {"type": "string", "description": "Words to find in the journals."}, "agent": {"type": "string", "description": "Only this agent."},
                                                       "kind": {"type": "string", "description": "Only this kind of entry: step, call, request, bad, draft, review, user."},
                                                       "limit": {"type": "integer", "description": "How many entries, 10 by default."}},
             ["text"], searchTheJournal, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("read_wheels", "List the wheels this project can use, with their summary, their runs and failures, and when agents did their work by hand. Read "
             "them before you write a wheel: update or merge one instead of writing a twin. It changes nothing.",
             {"query": {"type": "string", "description": "Only the wheels about these words."}}, [], readWheels, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("read_wheel", "Read the whole text of a wheel, with the patterns it covers. It changes nothing.", {"name": WHEEL_NAME}, ["name"], readWheel,
             readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("check_wheel", "Check a wheel without saving it: its WHEEL, its code (nothing runs when it loads, no eval, no secrets, no network unless "
             "declared), its summary, and that the patterns it covers repeat. It gives every problem to correct. It runs nothing and changes nothing.",
             dict(WHEEL_FIELDS), ["name", "kind", "code"], checkTheWheel, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("save_wheel", "Save a wheel that passes the checks: a new one, or a new version of one (replaces merges other wheels into it). Leaders can give "
             "it to agents at once, and the user approves each new version the first time it runs. The user is told.",
             {**WHEEL_FIELDS, "why": {"type": "string", "description": "In a sentence, the repetition it saves, for the user."}}, ["name", "kind", "code"],
             saveTheWheel, readOnly=True, when=isArchitect),
    ToolSpec("retire_wheel", "Retire a wheel that is wrong, unused or replaced: no agent gets it anymore. To merge it into another one, save that one with "
             "replaces instead. The user is told.", {"name": WHEEL_NAME, "why": WHY}, ["name", "why"], retireTheWheel, readOnly=True, when=isArchitect),
    ToolSpec("save_note", "Keep a short note about patterns that do not repeat enough yet for a wheel but may repeat in other projects: what they are, and "
             "what to look for. Only architects read the notes, in every project.",
             {"patterns": PATTERN_IDS, "text": {"type": "string", "description": "What the patterns are, and why they may repeat in other projects, in a few sentences."}}, ["patterns", "text"],
             saveTheNote, readOnly=True, when=isArchitect),
    ToolSpec("read_notes", "Read the notes of the architects of all projects, the most relevant first: a pattern they noted that you see too repeats "
             "across projects. It changes nothing.", {"query": {"type": "string", "description": "Words of what you look for."},
                                                      "limit": {"type": "integer", "description": "How many, 10 by default."}},
             [], readTheNotes, readOnly=True, idempotent=True, when=isArchitect),
    ToolSpec("dismiss_pattern", "Mark a pattern that cannot be automated (it differs every time, or it is the real work of the task): it leaves your brief "
             "until it repeats twice as much.", {"id": {"type": "string", "description": "Its id, like #12."}, "why": WHY}, ["id", "why"], dismissPattern,
             readOnly=True, when=isArchitect),
]

SERVER = ServerSpec("architect", VERSION, "The tools of the architect: the patterns of the agents, the wheels, and the notes of the architects.", TOOLS,
                    when=isArchitect)
