# The general agent: it does what the user (or the leader) writes in its instructions, instead of one task of the list. Its harness is the one of
# every loop (base_loop.py): it works in its conversation with its tools and its folder, follows its rules, and the user approves its result.
# The rules are the general rules of agent-rules (AGENT_RULES.md) and the rules files the user or the leader chose for it (listRules).
# Before the user sees a draft, a strict review checks it against the instructions and the rules (it can read the files to verify it). A real
# problem sends the draft back to the agent with what to fix, CHECK_ROUNDS times at most, so the user gets the best draft the agent can write.
# If the user does not approve the result, what the agent changed in the files is put back.
import re
from pathlib import Path

import agent_prompts as prompts
from agent_conversation import RUNNING_TOOLS, announcedStep
from base_loop import Loop
from harness_utils import GENERAL_RULES, rulesFileOf
from model_adapters import adapterOf
from reply_words import labelValue, plainLines


CHECK_ROUNDS = 2
ECHO_CHARS = 120
VERDICT_MARKS = " \t.*`\"'#>_!-"
VERDICT_LABEL = re.compile(r"^(?:the\s+)?(?:verdict|answer|result|review)(?:\s+is)?[\s:=*`\"'_\-–—]*(?=good\b)", re.IGNORECASE)
# A verdict that is only one of these words, on a line of its own, is GOOD too.
ALSO_GOOD = ("good", "approved", "pass", "passed", "lgtm", "accepted", "ok", "okay")
RECORD_FILES = 15
RECORD_CALLS = 12
RECORD_CHARS = 240
# The tools that only look: what the review must know is what the agent did, not what it read.
LOOKING_TOOLS = ("files__list_files", "files__find_files", "files__search_files", "files__read_file", "team__read", "transfer__list_clips", "processes__check_process")


# What the agent really did with its tools, for the review of its draft: the files it changed (those SwarmUP keeps to put back) and its last calls
# that did something, with how they ended. In a real run, a small model wrote "fixed, and all the tests pass" without changing a file, after a run of the
# tests that failed, and its review could not tell: with the records it can.
def describeWork(loop):
    changed = [Path(change["path"]).name for change in loop.progress.get("changes") or []]
    lines = [f"- The files it changed: {', '.join(changed[:RECORD_FILES]) if changed else 'none'}."]
    messages = loop.conversation.messages if loop.conversation is not None else []
    acts = [message for message in messages if message["role"] == "tool" and not str(message.get("name") or "").startswith(LOOKING_TOOLS)]
    for message in acts[-RECORD_CALLS:]:
        result = " ".join(str(message.get("content") or "").split())
        lines.append(f"- {message['name']}: {'it failed. ' if message.get('error') else ''}{result[:RECORD_CHARS]}")
    if not acts:
        lines.append("- It only looked: it ran no command and no wheel, and changed nothing with its tools.")
    # A coding agent runs its commands itself, outside the conversation: nothing is said of them. In a real run, a draft said "these changes
    # should make the tests pass" after edits only, and its review could not see that no test ran.
    elif not any(str(message.get("name") or "").startswith(RUNNING_TOOLS) for message in acts) and not getattr(adapterOf(loop.agent), "runsTools", False):
        lines.append("- It ran no command and no wheel: no test, no build and no script ran.")
    return "\n".join(lines)


# A verdict that starts with GOOD, or that ends with it after the model thought aloud. A model often dresses the word: **GOOD**, "Verdict: GOOD",
# "✅ GOOD", "## Verdict — good", or says it with another word alone on its line (APPROVED, PASS).
def isGood(verdict):
    lines = [VERDICT_LABEL.sub("", line).strip(VERDICT_MARKS) for line in plainLines(verdict)]
    lines = [line for line in lines if line]
    return bool(lines) and (lines[0].upper().startswith("GOOD") or lines[0].lower() in ALSO_GOOD or lines[-1].lower() in ALSO_GOOD)


# The verdict of a review in the form GENERAL_CHECK_PROMPT asks for (what was asked, each done or not, then the verdict): what follows its
# VERDICT, without the word that judges before the problems. A small model saw an unfinished result only when it had to say first what was
# asked and whether each part was done (12 right answers of 12 on Qwen3-8B, and none of 8 before). A review written otherwise is its own verdict.
# The verdict is what follows its last label, however the model wrote it (VERDICT:, **Verdict** -, "The verdict is", ## Verdict on its own line).
JUDGING_WORDS = re.compile(r"^[\W_]*(?:bad|not good|not done|not ok|rejected|incomplete)\b[ \t.:!,;*_-]*\n?", re.IGNORECASE)


def verdictOf(reply):
    text = str(reply or "").strip()
    verdict = labelValue(text, "verdict")
    if verdict is None:
        return text
    return JUDGING_WORDS.sub("", verdict).strip() or verdict


# Whether a verdict only says the draft again: one of them starts like a part of the other.
def repeats(verdict, draft):
    said, written = " ".join(str(verdict or "").split()), " ".join(str(draft or "").split())
    return len(said) >= ECHO_CHARS and len(written) >= ECHO_CHARS and (said[:ECHO_CHARS] in written or written[:ECHO_CHARS] in said)


class GeneralLoop(Loop):
    # rules are names of listRules (or their files).
    def __init__(self, agent, prompt, rules=(), numberOfLoops=5):
        self.ruleNames = [str(name) for name in rules or ()]
        files = [rulesFileOf(name) for name in self.ruleNames]
        unknown = [name for name, file in zip(self.ruleNames, files) if file is None]
        if unknown:
            raise ValueError(f"There are no rules called {', '.join(unknown)} in agent-rules.")
        super().__init__(agent, numberOfLoops, [GENERAL_RULES, *dict.fromkeys(files)])
        self.prompt = str(prompt or "").strip()
        self.checks = 0

    # The instructions, with the part of the new request of the user in a round after the first.
    def instructions(self):
        return f"{self.prompt}\n\nIn this round, the user also asks: {self.roundRequest}" if self.roundRequest else self.prompt

    def describeTask(self):
        ended = not self.ruleNames or self.prompt.endswith((".", "!", "?"))
        return (self.prompt if ended else f"{self.prompt}.") + self.describeRules()

    def describeRules(self):
        return f" It follows the rules: {', '.join(self.ruleNames)}." if self.ruleNames else ""

    # The review of a draft: "" when it is good, otherwise what the agent must fix. A draft is reviewed CHECK_ROUNDS times at most in a run, so
    # the agent is never sent back again and again for small things.
    def checkResult(self, draft):
        if not draft.strip():
            return "Your answer is empty. Do the work and give its result."
        if self.checks >= CHECK_ROUNDS:
            return ""
        self.checks += 1
        # A result that ends with what the agent is about to do is not done, whatever a review says: in a real run, a small model described the two
        # bugs, wrote "I will now fix these functions and verify that the tests pass", and its review (the same small model) found it good.
        step = announcedStep(draft)
        if step and not getattr(self, "planning", False):
            return prompts.UNFINISHED_RESULT.format(step=step)
        prompt = prompts.GENERAL_CHECK_PROMPT.format(prompt=self.instructions(), rules=self.rules or "None.", draft=draft, work=describeWork(self))
        # A capable model verifies the draft in the files. A small local model loses its way there (in real runs it searched for 34 steps, then gave
        # the result back instead of a verdict, and the agent was told to change its result into itself): it judges from the records, which are in
        # the prompt, in one answer. So does a model whose review with tools gave no verdict. A result given back twice is no verdict: the user reads the draft.
        local = bool(getattr(self.agent, "local", False))
        verdict = "" if local else self.askAgent(prompt, own=False, tools=True).strip()
        if local or repeats(verdict, draft):
            verdict = self.askAgent(prompt, own=False, tools=False, alone=True).strip()
        return "" if isGood(verdictOf(verdict)) or repeats(verdict, draft) else verdictOf(verdict)

    def followUpTask(self):
        request = self.team.currentRequest()
        part = prompts.FOLLOW_UP_PART.format(part=self.roundRequest) if self.roundRequest.strip() != request.strip() else ""
        return prompts.FOLLOW_UP_TASK_PROMPT.format(request=request, part=part, prompt=self.prompt)

    def run(self):
        if not self.prompt:
            raise ValueError("This agent has no instructions. Write what it must do.")
        self.checks = 0
        task = self.followUpTask() if self.roundRequest and self.team else prompts.GENERAL_TASK_PROMPT.format(prompt=self.instructions())
        result = self.reviewLoop(task, self.checkResult, key="result")
        if result is None:
            if self.rollback():
                self.notifyUser("The result was not approved, so every file the agent changed is back to how it was.")
            else:
                self.notifyUser("The result was not kept.")
            return None
        path = self.saveResult("result", result)
        self.notifyUser(f"The result is saved in {path}.")
        return result
