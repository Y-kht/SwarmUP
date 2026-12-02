# The calls of tools in the markup that each family of models learned in its training (ADP-04), read as the calls they mean. call_reader.py
# reads the calls written as JSON (in tags, or among words); here are the forms that are not JSON in a tag:
# - XML parameters: <function=name><parameter=key>value</parameter></function> (Qwen3.5, Qwen3-Coder, Nemotron 3, Seed-OSS, and Qwen3 now and
#   then), and <invoke name="name"><parameter name="key">value</parameter></invoke> (MiniMax, DeepSeek DSML, and the models that copy them);
# - <tool_call>name<arg_key>key</arg_key><arg_value>value</arg_value></tool_call> (GLM 4.5 and later);
# - <|tool_call>call:name{key:<|"|>text<|"|>,count:3}<tool_call|> (Gemma 4), a grammar of its own;
# - the channels of gpt-oss (harmony): to=functions.name ... <|message|>{...}<|call|>;
# - <|tool_call_begin|>functions.name:0<|tool_call_argument_begin|>{...} (Kimi) and <｜tool▁call▁begin｜>name<｜tool▁sep｜>{...} (DeepSeek);
# - [TOOL_CALLS]name[ARGS]{...} (Mistral, Devstral and Ministral since 2025).
# A value of a parameter written as text is typed by the schema of its tool: a text stays exactly as it was written (it needs no escaping,
# which is why a long text is safer in this form), and a number or a list is read as JSON. What a model thinks before it acts is in a markup
# of its family too (<think>, [THINK], <|channel>thought, the analysis channel of gpt-oss): a call there is not a call, and the answer leaves it out.
import re
import uuid

from loose_json import decodeAt, parseJson, readLoose, unfence


# The words that go back to a model whose call cannot be run as it was written. Each says what to write instead.
BAD_JSON = ("this tool call is not valid JSON ({error}). Write it again: in JSON a new line of a text is \\n and a quote is \\\". A long text is easier "
            "in this form, which needs no escaping: <tool_call><function={name}><parameter=the argument>the text as it is</parameter></function></tool_call>")
NO_NAME = 'this tool call does not name a tool. Write it as <tool_call>{"name": "<one of your tools>", "arguments": {"<argument>": <value>}}</tool_call>.'
BAD_ARGUMENTS = "the arguments of {name} must be an object that names each of them, like {example}, not {kind}. Write the call again."
POSITIONAL = "write the arguments of {name} with their names, like {example}."
BAD_API_JSON = "its arguments were not valid JSON. Write them again."
KINDS = {str: "a text", list: "a list", int: "a number", float: "a number", bool: "true or false"}
# What a model thinks before it acts, in the markup of each family. One that is never closed runs to the end of the answer.
THINKING = re.compile(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|\Z)|<seed:think>.*?(?:</seed:think>|\Z)|\[THINK\].*?(?:\[/THINK\]|\Z)|"
                      r"<\|channel>\s*thought\b.*?(?:<channel\|>|\Z)|<\|channel\|>\s*analysis\s*<\|message\|>.*?(?:<\|end\|>|(?=<\|start\|>)|\Z)",
                      re.DOTALL | re.IGNORECASE)
# The markers that end a turn or start a block of code: they are not words of the answer.
TURN_MARKERS = re.compile(r"<\|(?:im_end|eot_id|eom_id|endoftext|end_of_text|return|end|python_tag|python_start|python_end)\|>|<end_of_turn>|<turn\|>|</s>",
                          re.IGNORECASE)
# Where a model that did not stop at the end of its turn starts the next turn of the conversation itself (the user, a tool): what follows is
# not its answer. A local model is also stopped at the tokens that end its turn (model_clients.END_OF_TURN).
NEXT_TURN = re.compile(r"<\|im_start\|>|<\|start_header_id\|>|<start_of_turn>|<\|turn>|<\|start\|>\s*(?:user|system|developer|functions\b)", re.IGNORECASE)
HARMONY_MARKUP = re.compile(r"<\|start\|>\s*assistant|<\|channel\|>\s*\w*|<\|constrain\|>\s*\w*|<\|message\|>|<\|call\|>", re.IGNORECASE)
HARMONY_FINAL = re.compile(r"<\|channel\|>\s*final\s*<\|message\|>(.*?)(?:<\|return\|>|<\|end\|>|<\|call\|>|(?=<\|start\|>)|\Z)", re.DOTALL | re.IGNORECASE)
# The tags around calls that are only wrappers once the calls inside them are read: <tool_call>, <function_calls>, <minimax:tool_call>...
WRAPPERS = re.compile(r"</?\s*(?:[\w-]+:)?(?:tool[_ ]?calls?|function[_ ]?calls?|tool_calls_section_(?:begin|end))\s*/?>|<\|tool_calls?_section_(?:begin|end)\|>|"
                      r"<\|tool_calls?_(?:begin|end)\|>|<\|tool_call_end\|>|\[TOOL_CALLS\]|\[/TOOL_CALLS\]", re.IGNORECASE)
NAME = r"[\w.:-]+"
FUNCTION_START = re.compile(rf"<function\s*(?:=\s*|\s+name\s*=\s*)[\"']?({NAME})[\"']?\s*>", re.IGNORECASE)
FUNCTION_END = re.compile(r"</function\s*>", re.IGNORECASE)
INVOKE_START = re.compile(rf"<invoke\s+name\s*=\s*[\"']?({NAME})[\"']?[^>]*>", re.IGNORECASE)
INVOKE_END = re.compile(r"</invoke\s*>", re.IGNORECASE)
PARAMETER_START = re.compile(rf"<parameter\s*(?:=\s*|\s+name\s*=\s*)[\"']?({NAME})[\"']?(?P<attributes>[^>]*)>", re.IGNORECASE)
PARAMETER_END = re.compile(r"</parameter\s*>", re.IGNORECASE)
# What may follow the end of a value: the next part of the call. A closing tag followed by other words is part of the value (a file that holds it).
NEXT_PART = re.compile(r"\s*(?:<parameter\b|<arg_key>|</?function\b|</?invoke\b|</?\s*(?:[\w-]+:)?tool_call\b|<\|tool_call|<tool_call\||\Z)", re.IGNORECASE)
# Where a call ends when its last value was not closed.
CALL_END = re.compile(rf"</function\s*>|</invoke\s*>|</?\s*(?:[\w-]+:)?tool_call\s*>|<tool_call\|>|<\|tool_call_end\|>|{TURN_MARKERS.pattern}", re.IGNORECASE)
NAMED_TAGS = re.compile(rf"<(?:tool_?|function_?)?name>\s*({NAME})\s*</(?:tool_?|function_?)?name>\s*<(arguments|parameters|args|input)>(.*?)(?:</\2>|\Z)", re.DOTALL | re.IGNORECASE)
ARG_CALL = re.compile(rf"<tool_call>\s*({NAME})\s*(?=<arg_key>)", re.IGNORECASE)
ARG_KEY = re.compile(r"\s*<arg_key>\s*(.*?)\s*</arg_key>\s*<arg_value>", re.DOTALL | re.IGNORECASE)
ARG_END = re.compile(r"</arg_value\s*>", re.IGNORECASE)
CHILD_TAG = re.compile(r"<(\w+)\s*>(.*?)</\1\s*>", re.DOTALL)
GEMMA_CALL = re.compile(rf"(?:<\|tool_call>|<start_function_call>)\s*(?:call\s*:\s*)?({NAME}?)\s*(?=\{{)", re.IGNORECASE)
GEMMA_BARE_CALL = re.compile(rf"(?<![\w.])call\s*:\s*({NAME}?)\s*(?=\{{)", re.IGNORECASE)
GEMMA_END = re.compile(r"\s*(?:<tool_call\|>|<end_function_call>)?", re.IGNORECASE)
GEMMA_QUOTES = ('<|"|>', "<escape>")
GEMMA_KEY = re.compile(r'\s*(?:<\|"\|>(.*?)<\|"\|>|<escape>(.*?)<escape>|"([^"]*)"|([^:{}\[\],<>"]+?))\s*:', re.DOTALL)
GEMMA_BARE = re.compile(r"[^,}\]]*")
HARMONY_CALL = re.compile(rf"to=(functions\.)?({NAME})[^{{<]*(?:<\|(?:channel|constrain)\|>[^{{<]*)*(?:<\|message\|>)?\s*(?=[{{\[])", re.IGNORECASE)
HARMONY_TAIL = re.compile(r"\s*(?:<\|call\|>|<\|end\|>)?", re.IGNORECASE)
HARMONY_STOP = re.compile(r"<\|call\|>|<\|end\|>|<\|start\|>", re.IGNORECASE)
TOKEN_MARK = re.compile(r"<[｜|]([^<>|｜]{1,40})[｜|]>")
TOKEN_CALL = re.compile(rf"<\|tool_call_begin\|>\s*(?:function\s*<\|tool_sep\|>\s*({NAME})|(?:functions\.)?([\w.-]+?)(?::\d+)?\s*(?:<\|tool_sep\|>|<\|tool_call_argument_begin\|>))\s*",
                        re.IGNORECASE)
TOKEN_END = re.compile(r"<\|tool_call_end\|>|(?=<\|tool_call_begin\|>)|<\|tool_calls_(?:section_)?end\|>", re.IGNORECASE)
MISTRAL_CALL = re.compile(rf"\[TOOL_CALLS\]\s*({NAME})\s*(?:\[CALL_ID\]\s*\w+\s*)?\[ARGS\]\s*", re.IGNORECASE)
MISTRAL_END = re.compile(r"\[TOOL_CALLS\]|\[/TOOL_CALLS\]|</s>", re.IGNORECASE)
MOST_CALLS = 50
MOST_PARTS = 60
DEPTH = 40


def newCallId():
    return f"call_{uuid.uuid4().hex[:12]}"


def callOf(name, arguments):
    return {"id": newCallId(), "name": name, "arguments": arguments}


def problemCall(name, text, problem):
    return {"id": newCallId(), "name": name or "unknown", "arguments": {}, "text": str(text), "problem": problem}


# What a model wrote while it thought is not what it asks for: the matches of pattern that are not inside its thinking.
def outsideThinking(text, pattern):
    hidden = [match.span() for match in THINKING.finditer(text)]
    return [match for match in pattern.finditer(text) if not any(start <= match.start() < end for start, end in hidden)]


# The answer a reader of the conversation sees: without the thinking, and, for gpt-oss, only its final channel when it wrote one. A text that
# has none of them comes back exactly as it was.
def answerText(text):
    text = str(text or "")
    final = HARMONY_FINAL.findall(text)
    plain = "\n".join(final) if final else THINKING.sub("", text)
    plain = HARMONY_MARKUP.sub("", TURN_MARKERS.sub("", plain))
    return plain.strip() if plain != text else text


def ownTurn(text):
    found = NEXT_TURN.search(str(text or ""))
    return text[:found.start()] if found else text


def cutSpans(text, spans):
    kept, position = [], 0
    for start, end in sorted(spans):
        if start >= position:
            kept.append(text[position:start])
            position = end
    return "".join(kept + [text[position:]])


def kindsOf(names, name, key):
    rule = (((names or {}).get(name) or {}).get(key)) or {}
    kinds = rule.get("type") if isinstance(rule, dict) else None
    kinds = [kinds] if isinstance(kinds, str) else list(kinds) if isinstance(kinds, list) else []
    for word in ("anyOf", "oneOf"):
        for option in rule.get(word) if isinstance(rule, dict) and isinstance(rule.get(word), list) else []:
            kinds += [option["type"]] if isinstance(option, dict) and isinstance(option.get("type"), str) else []
    return [kind for kind in kinds if kind != "null"]


# The value of a parameter written as text. The schema of the tool says if it is a text (kept exactly, without the line break that only frames
# it) or JSON (a number, a list...). Unknown to the schema, a number stays a text (a file named 12), and a list or an object is read as JSON.
def parameterValue(raw, kinds, attributes=""):
    raw = raw[1:] if raw.startswith("\n") else raw[2:] if raw.startswith("\r\n") else raw
    raw = raw[:-1] if raw.endswith("\n") else raw
    raw = raw[:-1] if raw.endswith("\r") else raw
    marked = re.search(r"string\s*=\s*[\"']?(true|false)", attributes or "", re.IGNORECASE)
    if (kinds and set(kinds) <= {"string"}) or (marked and marked.group(1).lower() == "true"):
        return raw
    try:
        value = parseJson(raw.strip())
    except ValueError:
        return raw
    if isinstance(value, str) or (not kinds and not marked and isinstance(value, (int, float)) and not isinstance(value, bool)):
        return raw
    return value


# The next tag that opens a part, at the start of a line: a model that forgets to close a value writes the next part on its next line.
def nextOpening(body, start, opening):
    for count, match in enumerate(opening.finditer(body, start)):
        tag = match.start() + len(match.group(0)) - len(match.group(0).lstrip())
        if not body[body.rfind("\n", 0, tag) + 1:tag].strip() or count >= MOST_PARTS:
            return match
    return None


# Where a value that starts at start ends: at the closing tag followed by the next part of the call, at the next part on a line of its own when
# the value was not closed (a small model forgets </parameter>), at the first closing tag, or at the end of the call. It gives (where the value
# ends, where the text goes on). A closing tag followed by other words is part of the value: a file can hold one.
def valueEnd(body, start, closing, opening):
    following = nextOpening(body, start, opening)
    limit = following.start() if following else len(body)
    first = None
    for count, match in enumerate(closing.finditer(body, start)):
        if match.start() > limit:
            break
        first = first or match
        if NEXT_PART.match(body, match.end()) or count >= MOST_PARTS:
            return match.start(), match.end()
    if following is not None:
        return following.start(), following.start()
    if first is not None:
        return first.start(), first.end()
    stop = CALL_END.search(body, start)
    return (stop.start(), stop.start()) if stop else (len(body), len(body))


# [(the name of a parameter, its text, the attributes of its tag)] of a call written with XML parameters.
def parametersOf(body):
    found, position = [], 0
    while len(found) < MOST_PARTS:
        start = PARAMETER_START.search(body, position)
        if start is None:
            return found
        end, position = valueEnd(body, start.end(), PARAMETER_END, PARAMETER_START)
        found.append((start.group(1), body[start.end():end], start.group("attributes")))
    return found


def jsonArguments(text):
    if not text.strip():
        return {}
    try:
        value = readLoose(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# The call of a <function=...> or <invoke name="..."> block: XML parameters, JSON, or a name and its arguments in their own tags.
def blockCall(name, body, names):
    parameters = parametersOf(body)
    if parameters:
        return callOf(name, {key: parameterValue(raw, kindsOf(names, name, key), attributes) for key, raw, attributes in parameters})
    arguments = jsonArguments(unfence(body))
    if arguments is None:
        return problemCall(name, body, BAD_ARGUMENTS.format(name=name, example='{"<argument>": <value>}', kind="what you wrote"))
    return callOf(name, arguments)


def readBlocks(text, names, start, end):
    calls, spans, position = [], [], 0
    for match in outsideThinking(text, start)[:MOST_CALLS]:
        if match.start() < position:
            continue
        stop, position = valueEnd(text, match.end(), end, start)
        calls.append(blockCall(match.group(1), text[match.end():stop], names))
        spans.append((match.start(), position))
    return calls, spans


# <function=name>...</function> and <invoke name="name">...</invoke>, with DeepSeek's ｜DSML｜ in their tags or not.
def readXmlCalls(text, names):
    plain = text.replace("｜DSML｜", "")
    calls, spans = readBlocks(plain, names, FUNCTION_START, FUNCTION_END)
    more, moreSpans = readBlocks(cutSpans(plain, spans), names, INVOKE_START, INVOKE_END)
    if not calls and not more:
        return [], text
    return calls + more, WRAPPERS.sub("", cutSpans(cutSpans(plain, spans), moreSpans))


# <tool_call>name<arg_key>key</arg_key><arg_value>value</arg_value>...</tool_call> (GLM).
def readArgPairs(text, names):
    calls, spans = [], []
    for match in outsideThinking(text, ARG_CALL)[:MOST_CALLS]:
        if spans and match.start() < spans[-1][1]:
            continue
        name, arguments, position = match.group(1), {}, match.end()
        while len(arguments) < MOST_PARTS:
            key = ARG_KEY.match(text, position)
            if key is None:
                break
            end, position = valueEnd(text, key.end(), ARG_END, ARG_KEY)
            arguments[key.group(1)] = parameterValue(text[key.end():end], kindsOf(names, name, key.group(1)))
        close = re.compile(r"\s*</tool_call\s*>", re.IGNORECASE).match(text, position)
        calls.append(callOf(name, arguments))
        spans.append((match.start(), close.end() if close else position))
    return (calls, WRAPPERS.sub("", cutSpans(text, spans))) if calls else ([], text)


# A value of the grammar of Gemma 4, from position: (the value, where it ends). Keys have no quotes, a text is between <|"|> (or <escape>),
# and a word without quotes is a number, true, false, null or a text.
def gemmaValue(text, position, depth=0):
    if depth > DEPTH:
        raise ValueError("the arguments are nested too deep")
    while text[position:position + 1].isspace():
        position += 1
    for quote in GEMMA_QUOTES:
        if text.startswith(quote, position):
            end = text.find(quote, position + len(quote))
            if end < 0:
                raise ValueError("a text does not end")
            return text[position + len(quote):end], end + len(quote)
    char = text[position:position + 1]
    if char == '"':
        return decodeAt(text, position)
    if char in ("{", "["):
        return gemmaGroup(text, position, depth)
    word = GEMMA_BARE.match(text, position)
    return bareWord(word.group(0).strip()), word.end()


def bareWord(word):
    try:
        return parseJson(word) if word in ("true", "false", "null") or re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", word) else word
    except ValueError:
        return word


def gemmaGroup(text, position, depth):
    closing, isObject = ("}", True) if text[position] == "{" else ("]", False)
    result, position = ({} if isObject else []), position + 1
    while True:
        while text[position:position + 1].isspace() or text[position:position + 1] == ",":
            position += 1
        if position >= len(text):
            raise ValueError("the arguments do not end")
        if text[position] == closing:
            return result, position + 1
        if isObject:
            key = GEMMA_KEY.match(text, position)
            if key is None:
                raise ValueError("a key of the arguments cannot be read")
            value, position = gemmaValue(text, key.end(), depth + 1)
            result[next(part for part in key.groups() if part is not None).strip()] = value
        else:
            value, position = gemmaValue(text, position, depth + 1)
            result.append(value)


def readGemma(text, names):
    calls, spans = [], []
    pattern = GEMMA_CALL if re.search(r"<\|tool_call>|<start_function_call>", text, re.IGNORECASE) else GEMMA_BARE_CALL
    for match in outsideThinking(text, pattern)[:MOST_CALLS]:
        if spans and match.start() < spans[-1][1] or pattern is GEMMA_BARE_CALL and not knownName(match.group(1), names or {}):
            continue
        try:
            arguments, end = gemmaValue(text, match.end())
        except (ValueError, IndexError):
            calls.append(problemCall(match.group(1), text[match.start():match.start() + 2000], BAD_ARGUMENTS.format(
                name=match.group(1), example='call:name{key:<|"|>text<|"|>,count:3}', kind="what you wrote")))
            spans.append((match.start(), len(text)))
            break
        calls.append(callOf(match.group(1), arguments))
        spans.append((match.start(), GEMMA_END.match(text, end).end()))
    return (calls, WRAPPERS.sub("", cutSpans(text, spans)).replace("<|tool_response>", "")) if calls else ([], text)


# The JSON of a call from position, also when it is almost right: (the arguments or None, where it ends). until is where it ends at the latest.
def jsonAt(text, position, until=None):
    try:
        value, end = decodeAt(text, position)
    except ValueError:
        stop = until.search(text, position) if until is not None else None
        body = text[position:stop.start() if stop else len(text)]
        return jsonArguments(unfence(body)), (stop.start() if stop else len(text))
    return (value if isinstance(value, dict) else None), end


def knownName(name, names):
    return names is None or name in names or any(known.endswith("__" + name) for known in names)


# The calls of gpt-oss. What stays of the channels around them is markup, which answerText takes out of the answer.
def readHarmony(text, names):
    calls, spans = [], []
    for match in outsideThinking(text, HARMONY_CALL)[:MOST_CALLS]:
        if spans and match.start() < spans[-1][1] or not match.group(1) and not knownName(match.group(2), names or {}):
            continue
        arguments, end = jsonAt(text, match.end(), HARMONY_STOP)
        end = HARMONY_TAIL.match(text, end).end()
        calls.append(callOf(match.group(2), arguments) if arguments is not None else problemCall(match.group(2), text[match.end():end], BAD_API_JSON))
        spans.append((match.start(), end))
    return (calls, cutSpans(text, spans)) if calls else ([], text)


# The special tokens of Kimi and DeepSeek, written the same way: DeepSeek's ｜ and ▁ are | and _ here.
def readTokenCalls(text, names):
    plain = TOKEN_MARK.sub(lambda match: "<|" + match.group(1).replace("▁", "_") + "|>", text)
    calls, spans = [], []
    for match in outsideThinking(plain, TOKEN_CALL)[:MOST_CALLS]:
        name = match.group(1) or match.group(2)
        stop = TOKEN_END.search(plain, match.end())
        end = stop.start() if stop else len(plain)
        arguments = jsonArguments(unfence(plain[match.end():end]))
        calls.append(callOf(name, arguments) if arguments is not None else problemCall(name, plain[match.end():end], BAD_API_JSON))
        spans.append((match.start(), stop.end() if stop else end))
    return (calls, WRAPPERS.sub("", cutSpans(plain, spans))) if calls else ([], text)


def readMistral(text, names):
    calls, spans = [], []
    for match in outsideThinking(text, MISTRAL_CALL)[:MOST_CALLS]:
        arguments, end = jsonAt(text, match.end(), MISTRAL_END)
        calls.append(callOf(match.group(1), arguments) if arguments is not None else problemCall(match.group(1), text[match.end():end], BAD_API_JSON))
        spans.append((match.start(), end))
    return (calls, WRAPPERS.sub("", cutSpans(text, spans))) if calls else ([], text)


# <tool_call><name>files__read_file</name><arguments>{...}</arguments></tool_call>, as some small models write it.
def readNamedTags(text, names):
    calls, spans = [], []
    for match in outsideThinking(text, NAMED_TAGS)[:MOST_CALLS]:
        if not knownName(match.group(1), names):
            continue
        arguments = jsonArguments(unfence(match.group(3)))
        calls.append(callOf(match.group(1), arguments) if arguments is not None else blockCall(match.group(1), match.group(3), names))
        spans.append(match.span())
    return (calls, WRAPPERS.sub("", cutSpans(text, spans))) if calls else ([], text)


# A call written as a tag named after its tool: <team__send_message>{"to": ...}</team__send_message>, or with a tag for each argument
# (<path>a.md</path>). Gemma 3 4B wrote so in real runs. Only the names of the tools of the model open such a tag, and a tag with
# nothing that can be read in it is not a call.
def readToolTags(text, names):
    if not names:
        return [], text
    tails = {}
    for known in names:
        tails.setdefault(known.rpartition("__")[2].lower(), []).append(known)
    meant = {known.lower(): known for known in names} | {tail: found[0] for tail, found in tails.items() if len(found) == 1 and tail}
    pattern = re.compile(r"<(" + "|".join(re.escape(name) for name in sorted(meant, key=len, reverse=True)) + r")\s*>", re.IGNORECASE)
    calls, spans = [], []
    for match in outsideThinking(text, pattern)[:MOST_CALLS]:
        if spans and match.start() < spans[-1][1]:
            continue
        name, close = meant[match.group(1).lower()], re.compile(rf"</\s*{re.escape(match.group(1))}\s*>", re.IGNORECASE)
        start = len(text) - len(text[match.end():].lstrip())
        if text[start:start + 1] == "{":
            arguments, end = jsonAt(text, start, close)
            arguments = innerArguments(arguments)
        else:
            closing = close.search(text, match.end())
            end = closing.start() if closing else len(text)
            arguments = {key: parameterValue(value, kindsOf(names, name, key)) for key, value in CHILD_TAG.findall(text[match.end():end]) if key in (names.get(name) or {})}
        if not arguments and text[match.end():end].strip():
            continue
        tail = re.compile(r"\s*" + close.pattern, re.IGNORECASE).match(text, end)
        calls.append(callOf(name, arguments or {}))
        spans.append((match.start(), tail.end() if tail else end))
    return (calls, cutSpans(text, spans)) if calls else ([], text)


# The arguments of a call inside a tag named after its tool, also when the model wrote the whole call there ({"name": ..., "arguments": {...}}).
def innerArguments(value):
    if isinstance(value, dict) and set(value) <= {"name", "arguments", "parameters", "type"}:
        inner = value.get("arguments") if isinstance(value.get("arguments"), dict) else value.get("parameters")
        return inner if isinstance(inner, dict) else value
    return value


# The readers of the markup of the families, each with what shows that a text may hold its calls.
READERS = ((lambda text: "to=" in text, readHarmony), (lambda text: "tool" in text and ("call_begin" in text or "call▁begin" in text), readTokenCalls),
           (lambda text: "[ARGS]" in text.upper(), readMistral), (lambda text: "<arg_key>" in text.lower(), readArgPairs),
           (lambda text: "call" in text.lower() and "{" in text and ("<|tool_call>" in text or "<start_function_call>" in text or "call:" in text.replace(" ", "")), readGemma),
           (lambda text: "<function" in text.lower() or "<invoke" in text.lower() or "dsml" in text.lower(), readXmlCalls),
           (lambda text: "name>" in text.lower(), readNamedTags), (lambda text: "<" in text and ">" in text, readToolTags))


# The calls written in the markup of a family, and the text without them: ([], text) when there is none. A text can mix forms: each reader
# reads what the ones before left.
def readFamilyCalls(text, names):
    calls = []
    for shows, reader in READERS:
        if shows(text):
            found, rest = reader(text, names)
            if found:
                calls += found
                text = rest
    return calls, text
