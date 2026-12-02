# The name and the arguments of a call, as the gateway receives them (mcp_gateway.py, GTW-03). What a model writes is often right in meaning and
# wrong in form: the name of the tool with another separator or without its server (files.read_file, read_file), a number or a yes/no as
# text ("12", "true"), a text as a number, a list as JSON in a text, one value where a list is asked or a list of one where a value is asked,
# null for an argument it leaves out, a key in another case (filePath for file_path), the word another tool uses for the same argument
# (file_path, old_string, offset and limit, from the tools of other agents), the arguments inside one more object ({"input": {...}}), values
# without their names (read_file("a.md")), and thoughts beside the arguments ("reasoning"). Where the tools of the agent and the schema of the
# tool say which one is meant, the call is read as it was meant. Nothing is guessed: when two things could be meant, or none, the call goes back
# to the model with what to change, in words that show the arguments of the tool.
import difflib
import json
import re

import jsonschema

from loose_json import readLoose
from mcp_kit import splitName
from tool_guide import describeArguments, exampleArguments, kindOf


NAME_PREFIX = re.compile(r"^(?:functions?|tools?|mcp)[._/:]+", re.IGNORECASE)
WHOLE_NUMBER = re.compile(r"[-+]?\d+(?:\.0+)?")
NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")
YES_NO = {"true": True, "false": False, "yes": True, "no": False, "1": True, "0": False}
FITS = {"string": lambda value: isinstance(value, str), "boolean": lambda value: isinstance(value, bool), "array": lambda value: isinstance(value, list),
        "object": lambda value: isinstance(value, dict), "null": lambda value: value is None,
        "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
        "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool)}
# The words of the same argument in the tools models know: a word is read as an argument of the tool only when it is not one itself, and one
# argument of the tool only is in a group with it.
SYNONYMS = (("path", "file_path", "filepath", "file", "filename", "file_name", "fname", "directory", "dir", "folder", "dir_path", "folder_path"),
            ("content", "contents", "text", "body", "data", "file_content", "file_text", "message", "msg"),
            ("old_text", "old_string", "old_str", "old", "search", "find", "original", "old_content", "search_text", "find_text"),
            ("new_text", "new_string", "new_str", "new", "replace", "replacement", "new_content", "replace_with", "replacement_text"),
            ("command", "cmd", "shell_command", "bash_command", "command_line", "commandline"),
            ("url", "link", "uri", "href", "address", "web_address", "page_url"),
            ("text", "query", "search", "keyword", "keywords", "words", "term", "search_term", "search_text"),
            ("pattern", "glob", "name_pattern", "file_pattern", "filename_pattern", "query"),
            ("to", "recipient", "receiver", "to_agent", "target_agent", "agent_name"),
            ("agent", "agent_name", "name"),
            ("start_line", "offset", "start", "from_line", "first_line", "line_start", "begin_line", "line"),
            ("line_count", "limit", "num_lines", "lines", "max_lines", "n_lines", "count"),
            ("end_line", "to_line", "last_line", "line_end", "end", "stop_line"),
            ("reason", "why", "explanation", "rationale", "justification", "purpose"),
            ("timeout_seconds", "timeout", "time_limit", "seconds", "timeout_s", "timeout_sec"),
            ("cwd", "workdir", "working_directory", "working_dir", "directory", "dir", "folder"),
            ("replace_all", "all", "global", "every", "all_occurrences", "replace_every"),
            ("question", "query", "prompt", "ask", "message"),
            ("options", "choices", "answers", "alternatives"),
            ("note", "notes", "memo", "fact", "text"),
            ("source", "src", "from", "from_path", "source_path", "origin"),
            ("target", "dst", "dest", "destination", "to", "to_path", "target_path"),
            ("background", "detach", "detached", "in_background", "async"),
            ("id", "process_id", "pid", "process"),
            ("clip", "clipboard", "clip_name"))
# Thoughts a model writes beside the arguments: they change nothing a tool does, so a tool that has no such argument does not get them.
COMMENTARY = ("thought", "thoughts", "thinking", "reasoning", "explanation", "rationale", "justification", "comment", "comments", "remark", "remarks", "why", "reason",
              "purpose", "intent")
END_LINES = ("end_line", "end", "to_line", "last_line", "line_end", "stop_line")
# The words of a JSON schema, which a small model copies around its arguments ({"type": "object", "parameters": {...}}) or instead of them.
SCHEMA_WORDS = ("type", "properties", "required", "additionalProperties", "description", "title", "$schema")
# A name is close to another from this likeness on, and the closest ones are those within this margin of the best.
CLOSE_RATIO = 0.7
CLOSE_MARGIN = 0.05
MISSING = object()


def squash(text):
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


GROUPS = [{squash(word) for word in group} for group in SYNONYMS]


def squashName(name):
    text = NAME_PREFIX.sub("", str(name).strip().strip("`'\"").removesuffix("()"))
    return re.sub(r"[^a-z0-9]", "", text.lower())


# The tool a model meant when it did not write its name exactly: the same letters with another case or other separators, behind a prefix some
# models add (functions.files__read_file), or without its server when one server only has such a tool. None when no tool, or more than one, could be meant.
def nearName(name, names):
    if not isinstance(name, str):
        return None
    if name in names:
        return name
    wanted = squashName(name)
    if not wanted:
        return None
    same = [known for known in names if squashName(known) == wanted] or [known for known in names if squashName(splitName(known)[1]) == wanted]
    return same[0] if len(same) == 1 else None


# The tools whose name is clearly the closest to one a model wrote, by the whole name or the name in its server, for the words that say it has
# no such tool: "Did you mean files__read_file?"
def closeNames(name, names):
    written, tail = str(name).lower(), splitName(str(name))[1].lower()
    scored = [(max(difflib.SequenceMatcher(None, written, known.lower()).ratio(), difflib.SequenceMatcher(None, tail, splitName(known)[1].lower()).ratio()), known) for known in names]
    best = max((score for score, known in scored), default=0.0)
    return [known for score, known in sorted(scored, key=lambda item: -item[0]) if score >= max(CLOSE_RATIO, best - CLOSE_MARGIN)][:3]


def article(words):
    return "an" if str(words)[:1].lower() in "aeiou" else "a"


def shownValue(value):
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else json.dumps(value[:40] + ("..." if len(value) > 40 else ""), ensure_ascii=False)
    return text[:60]


def describeSchemaError(name, error, schema):
    where = ".".join(str(part) for part in error.absolute_path)
    properties = ruleOf(schema, "properties") if not where else ruleOf(error.schema, "properties")
    if error.validator == "required":
        key = error.message.split(" is a required")[0].strip(chr(39))
        rule = properties.get(key) if isinstance(properties.get(key), dict) else {}
        about = " ".join(str(rule.get("description") or "").split())
        return f"{name} needs {key} ({kindOf(rule)}{': ' + about if about else ''})."
    if error.validator == "additionalProperties":
        unknown = re.findall(r"'([^']*)'", error.message)
        near = [found for key in unknown for found in difflib.get_close_matches(key, list(properties), n=1, cutoff=0.6)]
        guess = f" Did you mean {', '.join(dict.fromkeys(near))}?" if near else ""
        return f"{name} has no argument {', '.join(unknown)}.{guess} Its arguments: {describeArguments(schema if not where else error.schema)}."
    if error.validator == "type":
        words = kindOf(error.schema)
        return f"{where or 'the arguments'} must be {article(words)} {words}, not {shownValue(error.instance)}."
    if error.validator == "enum":
        return f"{where} must be one of {', '.join(str(value) for value in error.validator_value)}, not {shownValue(error.instance)}."
    return f"{where + ': ' if where else ''}{error.message}."


# The kinds of value a schema takes ("string", "integer"...), also when it gives several of them (type as a list, anyOf, oneOf).
def kindsOf(rule):
    kinds = rule.get("type")
    kinds = [kinds] if isinstance(kinds, str) else list(kinds) if isinstance(kinds, list) else []
    for word in ("anyOf", "oneOf"):
        for option in rule.get(word) if isinstance(rule.get(word), list) else []:
            kinds += kindsOf(option) if isinstance(option, dict) else []
    return [kind for kind in kinds if isinstance(kind, str)]


def ruleOf(schema, key):
    rule = schema.get(key) if isinstance(schema, dict) else None
    return rule if isinstance(rule, dict) else {}


# A text where the schema asks for something else: exactly a number, a yes/no, or JSON of the kind that is asked.
def readText(text, kinds):
    text = text.strip()
    if "integer" in kinds and WHOLE_NUMBER.fullmatch(text):
        return int(float(text)) if "." in text else int(text)
    if "number" in kinds and NUMBER.fullmatch(text):
        return float(text)
    if "boolean" in kinds and text.lower() in YES_NO:
        return YES_NO[text.lower()]
    if ("array" in kinds or "object" in kinds) and text[:1] in ("[", "{"):
        try:
            value = readLoose(text)
        except ValueError:
            return None
        return value if any(FITS[kind](value) for kind in kinds if kind in ("array", "object")) else None
    return None


# One argument in the form its schema asks for, when what was written has that form in one way only. Anything else stays as it was written.
def coerceValue(rule, value):
    kinds = [kind for kind in kindsOf(rule) if kind in FITS]
    if isinstance(value, dict) and "object" in kinds:
        return coerceArguments(rule, value)
    if isinstance(value, list) and "array" in kinds:
        return [coerceValue(ruleOf(rule, "items"), item) for item in value]
    options = rule.get("enum") if isinstance(rule.get("enum"), list) else []
    near = [option for option in options if isinstance(option, str) and isinstance(value, str) and option.strip().lower() == value.strip().lower()]
    if len(near) == 1 and value not in options:
        return near[0]
    if not kinds or any(FITS[kind](value) for kind in kinds):
        return value
    if isinstance(value, list) and len(value) == 1 and not isinstance(value[0], (list, dict)):
        return coerceValue(rule, value[0])
    read = readText(value, kinds) if isinstance(value, str) else None
    if read is not None:
        return coerceValue(rule, read)
    if isinstance(value, float) and value.is_integer() and "integer" in kinds:
        return int(value)
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1) and "boolean" in kinds:
        return bool(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and "string" in kinds:
        return str(value)
    if "array" in kinds and value is not None and (not isinstance(value, str) or value.strip()[:1] not in ("", "[", "{")):
        item = coerceValue(ruleOf(rule, "items"), value)
        wanted = [kind for kind in kindsOf(ruleOf(rule, "items")) if kind in FITS]
        return [item] if not wanted or any(FITS[kind](item) for kind in wanted) else value
    return value


# The key of the schema a model meant: the same letters in another case or with other separators (filePath, file-path), or, for a tool that
# takes no other argument (strict), the word other tools use for it (file_path for path), when one key only can be meant.
def nearKey(key, properties, arguments, strict=True):
    if key in properties or not properties:
        return key
    squashed = squash(key)
    near = [name for name in properties if name not in arguments and squash(name) == squashed]
    if not near and strict:
        near = list(dict.fromkeys(name for group in GROUPS if squashed in group for name in properties if name not in arguments and squash(name) in group))
    return near[0] if len(near) == 1 else key


def looksLikeSchema(value):
    return isinstance(value, dict) and bool(value) and all(isinstance(item, dict) and ("type" in item or "description" in item) for item in value.values())


# The arguments put inside one more object ({"input": {...}}, or {"type": "object", "parameters": {...}} copied from the schema): the keys of that
# object are arguments of the tool, its own key is not, and nothing else is beside it but words of a schema. The description of the arguments
# themselves ({"path": {"type": "string"}}) is no value of them.
def unwrapped(properties, arguments, depth=0):
    holders = [key for key in arguments if key not in properties and key not in SCHEMA_WORDS]
    if not properties or depth > 3 or len(holders) != 1 or any(key in properties or key not in SCHEMA_WORDS for key in arguments if key != holders[0]):
        return arguments
    value = arguments[holders[0]]
    if isinstance(value, str) and value.strip()[:1] == "{":
        try:
            value = readLoose(value)
        except ValueError:
            return arguments
    inner = unwrapped(properties, value, depth + 1) if isinstance(value, dict) and value and not looksLikeSchema(value) else {}
    return inner if inner and all(nearKey(str(key), properties, {}) in properties for key in inner) else arguments


# A part of a file asked from a line to another (start_line and end_line) by a tool that takes a first line and a number of lines.
def lineRange(properties, arguments):
    if "line_count" not in properties or "line_count" in arguments:
        return arguments
    end = next((key for key in END_LINES if key in arguments and key not in properties), None)
    if end is None:
        return arguments
    start, last = readText(str(arguments.get("start_line", 1)), ["integer"]), readText(str(arguments[end]), ["integer"])
    if start is None or last is None or last < start:
        return arguments
    fixed = {key: value for key, value in arguments.items() if key != end}
    return {**fixed, "line_count": last - start + 1}


# The arguments of a call in the form the schema of its tool asks for (see the top of this file). An argument written as null that the tool
# does not need (or as an empty text where a number is asked) is an argument the model left out. The words of other tools, the arguments in one
# more object and the thoughts beside them are read so only for a tool that takes no argument but its own (the tools of SwarmUP and the wheels):
# a tool of another program may take more than its schema says.
def coerceArguments(schema, arguments):
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments
    properties, required = ruleOf(schema, "properties"), schema.get("required") if isinstance(schema.get("required"), list) else []
    strict = schema.get("additionalProperties") is False
    arguments = unwrapped(properties, arguments) if strict else arguments
    fixed = {}
    for key, value in arguments.items():
        key = nearKey(str(key), properties, {**arguments, **fixed}, strict)
        rule = ruleOf(properties, key)
        kinds = kindsOf(rule)
        if strict and properties and key not in properties and key.lower() in COMMENTARY:
            continue
        if rule and key not in required and (value is None and "null" not in kinds or value == "" and kinds and "string" not in kinds):
            continue
        fixed[key] = coerceValue(rule, value)
    return lineRange(properties, fixed) if properties and strict else fixed


# What a model wrote as the arguments without their names, fitted to the tool when one fit only is possible: a value alone is the argument the
# tool needs (or its only argument), values in a list are the arguments it needs, in their order, and the values of name("a.md", 3) are its
# arguments in the order the tool gives them, after the ones written with their names. None when they do not fit.
def fitArguments(schema, loose=MISSING, positional=None, given=None):
    properties = list(ruleOf(schema, "properties"))
    required = [key for key in (schema.get("required") if isinstance(schema.get("required"), list) else []) if key in properties]
    given = dict(given or {})
    if positional is not None:
        free = [key for key in properties if key not in given]
        fitted = {**given, **dict(zip(free, positional))}
        return fitted if positional and len(positional) <= len(free) and all(key in fitted for key in required) else None
    if loose is MISSING:
        return None
    wanted = required or properties
    if len(wanted) == 1:
        return {**given, wanted[0]: loose}
    if isinstance(loose, list) and len(loose) == len(required) > 1:
        return {**given, **dict(zip(required, loose))}
    return None


# GTW-03: the arguments must match the schema of the tool, or the model is told what to change, and the server never sees the call. A schema
# that cannot be used (a server outside SwarmUP can give anything) checks nothing: its server checks the call itself.
def checkArguments(name, schema, arguments):
    if not isinstance(arguments, dict):
        return f"The arguments of {name} must be an object that names each of them. Its arguments: {describeArguments(schema)}."
    if arguments and set(arguments) <= set(SCHEMA_WORDS) and ("properties" in arguments or arguments.get("type") == "object") and "type" not in ruleOf(schema, "properties"):
        example = json.dumps(exampleArguments(schema), ensure_ascii=False)
        return f"This is the description of {name}, not a call of it: give the value of each argument, like {example}. Its arguments: {describeArguments(schema)}."
    try:
        errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(arguments), key=lambda error: [str(part) for part in error.absolute_path])
        return " ".join(dict.fromkeys(describeSchemaError(name, error, schema) for error in errors[:3]))
    except Exception:
        return ""
