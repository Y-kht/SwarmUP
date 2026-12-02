# How the tools of an agent are told in words: to a model that writes its calls in its text (TEXT_TOOLS_PROMPT, in model_messages.py and
# model_adapters.py), to whoever calls them with commands (UserLeader, cli_solo.py), and in the words that go back to a model when one of its
# calls was wrong (call_reader.py, call_arguments.py). A tool is told in a few lines: its name and what it does, then each argument with its
# kind, whether it is needed (*), and what it is. The examples of a call are made from the tools the agent has, so it never reads of a tool it
# does not have, and they hold no real values: a small model copies the values of an example, whatever its task says.
import json

import agent_prompts as prompts


KIND_WORDS = {"string": "text", "integer": "whole number", "number": "number", "boolean": "true or false", "array": "list", "object": "object"}
PLURALS = {"text": "texts", "whole number": "whole numbers", "number": "numbers", "object": "objects", "list": "lists", "value": "values"}
PLACEHOLDERS = {"string": "...", "integer": 1, "number": 1, "boolean": True, "array": ["..."], "object": {}}
MOST_OPTIONS = 12
MOST_KEYS = 8
DEPTH = 2


def schemaOf(tool):
    schema = tool.get("parameters") if isinstance(tool, dict) else None
    return schema if isinstance(schema, dict) else {}


def propertiesOf(schema):
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return properties if isinstance(properties, dict) else {}


def requiredOf(schema):
    required = schema.get("required") if isinstance(schema, dict) else None
    return [key for key in required if key in propertiesOf(schema)] if isinstance(required, list) else []


# The kinds of value of a schema ("string", "integer"...), also when it gives several (type as a list, anyOf, oneOf).
def typesOf(rule):
    if not isinstance(rule, dict):
        return []
    kinds = rule.get("type")
    kinds = [kinds] if isinstance(kinds, str) else [kind for kind in kinds if isinstance(kind, str)] if isinstance(kinds, list) else []
    for word in ("anyOf", "oneOf"):
        for option in rule.get(word) if isinstance(rule.get(word), list) else []:
            kinds += typesOf(option)
    return list(dict.fromkeys(kinds))


# The kind of an argument in words: "text", "whole number", "list of texts", "one of: script, steps", "object with name, task".
def kindOf(rule, depth=0):
    if not isinstance(rule, dict):
        return "value"
    options = rule.get("enum")
    if isinstance(options, list) and options:
        return "one of: " + ", ".join(option if isinstance(option, str) else json.dumps(option) for option in options[:MOST_OPTIONS])
    words = []
    for kind in typesOf(rule):
        if kind == "array":
            items = rule.get("items")
            inner = kindOf(items, depth + 1) if isinstance(items, dict) and items and depth < DEPTH else ""
            words.append(f"list of {PLURALS.get(inner, inner + ' values')}" if inner else "list")
        elif kind == "object":
            keys = list(propertiesOf(rule))
            words.append(f"object with {', '.join(keys[:MOST_KEYS])}" if keys and depth < DEPTH else "object")
        elif kind != "null":
            words.append(KIND_WORDS.get(kind, kind))
    return " or ".join(dict.fromkeys(words)) or "value"


def describeArgument(key, rule, required):
    about = " ".join(str(rule.get("description") or "").split()) if isinstance(rule, dict) else ""
    default = f" By default {json.dumps(rule['default'], ensure_ascii=False)}." if isinstance(rule, dict) and "default" in rule and str(rule["default"]) not in about else ""
    return f"{key}{'*' if required else ''} ({kindOf(rule)})" + (f": {about}" if about else "") + default


# The arguments of a tool in one line, for the words that go back when a call was wrong.
def describeArguments(schema):
    properties, required = propertiesOf(schema), requiredOf(schema)
    if not properties:
        return "it takes no argument"
    return ", ".join(f"{key}{'*' if key in required else ''} ({kindOf(rule)})" for key, rule in properties.items()) + (" (* is needed)" if required else "")


def describeTool(tool):
    schema = schemaOf(tool)
    properties, required = propertiesOf(schema), requiredOf(schema)
    about = " ".join(str(tool.get("description") or "").split())
    lines = [f"{tool['name']}: {about}" + ("" if properties else " It takes no argument.")]
    return "\n".join(lines + [f"  - {describeArgument(key, rule, key in required)}" for key, rule in properties.items()])


def placeholderOf(rule):
    kinds = [kind for kind in typesOf(rule) if kind != "null"]
    return "..." if isinstance(rule, dict) and rule.get("enum") else PLACEHOLDERS.get(kinds[0] if kinds else "string", "...")


# The arguments of an example call: the ones it needs, or its first one when it needs none, each with a value that only shows its kind.
def exampleArguments(schema):
    properties = propertiesOf(schema)
    keys = requiredOf(schema) or list(properties)[:1]
    return {key: placeholderOf(properties[key]) for key in keys}


def callExample(tool):
    return json.dumps({"name": tool["name"], "arguments": exampleArguments(schemaOf(tool))}, ensure_ascii=False)


# What a model that writes its calls in its text is told about them: the form of a call (an example made from one of its tools), the rules of
# the calls, and every tool with its arguments.
def textToolsPrompt(tools):
    tools = [tool for tool in tools or [] if isinstance(tool, dict) and tool.get("name")]
    if not tools:
        return ""
    example = next((tool for tool in tools if tool["name"] == "files__read_file"), None) or next((tool for tool in tools if requiredOf(schemaOf(tool))), tools[0])
    return prompts.TEXT_TOOLS_PROMPT.format(example=callExample(example), tools="\n".join(describeTool(tool) for tool in tools))


# A tool as a command, for whoever calls tools by typing them: /files__read_file path=<text>* start_line=<whole number>  Read a file.
def commandOf(tool):
    schema = schemaOf(tool)
    required = requiredOf(schema)
    arguments = " ".join(f"{key}=<{kindOf(rule)}>{'*' if key in required else ''}" for key, rule in propertiesOf(schema).items())
    about = str(tool.get("description") or "").split(". ")[0].strip().rstrip(".")
    return f"/{tool['name']} {arguments}  {about}." if about else f"/{tool['name']} {arguments}".rstrip()
