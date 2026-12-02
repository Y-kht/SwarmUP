# The words of a reply that was asked to be in a fixed form: a verdict (GOOD, or the problems), OK, CONFIRMED or REJECTED, keep or remove, a
# STATUS, and labeled lines (CLAIM:, VERDICT:). A model often dresses them in Markdown (**GOOD**, "## Verdict", "- STATUS: Valid", "1. CLAIM:"),
# puts its own words before them ("The verdict is GOOD", "Verdict — good"), adds a sign (✅ OK), or writes the name of an agent in another case
# (writer for Writer). They are read as the words they are. A word that is denied ("not good", "cannot confirm") is not that word, and nothing
# is read from a reply that does not say it: it goes back to the model with what to write.
import re


# What dresses the start of a line: quotes, headings, bullets, numbers, signs and the marks of bold and italics.
DRESSING = re.compile(r"^[\s>#*_`~|•·+=\-–—✅✔☑️❌✗✘⚠]*(?:\(?\d{1,2}[.)]\s+)?[\s*_`~✅✔☑️❌✗✘⚠]*")
EMPHASIS = re.compile(r"\*\*|__|(?<!\w)[*_](?=\w)|(?<=\w)[*_](?!\w)|`")
SEPARATOR = r"\s*(?:\bis\b|:|=|-|–|—)\s*"
DENIAL = re.compile(r"\b(?:not|no|never|cannot|can't|isn't|aren't|wasn't|don't|doesn't|didn't|won't|hardly)\b[\w\s,]{0,12}$", re.IGNORECASE)
LEADING_WORDS = r"(?:(?:the|my|final|overall|your|its|a)\s+)*"


def plainLine(line):
    return EMPHASIS.sub("", DRESSING.sub("", str(line))).strip()


def plainLines(text):
    return [line for line in (plainLine(line) for line in str(text or "").splitlines()) if line]


# What follows the last label of a reply, with the lines after it as they were written (VERDICT: x, **Verdict** - x, "The verdict is x", or
# the label alone on its line), or None when the reply has no such label. label is a pattern: "verdict", "decision|choice".
def labelValue(text, label):
    lines, found = str(text or "").splitlines(), None
    pattern = re.compile(rf"^{LEADING_WORDS}(?:{label})\b(?:{SEPARATOR}(.*)|\s*)$", re.IGNORECASE)
    for number, line in enumerate(lines):
        match = pattern.match(plainLine(line))
        if match:
            found = "\n".join([(match.group(1) or "").strip(), *lines[number + 1:]]).strip()
    return found


def denied(text, position):
    return bool(DENIAL.search(text[max(0, position - 30):position]))


def saidWords(text, choices):
    plain = " ".join(plainLines(text))
    pattern = re.compile(r"\b(" + "|".join(re.escape(word) for word in sorted(choices, key=len, reverse=True)) + r")\b", re.IGNORECASE)
    return [choices[match.group(1).lower()] for match in pattern.finditer(plain) if not denied(plain, match.start())]


# The value of the first of choices ({word: value}) that the reply says, and does not deny. None when it says none of them.
def firstWord(text, choices):
    said = saidWords(text, choices)
    return said[0] if said else None


# The value the reply says, when all it says of choices means one thing: "keep or remove", copied from an example, is no decision.
def onlyWord(text, choices):
    said = set(saidWords(text, choices))
    return said.pop() if len(said) == 1 else None


# Whether the first line of a reply starts with one of words, not denied: "OK.", "**GOOD**", "✅ OK, it follows them".
def startsWith(text, words):
    lines = plainLines(text)
    if not lines:
        return False
    return bool(re.match(r"(?:" + "|".join(re.escape(word) for word in words) + r")\b", lines[0], re.IGNORECASE))


OK_WORDS = ("ok", "okay", "yes", "all good")
KEPT_RULES = re.compile(r"\b(?:follows|respects|meets|satisfies|complies with|obeys|keeps)\s+(?:all|every|each)\b|\bbreaks? no\b|\bno rules? (?:is|are|was|were) broken\b|"
                        r"\bdoes not break any\b|\bno violations?\b", re.IGNORECASE)
RESERVATION = re.compile(r"\b(?:but|except|however|although)\b", re.IGNORECASE)
REPLY_WORDS = 40


# Whether a check that was asked to reply only OK says that all is right: "OK", "**OK.**", "✅ OK", or a short reply that says every rule is kept.
# A reservation ("OK, but rule 2...") is no OK.
def isOk(reply):
    plain = " ".join(plainLines(reply))
    if RESERVATION.search(plain):
        return False
    return startsWith(reply, OK_WORDS) or len(plain.split()) <= REPLY_WORDS and bool(KEPT_RULES.search(plain))


def squash(text):
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


# The agent a model named: its name as it is, or in another case or with other separators ("writer", "the Writer"), when one agent only is so.
def nameOf(written, names):
    if written in names:
        return written
    wanted = squash(re.sub(r"^\s*(?:the|agent)\s+", "", str(written), flags=re.IGNORECASE))
    same = [name for name in names if squash(name) == wanted]
    return same[0] if len(same) == 1 else written


# A reply that gives something for each agent ({agent: ...}), under the names of the agents it means.
def byNames(reply, names):
    return {nameOf(key, names): value for key, value in reply.items()} if isinstance(reply, dict) else reply
