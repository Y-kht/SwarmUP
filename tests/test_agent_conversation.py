import contextlib
import copy
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from patching import everywhere
from pathlib import Path
from unittest import mock

# The modules of SwarmUP are in the folders of src/backend. Their names have hyphens, so they are not packages: each folder goes on the path.
sys.path[:0] = [str(folder) for folder in sorted((Path(__file__).resolve().parent.parent / "src" / "backend").iterdir()) if folder.is_dir() and not folder.name.startswith(("_", "."))]
import agent_conversation
import agent_prompts as prompts
import harness_utils
from agent_conversation import Conversation, describeCall
from mission_memory import WorkSession
from model_support import ModelMemoryError
from agent_tools import undoChanges
from mcp_gateway import Gateway, builtinServers
from base_loop import Loop
from checking_loops import WorkerLoop
from harness_utils import SwarmStopped
from call_formats import answerText
from call_reader import BAD_LIMIT, apiCall, readCutCalls, tidyCalls
from model_clients import ApiModel, LocalModel, claudeMessages, localMessages, openAiMessages, readToolCalls
from model_support import ModelError
from swarm_harness import Swarm
from tool_guide import textToolsPrompt
from writing_loops import AuthorLoop


def call(name, number=1, **arguments):
    return {"id": f"call{number}", "name": name, "arguments": arguments}


# The full name of a tool of SwarmUP (its server, then its name), as the model sees it.
SERVERS = {tool.name: spec.name for spec in builtinServers() for tool in spec.tools}


def full(name):
    return f"{SERVERS[name]}__{name}" if name in SERVERS else name


def act(name, number=1, **arguments):
    return call(full(name), number, **arguments)


# The tools of an agent, reached through its link to a gateway, as the agent reaches them.
class Box:
    def __init__(self, loop):
        self.loop, self.gateway = loop, Gateway("m1")
        self.link = self.gateway.link(loop)

    def run(self, name, arguments):
        return self.link.call(full(name), arguments)

    def available(self):
        return [tool["name"].split("__")[-1] for tool in self.link.tools()]


def say(text):
    return {"text": text, "calls": []}


def use(*calls, text=""):
    return {"text": text, "calls": list(calls)}


# A model that holds a conversation. Each reply is a dictionary, or a function of the loop that gives one (to act while the model thinks).
class FakeChat:
    def __init__(self, replies, loop=None):
        self.replies = list(replies)
        self.seen = []
        self.loop = loop

    def converse(self, system, messages, tools):
        self.seen.append({"system": system, "messages": copy.deepcopy(messages), "tools": [tool["name"].split("__")[-1] for tool in tools]})
        reply = self.replies.pop(0)
        return reply(self.loop) if callable(reply) else reply


# A loop that only asks its model, without the user.
class ChatLoop(Loop):
    def run(self):
        return self.askAgent("Do your task.")


class ConversationTestCase(unittest.TestCase):
    def setUp(self):
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        self.files = Path(files.name).resolve()
        (self.files / "agent-files").mkdir()
        patcher = everywhere(harness_utils, "AGENT_FILES", self.files / "agent-files")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.work = self.files / "project"
        (self.work / "notes").mkdir(parents=True)
        (self.work / "notes" / "ideas.md").write_text("Bees\nHoney is sweet\nWax\n", encoding="utf-8")
        self.asked = []

    # A loop without a person: the permissions are answered with decision, and what the loop says is kept.
    def quiet(self, loop, decision="once", answers=()):
        replies = list(answers)
        loop.said = []
        loop.notifyUser = loop.said.append
        loop.askUser = lambda question: replies.pop(0) if replies else "yes"
        loop.askPermission = lambda request: self.asked.append(request) or {"decision": decision, "message": "not now"}
        loop.askQuestions = lambda questions: self.asked.append(questions) or {"answer": ["Blue"]}
        return loop

    def chatLoop(self, replies, folder=True, decision="once", kind=ChatLoop):
        loop = self.quiet(kind(None), decision)
        loop.agent = FakeChat(replies, loop)
        if folder:
            loop.setFolder(self.work)
        return loop


class ToolboxTests(ConversationTestCase):
    def testFilesAreReadWithTheNumbersOfTheirLines(self):
        box = Box(self.chatLoop([]))
        self.assertEqual(box.run("read_file", {"path": "notes/ideas.md"}), ("notes/ideas.md (3 lines):\n     1\tBees\n     2\tHoney is sweet\n     3\tWax", False))
        text, error = box.run("read_file", {"path": "notes/ideas.md", "start_line": 2, "line_count": 1})
        self.assertIn("     2\tHoney is sweet\n[Lines 2 to 2 of 3. Read on with start_line=3.]", text)
        self.assertEqual(box.run("read_file", {"path": "../secret"})[1], True)
        self.assertEqual(box.run("read_file", {})[0], "Not done: files__read_file needs path (text: A path in your folder, or in @temp/, @memory/ or @long-term/.).")
        self.assertEqual(box.run("read_file", {"path": ["notes", "more"]})[0], 'Not done: path must be a text, not ["notes", "more"].')
        self.assertIn("notes is a folder", box.run("read_file", {"path": ["notes"]})[0])
        self.assertIn("there is no tool fly for you now", box.run("fly", {})[0])

    # What a model means is clear, and its form is not: the name with another separator, a key in another case, a number as text, null for nothing.
    def testACallThatIsRightInMeaningAndWrongInFormIsRun(self):
        box = Box(self.chatLoop([]))
        for name in ("files.read_file", "Files__Read_File", "functions.files__read_file", "read_file"):
            text, error = box.link.call(name, {"Path": "notes/ideas.md", "start_line": "2", "line_count": 1.0} if name == "read_file" else {"path": "notes/ideas.md"})
            self.assertFalse(error, f"{name}: {text}")
        self.assertIn("     2\tHoney is sweet\n[Lines 2 to 2 of 3.", text)
        self.assertFalse(box.link.call("files__read_file", {"path": "notes/ideas.md", "start_line": None, "line_count": ""})[1])
        self.assertEqual(box.link.call("files__read_file", None)[0], "Not done: files__read_file needs path (text: A path in your folder, or in @temp/, @memory/ or @long-term/.).")
        self.assertIn("there is no tool file__read for you now", box.link.call("file__read", {"path": "notes/ideas.md"})[0])
        self.assertIn("there is no tool None for you now", box.link.call(None, {})[0])

    # Values a model wrote without their names are fitted to the tool before the conversation keeps the call: a text alone is the argument the tool
    # needs, and read_file("a.md", 2) gives its arguments in their order. What cannot fit keeps its problem.
    def testArgumentsWrittenWithoutTheirNamesAreFittedToTheTool(self):
        box = Box(self.chatLoop([]))
        settled = box.link.settle({"id": "c1", "name": "read_file", "arguments": {}, "loose": "notes/ideas.md", "problem": "x"})
        self.assertEqual(settled, {"id": "c1", "name": "files__read_file", "arguments": {"path": "notes/ideas.md"}})
        settled = box.link.settle({"id": "c2", "name": "files__read_file", "arguments": {"line_count": 1}, "positional": ["notes/ideas.md", 2], "problem": "x"})
        self.assertEqual(settled["arguments"], {"path": "notes/ideas.md", "start_line": 2, "line_count": 1})
        self.assertEqual(box.link.call(settled["name"], settled["arguments"])[0].splitlines()[1], "     2\tHoney is sweet")
        kept = box.link.settle({"id": "c3", "name": "files__edit_file", "arguments": {}, "loose": "a.md", "problem": "the arguments..."})
        self.assertEqual((kept["problem"], "loose" in kept), ("the arguments...", False))
        self.assertEqual(box.link.settle({"id": "c4", "name": "no_such_tool", "arguments": {}, "loose": "a", "problem": "p"})["problem"], "p")
        self.assertIn("Did you mean files__read_file?", box.link.call("files__reed_file", {"path": "a"})[0])

    # A path that starts with / and is not in the folder is a path from the folder itself: small models write the root of their folder so.
    def testAPathFromTheRootOfTheFolderIsAPathOfTheFolder(self):
        box = Box(self.chatLoop([]))
        text, error = box.run("read_file", {"path": "/notes/ideas.md"})
        self.assertFalse(error, text)
        self.assertIn("Honey is sweet", text)
        self.assertFalse(box.run("write_file", {"path": "/made.md", "content": "x"})[1])
        self.assertEqual((self.work / "made.md").read_text(encoding="utf-8"), "x")
        self.assertFalse(box.run("read_file", {"path": str(self.work / "notes" / "ideas.md")})[1])
        self.assertFalse(box.run("read_file", {"path": "/notes/ideas.md"})[1])
        self.assertIn("is outside the folder", box.run("read_file", {"path": "/elsewhere/x.md"})[0])

    # An edit is made where the model meant it when one passage only can be meant: the numbers files__read_file shows, other line ends, and tabs
    # for spaces are set aside, and the model is told. Otherwise it is shown the closest passage, with the numbers of its lines.
    def testAnEditFindsThePassageTheModelMeant(self):
        box = Box(self.chatLoop([]))
        code = self.work / "calc.py"
        code.write_text("def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a + b\n", encoding="utf-8")
        box.run("read_file", {"path": "calc.py"})
        text, error = box.run("edit_file", {"path": "calc.py", "old_text": "def add(a, b):\n\treturn a - b\n", "new_text": "def add(a, b):\n\treturn a + b\n"})
        self.assertFalse(error, text)
        self.assertIn("its spaces and tabs were set aside", text)
        self.assertEqual(code.read_text(encoding="utf-8"), "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a + b\n")
        text, error = box.run("edit_file", {"path": "calc.py", "old_text": "     6\t    return a + b", "new_text": "     6\t    return a * b"})
        self.assertEqual((error, code.read_text(encoding="utf-8").splitlines()[5]), (False, "    return a * b"), text)
        text, error = box.run("edit_file", {"path": "calc.py", "old_text": "def add(a, b):\n    retrun a + b", "new_text": "x"})
        self.assertTrue(error)
        self.assertIn("The closest passage is at line 1:\n     1\tdef add(a, b):\n     2\t    return a + b", text)
        crlf = self.work / "notes.txt"
        crlf.write_bytes(b"one\r\ntwo\r\n")
        box.run("read_file", {"path": "notes.txt"})
        self.assertFalse(box.run("edit_file", {"path": "notes.txt", "old_text": "one\ntwo", "new_text": "1\n2"})[1])
        self.assertEqual(crlf.read_bytes(), b"1\r\n2\r\n")

    def testEveryChangeAsksTheUserAndCanBePutBack(self):
        loop = self.chatLoop([])
        box = Box(loop)
        self.assertEqual(box.run("edit_file", {"path": "notes/ideas.md", "old_text": "Wax", "new_text": "Pollen"}), ("Done: change notes/ideas.md (3 lines).", False))
        self.assertEqual(self.asked[-1]["action"], "change a file")
        self.assertIn("-Wax\n+Pollen", self.asked[-1]["detail"])
        box.run("write_file", {"path": "new/plan.md", "content": "A plan", "reason": "the user asked"})
        self.assertEqual((self.work / "new" / "plan.md").read_text(), "A plan")
        self.assertEqual(self.asked[-1]["reason"], "the user asked")
        box.run("move_path", {"source": "notes/ideas.md", "target": "notes/bees.md"})
        box.run("delete_path", {"path": "new"})
        self.assertFalse((self.work / "notes" / "ideas.md").exists())
        self.assertEqual(loop.describePending().split(":")[0], "It changed 4 paths that will be put back")
        self.assertEqual(undoChanges(loop), 4)
        self.assertEqual((self.work / "notes" / "ideas.md").read_text(), "Bees\nHoney is sweet\nWax\n")
        self.assertFalse((self.work / "notes" / "bees.md").exists())
        self.assertFalse((self.work / "new").exists())
        self.assertIn("Put back the 4 files and folders it had changed.", [action["text"] for action in loop.actions])

    def testARefusalAndAPermissionUntilTheNextRun(self):
        loop = self.chatLoop([], decision="deny")
        self.assertEqual(Box(loop).run("write_file", {"path": "a.txt", "content": "x"}), ("Not done: The user refused to let you create a file. They said: not now Go on without it, or ask your leader with team__send_message.", True))
        self.assertFalse((self.work / "a.txt").exists())
        loop = self.chatLoop([], decision="run")
        box = Box(loop)
        box.run("write_file", {"path": "a.txt", "content": "x"})
        box.run("write_file", {"path": "b.txt", "content": "y"})
        self.assertEqual(len(self.asked), 2)

    def testAnEditMustFindItsTextOnce(self):
        box = Box(self.chatLoop([]))
        (self.work / "twice.txt").write_text("a a")
        self.assertIn("is not in twice.txt", box.run("edit_file", {"path": "twice.txt", "old_text": "b", "new_text": "c"})[0])
        self.assertIn("is 2 times in twice.txt, at lines 1, 1.", box.run("edit_file", {"path": "twice.txt", "old_text": "a", "new_text": "c"})[0])
        # What a small model met in a real run: the same line in two functions. It is told where they are and how to change only one.
        (self.work / "calc.py").write_text("def multiply(a, b):\n    return a * b\n\n\ndef divide(a, b):\n    return a * b\n")
        refusal = box.run("edit_file", {"path": "calc.py", "old_text": "    return a * b\n", "new_text": "    return a / b\n"})[0]
        self.assertIn("is 2 times in calc.py, at lines 2, 6. To change one of them, give old_text again with the line before it", refusal)
        self.assertIn("only if every one of them must change", refusal)
        box.run("edit_file", {"path": "twice.txt", "old_text": "a", "new_text": "c", "replace_all": True})
        self.assertEqual((self.work / "twice.txt").read_text(), "c c")
        self.assertIn("is not a path inside your folder", box.run("write_file", {"path": "../out.txt", "content": "x"})[0])

    def testACommandRunsInTheFolderOnceTheUserAllowsIt(self):
        loop = self.chatLoop([])
        text, error = Box(loop).run("run_command", {"command": f'"{sys.executable}" -c "import os; print(os.getcwd())"'})
        self.assertEqual((text, error), (f"Exit code 0.\n{self.work}", False))
        self.assertEqual(self.asked[-1]["action"], "run a command")
        self.assertIn("Ran in", loop.actions[-1]["text"])

    # A command that failed is an error of the call, so the records and the model see it ("command not found" was once recorded as a success).
    def testACommandThatFailsIsAnErrorWithItsWholeOutput(self):
        text, error = Box(self.chatLoop([])).run("run_command", {"command": f'"{sys.executable}" -c "import sys; print(\'no swift\'); sys.exit(127)"'})
        self.assertTrue(error)
        self.assertEqual(text, "The command failed. Exit code 127.\nno swift")

    def testPlanModeAndAgentsWithoutAFolder(self):
        loop = self.chatLoop([])
        loop.planning = True
        self.assertNotIn("write_file", Box(loop).available())
        self.assertIn("read_file", Box(loop).available())
        self.assertNotIn("send_message", Box(loop).available())
        loop = self.chatLoop([], folder=False)
        loop.name = "Scratch"
        self.assertEqual(Box(loop).run("write_file", {"path": "draft.txt", "content": "x"})[1], False)
        self.assertEqual(self.asked, [])
        self.assertTrue((self.files / "agent-files" / "agent-workspaces" / "Scratch" / "draft.txt").exists())

    def testTheUserCanBeAsked(self):
        self.assertEqual(Box(self.chatLoop([])).run("ask_user", {"question": "Which color?", "options": ["Blue", "Red"]}), ("The user answered: Blue", False))
        self.assertEqual(self.asked[-1][0]["options"], [{"label": "Blue"}, {"label": "Red"}])


class ConversationTests(ConversationTestCase):
    def testTheModelReadsItsFilesThenAnswersAndKeepsTheConversation(self):
        loop = self.quiet(AuthorLoop(None, "bees", 50), answers=["shorter", "yes"])
        loop.agent = FakeChat([use(act("read_file", path="notes/ideas.md")), say("A long text about honey"), say("Honey.")], loop)
        loop.setFolder(self.work)
        self.assertEqual(loop.run(), "Honey.")
        first, second, third = loop.agent.seen
        self.assertIn("- notes/ideas.md (24 bytes)", first["system"])
        self.assertIn("THE RULES OF YOUR TASK", first["system"])
        self.assertIn("write_file", first["tools"])
        self.assertEqual(second["messages"][-1], {"role": "tool", "id": "call1", "name": "files__read_file", "content": "notes/ideas.md (3 lines):\n     1\tBees\n     2\tHoney is sweet\n     3\tWax", "error": False})
        self.assertEqual(third["messages"][-1], {"role": "user", "content": prompts.CONVERSATION_REVISION_PROMPT.format(feedback="shorter")})
        self.assertEqual(len(third["messages"]), 5)
        self.assertEqual(third["system"], first["system"])
        self.assertIn('[AuthorLoop] files__read_file("path": "notes/ideas.md")', loop.said)

    # An adapter can give anything as its calls (a model of an API, a coding agent, a person who types): the request goes on with what can be run.
    def testWhateverAnAdapterGivesAsCallsTheRequestGoesOn(self):
        odd = {"text": None, "calls": [{"name": "files.read_file", "arguments": '{"path": "notes/ideas.md", "start_line": "2"}'}, {"id": "c2", "name": None, "arguments": {}},
                                        {"id": "c3", "name": "files__list_files", "arguments": ["x"]}, "junk"]}
        loop = self.chatLoop([odd, say("Done")])
        self.assertEqual(loop.askAgent("Work."), "Done")
        results = [message for message in loop.agent.seen[1]["messages"] if message["role"] == "tool"]
        self.assertEqual([message["name"] for message in results], ["files__read_file", "unknown", "files__list_files"])
        self.assertIn("     2\tHoney is sweet", results[0]["content"])
        self.assertEqual([message["error"] for message in results], [False, True, True])
        self.assertIn("does not name a tool", results[1]["content"])
        # Values written without their names are the arguments the tool needs, when only one fit is possible: ["x"] is the path x.
        self.assertIn("There is no folder x", results[2]["content"])
        self.assertEqual(self.chatLoop(["Only words"]).askAgent("Work."), "Only words")
        self.assertEqual(self.chatLoop([{"calls": "none"}]).askAgent("Work."), "")

    def testAConversationThatCannotBeReadAgainStartsAgain(self):
        loop = self.chatLoop([say("Done")])
        loop.session = WorkSession("m1", "run")
        loop.resumed = True
        path = Conversation(loop).path()
        path.parent.mkdir(parents=True, exist_ok=True)
        for saved in ('{"system": "S", "messages": [{"role": "us', '[1, 2]', '{"system": "S", "messages": ["x"], "delivered": [0, 0]}', '{"system": "S", "messages": [], "delivered": "no"}'):
            path.write_text(saved, encoding="utf-8")
            self.assertEqual(Conversation.load(loop).messages, [], saved)

    # A small model often ends its answer with the step it is about to make, and stops there: it is asked once to make it, then to answer.
    def testAnAnswerThatEndsWithAStepItDidNotMakeIsAskedToMakeIt(self):
        loop = self.chatLoop([use(act("edit_file", path="notes/ideas.md", old_text="Wax", new_text="Wax and pollen")), say("I changed the notes. Let me read them again to check."),
                              use(act("read_file", path="notes/ideas.md")), say("I changed the notes, and they read well.")])
        self.assertEqual(loop.askAgent("Improve the notes."), "I changed the notes, and they read well.")
        asked = [message["content"] for message in loop.agent.seen[2]["messages"] if message["role"] == "user"]
        self.assertIn('Your answer ends with what you were about to do ("Let me read them again to check")', asked[-1])
        # Asked once: the same ending a second time is the answer.
        loop = self.chatLoop([say("Done. Let me run the tests."), say("Done. Let me run the tests.")])
        self.assertEqual(loop.askAgent("Work."), "Done. Let me run the tests.")
        self.assertEqual(len(loop.agent.seen), 2)
        # A plan says what the agent will do; a request of a leader is not its own work; and "let me know" announces nothing.
        for text, own, planning in (("My plan: first I read the notes. Then I will check the facts.", True, True), ("It is good. Let me check the facts.", False, False),
                                    ("Done. Let me know if you want changes.", True, False)):
            loop = self.chatLoop([say(text)])
            loop.planning = planning
            self.assertEqual(loop.askAgent("Work.", own=own) if own else Conversation(loop, own=False).ask("Work."), text)
            self.assertEqual(len(loop.agent.seen), 1, text)

    # What an agent does is shown in a line: a long path keeps its end, the file, and loses the folders it starts with.
    def testALongPathIsShownByItsEnd(self):
        folder = "/home/someone/projects/" + "a-very-long-folder-name/" * 4
        self.assertEqual(describeCall("files__read_file", {"path": folder + "calc.py", "start_line": 3}),
                         'files__read_file("path": ".../a-very-long-folder-name/a-very-long-folder-name/calc.py", "start_line": 3)')
        self.assertEqual(describeCall("processes__run_command", {"command": "x" * 100}), 'processes__run_command("command": "' + "x" * 77 + '...")')
        self.assertEqual(describeCall("files__write_file", {"path": "a.md", "content": "long " * 100}), 'files__write_file("path": "a.md")')

    def testMessagesArriveBetweenTwoStepsOfTheWork(self):
        def working(loop):
            loop.receive("Writer", "Use the word nectar.")
            loop.receiveFromUser("Be brief.")
            return use(act("list_files"))
        loop = self.chatLoop([working, say("Done")])
        loop.receive("Leader", "Welcome.")
        self.assertEqual(loop.askAgent("Work."), "Done")
        first, second = loop.agent.seen
        self.assertEqual(first["messages"][0]["content"], "[Message from Leader] Welcome.\n\nWork.")
        self.assertEqual(second["messages"][-1], {"role": "user", "content": "[Message from Writer] Use the word nectar.\n[Message from the user] Be brief."})

    def testACutCallIsNotRunAndTheLastStepIsSaid(self):
        loop = self.chatLoop([{"text": "", "calls": [act("write_file", path="a.txt", content="x")], "cut": True}, say("Smaller")])
        self.assertEqual(loop.askAgent("Work."), "Smaller")
        self.assertEqual(loop.agent.seen[1]["messages"][-1]["content"], f"Not done: {prompts.CUT_CALL}")
        self.assertFalse((self.work / "a.txt").exists())
        loop = self.chatLoop([use(act("list_files"))] * 3)
        with mock.patch.object(agent_conversation, "currentSetting", return_value=3):
            self.assertEqual(loop.askAgent("Work."), "")
        self.assertEqual(loop.agent.seen[2]["messages"][-1]["content"], prompts.LAST_STEP)
        self.assertIn("stopped at the limit of 3 steps", loop.activity[-1]["text"])

    # A local model that runs out of memory on a long conversation: the agent goes on with less of the old results, and it is told.
    def testAConversationTooLongForTheGpusMakesRoomAndGoesOn(self):
        (self.work / "long.md").write_text("word\n" * 9000, encoding="utf-8")
        def tooLong(loop):
            raise ModelMemoryError("The GPUs ran out of memory.", tokens=30000)
        loop = self.chatLoop([use(act("read_file", path="long.md")), tooLong, say("Done")])
        self.assertEqual(loop.askAgent("Work."), "Done")
        result = loop.agent.seen[-1]["messages"][2]["content"]
        self.assertIn(prompts.CUT_RESULT, result)
        self.assertLess(len(result), len(loop.agent.seen[1]["messages"][2]["content"]))
        self.assertTrue(any("too long for the memory" in text for text in loop.said))

    def testMemoryThatCannotBeFreedIsAnErrorWithItsMessage(self):
        def tooLong(loop):
            raise ModelMemoryError("The GPUs ran out of memory.", tokens=30000)
        loop = self.chatLoop([tooLong, say("Never")])
        with self.assertRaisesRegex(ModelMemoryError, "ran out of memory"):
            loop.askAgent("Work.")
        def notTheConversation(loop):
            raise ModelMemoryError("The model did not fit.")
        (self.work / "long.md").write_text("word\n" * 9000, encoding="utf-8")
        loop = self.chatLoop([use(act("read_file", path="long.md")), notTheConversation, say("Never")])
        with self.assertRaisesRegex(ModelMemoryError, "did not fit"):
            loop.askAgent("Work.")

    # Many small steps and long drafts: there is no long result to cut, so the old steps themselves leave. The task and the last steps stay.
    def testRoomIsMadeByTakingOutOldStepsWhenNoResultIsLong(self):
        first = [use(dict(act("find_files", pattern=f"{number}*"), id=f"s{number}")) for number in range(16)]
        tries = []
        def tooLong(loop):
            tries.append(1)
            raise ModelMemoryError("The GPUs ran out of memory.", tokens=12000)
        loop = self.chatLoop([*first, tooLong, say("Done")])
        self.assertEqual(loop.askAgent("Do your task."), "Done")
        seen = loop.agent.seen[-1]["messages"]
        self.assertEqual(seen[0]["content"], "Do your task.")
        self.assertLess(len(seen), len(loop.agent.seen[-2]["messages"]))
        self.assertTrue(any(prompts.OLD_STEPS in str(message["content"]) for message in seen))
        self.assertEqual(seen[-1]["role"], "tool")
        for number, message in enumerate(seen):
            if message["role"] == "tool":
                self.assertEqual(seen[number - 1]["role"] if seen[number - 1]["role"] == "assistant" else "tool", seen[number - 1]["role"])

    def testTheSizeOfAConversationCountsTheArgumentsOfItsCalls(self):
        conversation = Conversation(self.chatLoop([]))
        conversation.messages = [{"role": "assistant", "content": "", "calls": [{"id": "1", "name": "files__write_file", "arguments": {"content": "x" * 5000}}]}]
        self.assertGreater(conversation.size(), 5000)

    def testAFailedMemoryStepAlsoLowersTheLimitForTheNextSteps(self):
        (self.work / "long.md").write_text("word\n" * 9000, encoding="utf-8")
        def tooLong(loop):
            raise ModelMemoryError("The GPUs ran out of memory.", tokens=30000)
        loop = self.chatLoop([use(act("read_file", path="long.md")), tooLong, use(act("read_file", path="long.md", start_line=2)), say("Done")])
        self.assertEqual(loop.askAgent("Work."), "Done")
        self.assertLess(sum(len(str(message["content"])) for message in loop.agent.seen[-1]["messages"]), 30000)

    # A long answer is cut at the limit of the tokens of the model: the model goes on, and the agent gets the whole answer.
    def testAnAnswerCutAtTheLimitOfItsTokensIsContinued(self):
        loop = self.chatLoop([{"text": "The first part of the", "calls": [], "cut": True}, {"text": "review goes on,", "calls": [], "cut": True}, say("and ends here.")])
        self.assertEqual(loop.askAgent("Work."), "The first part of the review goes on, and ends here.")
        self.assertEqual(loop.agent.seen[1]["messages"][-1]["content"], prompts.CUT_ANSWER)

    def testAnAnswerThatKeepsBeingCutEndsAndIsTold(self):
        loop = self.chatLoop([{"text": f"Part {number}", "calls": [], "cut": True} for number in range(9)])
        answer = loop.askAgent("Work.")
        self.assertEqual(answer.count("Part"), agent_conversation.CUT_TURNS + 1)
        self.assertIn("still too long", loop.activity[-1]["text"])

    # A model that keeps repeating calls that are refused is stuck: its request ends, instead of using all its steps.
    def testARequestStuckOnRepeatedCallsEnds(self):
        first, second = act("list_files"), act("find_files", pattern="*.md")
        loop = self.chatLoop([use(dict(first, id=f"a{number}") if number % 2 else dict(second, id=f"b{number}")) for number in range(60)])
        self.assertEqual(loop.askAgent("Work."), "")
        self.assertLess(len(loop.agent.seen), 20)
        self.assertEqual(loop.agent.seen[-1]["tools"], [])
        self.assertIn(prompts.LAST_STEP, str(loop.agent.seen[-1]["messages"][-1]["content"]))
        self.assertTrue(any("kept repeating" in item["text"] for item in loop.activity))

    def testALongFileIsWrittenInParts(self):
        replies = [use(act("write_file", path="review.md", content="The first part.")), use(act("write_file", path="review.md", content="The second part.", append=True)),
                   use(act("write_file", path="review.md", content="The third part.\n", append=True)), say("Done.")]
        loop = self.chatLoop(replies)
        self.assertEqual(loop.askAgent("Work."), "Done.")
        self.assertEqual((self.work / "review.md").read_text(encoding="utf-8"), "The first part.\nThe second part.\nThe third part.\n")

    def testAppendingToAFileThatDoesNotExistCreatesIt(self):
        loop = self.chatLoop([use(act("write_file", path="new.md", content="Text.", append=True)), say("Done.")])
        loop.askAgent("Work.")
        self.assertEqual((self.work / "new.md").read_text(encoding="utf-8"), "Text.")

    # The leader lists what the swarm did before a stop while it may be in a long request of its own: one message never waits behind that request.
    def testOneMessageNeverWaitsBehindALongRequestOfTheAgent(self):
        loop = self.chatLoop([say("What the swarm did.")])
        with loop.thinking:
            answers = []
            thread = threading.Thread(target=lambda: answers.append(loop.askAgent("List what was done.", own=False, tools=False)), daemon=True)
            thread.start()
            thread.join(5)
        self.assertEqual(answers, ["What the swarm did."])

    # A model that cannot fit its work in one call is not left to try again and again: it gives it as its answer, which goes on as long as it needs.
    def testCallsThatKeepBeingCutEndInAnAnswerInWords(self):
        long = {"text": "", "calls": [act("write_file", path="review.md", content="x")], "cut": True}
        loop = self.chatLoop([long, long, {"text": "The first part of", "calls": [], "cut": True}, say("the review.")])
        self.assertEqual(loop.askAgent("Work."), "The first part of the review.")
        self.assertEqual(loop.agent.seen[2]["tools"], [])
        self.assertEqual(loop.agent.seen[2]["messages"][-1]["content"], prompts.CUT_CALLS)
        self.assertEqual(loop.agent.seen[3]["messages"][-1]["content"], prompts.CUT_ANSWER)
        self.assertFalse((self.work / "review.md").exists())

    def testLongCallsThatCannotBeReadAlsoEndInAnAnswerInWords(self):
        broken = lambda number: {"text": "", "calls": [{"id": f"b{number}", "name": "unknown", "arguments": {}, "problem": "this tool call is not valid JSON.", "text": "x" * 3000}]}
        loop = self.chatLoop([broken(1), broken(2), say("The review, in words.")])
        self.assertEqual(loop.askAgent("Work."), "The review, in words.")
        self.assertEqual(loop.agent.seen[2]["tools"], [])
        self.assertEqual(loop.agent.seen[2]["messages"][-1]["content"], prompts.CUT_CALLS)
        self.assertNotIn("text", loop.agent.seen[2]["messages"][1]["calls"][0])

    def testShortCallsThatCannotBeReadKeepTheirTools(self):
        broken = lambda number: {"text": "", "calls": [{"id": f"b{number}", "name": "unknown", "arguments": {}, "problem": "this tool call is not valid JSON.", "text": "{x"}]}
        loop = self.chatLoop([broken(1), broken(2), say("Done.")])
        loop.askAgent("Work.")
        self.assertTrue(loop.agent.seen[2]["tools"])

    def testACutCallThenAGoodOneDoesNotEndTheRequest(self):
        long = {"text": "", "calls": [act("write_file", path="review.md", content="x")], "cut": True}
        loop = self.chatLoop([long, use(act("list_files")), long, say("Done.")])
        self.assertEqual(loop.askAgent("Work."), "Done.")
        self.assertTrue(loop.agent.seen[3]["tools"])

    # The last step of a request has no tools, so the model has nothing to do but to answer.
    def testAStuckModelMustAnswerAtTheEnd(self):
        same = [use(dict(act("list_files"), id=f"a{number}")) for number in range(8)]
        loop = self.chatLoop([*same, say("What I found.")])
        self.assertEqual(loop.askAgent("Work."), "What I found.")
        self.assertEqual(loop.agent.seen[-1]["tools"], [])

    def testTheLastStepOfARequestHasNoTools(self):
        loop = self.chatLoop([use(act("list_files")), use(act("find_files", pattern="a*")), say("The answer.")])
        with mock.patch.object(agent_conversation, "currentSetting", return_value=3):
            self.assertEqual(loop.askAgent("Work."), "The answer.")
        self.assertEqual(loop.agent.seen[2]["tools"], [])
        self.assertTrue(loop.agent.seen[1]["tools"])

    def testACallThatRunsResetsTheCountOfRepeatedCalls(self):
        same = [use(dict(act("list_files"), id=f"a{number}")) for number in range(4)]
        fresh = [use(dict(act("find_files", pattern=f"{number}*"), id=f"b{number}")) for number in range(6)]
        loop = self.chatLoop([*same, *fresh, say("Done")])
        self.assertEqual(loop.askAgent("Work."), "Done")

    def testThreeCallsThatCannotBeReadAreToldToTheLeaderAndTheUser(self):
        swarm = Swarm("Bees")
        leader = self.chatLoop([say("Report")])
        worker = self.chatLoop([use({"id": f"c{number}", "name": "unknown", "arguments": {}, "problem": "this tool call is not valid JSON."}) for number in range(3)] + [say("Done")])
        swarm.addAgent("Leader", leader, "boss", "lead")
        swarm.addAgent("Worker", worker, "worker", "work")
        self.assertEqual(swarm.run(), "Report")
        self.assertEqual(swarm.getStatus("Worker"), "done")
        self.assertTrue(any("tool calls in a row that SwarmUP could not read" in entry for entry in leader.inbox))
        self.assertTrue(any("could not read" in said for said in worker.said))

    def testTheTextOfAModelThatWritesIsGivenToTheLoopWhileItWrites(self):
        class Writing(FakeChat):
            streams = True

            def converse(self, system, messages, tools, onText=None):
                for piece in ("Bees ", "make ", "honey."):
                    onText(piece)
                return super().converse(system, messages, tools)
        loop = self.chatLoop([])
        loop.agent = Writing([say("Bees make honey.")], loop)
        seen = []
        loop.onText = lambda text, done: seen.append((text, done))
        self.assertEqual(loop.askAgent("Work."), "Bees make honey.")
        self.assertEqual(seen[0], ("Bees ", False))
        self.assertEqual(seen[-1], ("Bees make honey.", True))

    def testTheSameCallMadeAgainAndAgainIsNotRunAThirdTime(self):
        loop = self.chatLoop([use(act("list_files"))] * 3 + [say("Done")])
        self.assertEqual(loop.askAgent("Work."), "Done")
        results = [message for message in loop.agent.seen[-1]["messages"] if message["role"] == "tool"]
        self.assertEqual([message["error"] for message in results], [False, False, True])
        self.assertIn("you already made this same call 2 times in this request", results[-1]["content"])

    def testAStoppedSwarmStopsTheConversation(self):
        loop = self.chatLoop([use(act("list_files"))])
        loop.team = types.SimpleNamespace(shouldStop=lambda name: True)
        with self.assertRaises(SwarmStopped):
            loop.askAgent("Work.")

    def testTheLeaderThatBuildsOnlyLooksAndChecksGoWithoutTools(self):
        loop = self.chatLoop([say("A swarm"), say("OK")])
        self.assertEqual(loop.askAgent("Build.", own=False, tools=True), "A swarm")
        self.assertIn(prompts.LOOK_ONLY_PROMPT, loop.agent.seen[0]["system"])
        self.assertNotIn("write_file", loop.agent.seen[0]["tools"])
        self.assertIn("read_file", loop.agent.seen[0]["tools"])
        self.assertIsNone(loop.conversation)
        self.assertEqual(loop.askAgent("Check", tools=False), "OK")
        self.assertEqual((loop.agent.seen[1]["system"], loop.agent.seen[1]["tools"]), ("", []))

    def testAConversationGoesOnAfterTheProgramStopped(self):
        loop = self.chatLoop([use(act("list_files"), act("find_files", 2, pattern="*.md"))])
        loop.name, loop.session = "Writer", WorkSession("swarm1", "run")
        conversation = Conversation(loop)
        conversation.system = "system"
        conversation.messages = [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "", "calls": [act("list_files")], "raw": None}]
        conversation.save()
        loop.resumed = True
        loaded = Conversation.load(loop)
        self.assertEqual(loaded.messages[-1], {"role": "tool", "id": "call1", "name": "files__list_files", "content": "Not done: the program stopped before it ran.", "error": True})

    def testALongConversationDropsOldResultsExceptForClaude(self):
        loop = self.chatLoop([])
        conversation = Conversation(loop)
        conversation.messages = [{"role": "tool", "id": str(number), "name": "files__read_file", "content": "x" * 100} for number in range(20)]
        with mock.patch.object(agent_conversation, "CONTEXT_CHARS", 1000):
            conversation.shorten(types.SimpleNamespace(canShorten=False))
            self.assertEqual(conversation.messages[0]["content"], "x" * 100)
            conversation.shorten(types.SimpleNamespace(canShorten=True))
        self.assertEqual([message["content"] == prompts.OLD_RESULT for message in conversation.messages], [True] * 8 + [False] * 12)

    def testTheWorkerDoesTheWorkAndItIsPutBackIfNotApproved(self):
        replies = [use(act("write_file", path="sorted/bees.md", content="Bees")), say("I created sorted/bees.md.")]
        loop = self.chatLoop(replies, kind=lambda agent: WorkerLoop(agent, "sort my notes"))
        self.assertEqual(loop.run(), "I created sorted/bees.md.")
        self.assertTrue((self.work / "sorted" / "bees.md").exists())
        shutil.rmtree(self.work / "sorted")
        loop = self.chatLoop(list(replies), kind=lambda agent: WorkerLoop(agent, "sort my notes"))
        loop.askUser = lambda question: "no"
        self.assertIsNone(loop.run())
        self.assertFalse((self.work / "sorted").exists())
        self.assertIn("The work was not approved, so every file it changed is back to how it was.", loop.said)


class SwarmTests(ConversationTestCase):
    def testAgentsWriteToEachOtherAndToTheLeaderAndReadResults(self):
        swarm = Swarm("Bees")
        events = []
        swarm.addListener(events.append)
        leader = self.chatLoop([use(act("read_result", agent="writer")), say("Report")])
        writer = self.chatLoop([use(act("send_message", to="leader", text="The text is short.")), say("A text")])
        checker = self.chatLoop([use(act("read_team"), act("send_message", 2, to="Nobody", text="hi")), say("Checked")])
        swarm.addAgent("Leader", leader, "boss", "lead")
        swarm.addAgent("Writer", writer, "writer", "write")
        swarm.addAgent("Checker", checker, "checker", "check", waitsFor=["Writer"])
        self.assertEqual(swarm.run(), "Report")
        self.assertIn({"role": "tool", "id": "call1", "name": "team__read_result", "content": "The result of Writer:\nA text", "error": False}, leader.agent.seen[1]["messages"])
        self.assertIn("[Message from Writer, older: a newer message from Writer follows, and where they differ the newer one counts] The text is short.",
                      leader.agent.seen[0]["messages"][0]["content"])
        status = checker.agent.seen[1]["messages"][-2]["content"]
        self.assertIn("- Writer: the writer, done. Task: write Its result is ready (team__read_result).", status)
        self.assertIn("There is no agent called Nobody.", checker.agent.seen[1]["messages"][-1]["content"])
        self.assertIn({"kind": "message", "sender": "Writer", "receiver": "Leader", "direct": True}, [{key: event.get(key) for key in ("kind", "sender", "receiver", "direct")} for event in events])
        self.assertTrue(any(event["kind"] == "activity" and event["agent"] == "Checker" for event in events))
        self.assertEqual(swarm.getInfo("Writer")["activity"][0]["text"], 'team__send_message("to": "leader", "text": "The text is short.")')

    # An agent once sent the same message nine times, once to each agent: all reaches every agent that can still read it.
    def testAMessageToAllReachesEveryAgentAtWork(self):
        swarm = Swarm("Bees")
        for name in ("Leader", "Architect", "Coder", "Tester"):
            swarm.addAgent(name, self.chatLoop([]), "role", "task")
        swarm.setStatus("Tester", "done")
        self.assertEqual(swarm.relay("Architect", "all", "The contract changed."), "Sent to Leader, Coder. They read it with their next step. Tester finished, so they cannot read it.")
        self.assertEqual([swarm.getMember(name)["agent"].inbox for name in ("Leader", "Coder", "Tester")], [["Architect: The contract changed."]] * 2 + [[]])
        swarm.relay("Architect", "Coder", "Version 2 of the contract.")
        conversation = Conversation(swarm.getMember("Coder")["agent"])
        self.assertEqual(conversation.news(), "[Message from Architect, older: a newer message from Architect follows, and where they differ the newer one counts] "
                         "The contract changed.\n[Message from Architect] Version 2 of the contract.")

    def testWhatAnAgentThatDidNotFinishChangedIsPutBack(self):
        swarm = Swarm("Bees")
        leader = self.chatLoop([say("Report")])
        worker = self.chatLoop([use(act("write_file", path="half.txt", content="half")), say("")], kind=lambda agent: WorkerLoop(agent, "half"))
        worker.askUser = lambda question: "no"
        swarm.addAgent("Leader", leader, "boss", "lead")
        swarm.addAgent("Worker", worker, "worker", "work")
        swarm.reviewer = None
        with mock.patch.object(WorkerLoop, "run", lambda self: self.askAgent("Work.") or None):
            swarm.run()
        self.assertEqual(swarm.removed[0]["status"], "failed")
        self.assertFalse((self.work / "half.txt").exists())


class FakeBlock(types.SimpleNamespace):
    def model_dump(self, **options):
        return dict(vars(self))


class ClientTests(unittest.TestCase):
    def testClaudeGetsToolResultsAndNewsInOneMessage(self):
        messages = [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "Let me look.", "calls": [call("list_files")], "raw": None},
                    {"role": "tool", "id": "call1", "name": "list_files", "content": "- a.md", "error": True}, {"role": "user", "content": "[Message from the user] Hi"},
                    {"role": "assistant", "content": "", "calls": [], "raw": {"claude": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Done"}]}}]
        self.assertEqual(claudeMessages(messages), [
            {"role": "user", "content": [{"type": "text", "text": "Work."}]},
            {"role": "assistant", "content": [{"type": "text", "text": "Let me look."}, {"type": "tool_use", "id": "call1", "name": "list_files", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call1", "content": "- a.md", "is_error": True}, {"type": "text", "text": "[Message from the user] Hi"}]},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": "Done"}]}])

    def testOpenAiAndLocalModelsGetTheirOwnForm(self):
        messages = [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "", "calls": [call("read_file", path="a.md")], "raw": None},
                    {"role": "tool", "id": "call1", "name": "read_file", "content": "text"}, {"role": "user", "content": "News"}]
        self.assertEqual(openAiMessages("S", messages)[1:3], [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.md"}'}}]}])
        self.assertEqual(openAiMessages("S", messages)[3], {"role": "tool", "tool_call_id": "call1", "content": "text"})
        native = localMessages("S", messages, [], True)
        self.assertEqual(native[2]["tool_calls"][0]["function"], {"name": "read_file", "arguments": {"path": "a.md"}})
        self.assertEqual(native[3], {"role": "tool", "name": "read_file", "tool_call_id": "call1", "content": "text"})
        written = localMessages("S", messages, [{"name": "read_file"}], False)
        self.assertIn("YOUR TOOLS", written[0]["content"])
        self.assertEqual(written[2]["content"], '<tool_call>{"name": "read_file", "arguments": {"path": "a.md"}}</tool_call>')
        self.assertEqual(written[3], {"role": "user", "content": "[Result of read_file]\ntext\n\nNews"})
        # A request without tools tells nothing about tools: told how to call tools of an empty list, a small model wrote a call and gave no answer.
        plain = localMessages("S", [{"role": "user", "content": "Check this."}], [], False)
        self.assertEqual(plain, [{"role": "system", "content": "S"}, {"role": "user", "content": "Check this."}])
        self.assertEqual(localMessages("", [{"role": "user", "content": "Check this."}, {"role": "user", "content": "Now."}], [], False), [{"role": "user", "content": "Check this.\n\nNow."}])

    def testTheCallsALocalModelWritesAreRead(self):
        calls, text = readToolCalls('I look.\n<tool_call>\n{"name": "list_files", "arguments": {}}\n</tool_call>')
        self.assertEqual(([(item["name"], item["arguments"]) for item in calls], text), ([("list_files", {})], "I look."))
        calls, text = readToolCalls('[{"name": "read_file", "parameters": "{\\"path\\": \\"a\\"}"}]')
        self.assertEqual(([(item["name"], item["arguments"]) for item in calls], text), ([("read_file", {"path": "a"})], ""))
        self.assertIn("this tool call is not valid JSON (", readToolCalls('<tool_call>{"name": oops</tool_call>')[0][0]["problem"])
        self.assertEqual(readToolCalls('{"answer": 42}'), ([], '{"answer": 42}'))
        self.assertEqual(readToolCalls(""), ([], ""))

    def testAModelThatTakesOneCallInEachAnswerGetsThemOneAfterTheOther(self):
        messages = [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "I look.", "calls": [call("a", 1), call("b", 2)], "raw": None},
                    {"role": "tool", "id": "call1", "name": "a", "content": "A"}, {"role": "tool", "id": "call2", "name": "b", "content": "B"}]
        chat = localMessages("S", messages, [], True)
        self.assertEqual([(item["role"], [c["function"]["name"] for c in item.get("tool_calls", [])], item["content"]) for item in chat[1:]],
                         [("user", [], "Work."), ("assistant", ["a"], "I look."), ("tool", [], "A"), ("assistant", ["b"], ""), ("tool", [], "B")])

    def testCallsWrittenOneAfterTheOtherAreAllRead(self):
        text = '{"name": "files__read_file", "parameters": {"path": "a"}}; {"name": "team__send_message", "parameters": {"to": "Writer", "text": "hi"}}'
        calls, rest = readToolCalls(text, [{"name": "files__read_file"}, {"name": "team__send_message"}])
        self.assertEqual([(call["name"], call["arguments"]) for call in calls], [("files__read_file", {"path": "a"}), ("team__send_message", {"to": "Writer", "text": "hi"})])
        self.assertEqual(rest, "")
        calls, rest = readToolCalls('{"name": "x"}; not json', [{"name": "x"}])
        self.assertEqual(([call["name"] for call in calls], rest), (["x"], "not json"))
        self.assertEqual(readToolCalls('{"name": "y"}; not json', [{"name": "x"}]), ([], '{"name": "y"}; not json'))

    TOOLS = [{"name": "files__read_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"}}}},
             {"name": "files__write_file", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}}]
    GOOD = '{"name": "files__read_file", "arguments": {"path": "a.md"}}'

    def read(self, text, tools=TOOLS):
        calls, rest = readToolCalls(text, tools)
        return [(item["name"], item["arguments"]) for item in calls if not item.get("problem")], [item["problem"] for item in calls if item.get("problem")], rest

    # Each family of models learned its own way to write a call, and a small model gets the JSON almost right: the call it meant is the call that is read.
    def testACallIsReadInEveryFormTheModelsWriteIt(self):
        good = self.GOOD
        forms = [f"<tool_call>{good}</tool_call>", f"<tool_call>{good}", f"<tool_call>\n```json\n{good}\n```\n</tool_call>", f"<tool_call>{good}}}</tool_call>",
                 '<tool_call>{"name": "files__read_file", "arguments": {"path": "a.md"}</tool_call>', "<tool_call>{'name': 'files__read_file', 'arguments': {'path': 'a.md'}}</tool_call>",
                 '<tool_call>{"name": "files__read_file", "arguments": {"path": "a.md",},}</tool_call>', '<tool_call>{"name": "files__read_file", "arguments": "{\\"path\\": \\"a.md\\"}"}</tool_call>',
                 '<tool_call>{"name": "files__read_file", "path": "a.md"}</tool_call>', '<tool_call>{"name": "files__read_file", "args": {"path": "a.md"}}</tool_call>',
                 '<tool_call>{"tool": "files__read_file", "input": {"path": "a.md"}}</tool_call>', '<tool_call>{"function": "files__read_file", "parameters": {"path": "a.md"}}</tool_call>',
                 '<tool_call>{"type": "function", "function": {"name": "files__read_file", "arguments": "{\\"path\\": \\"a.md\\"}"}}</tool_call>',
                 '<tool_call>{"files__read_file": {"path": "a.md"}}</tool_call>', '<tool_call>files__read_file\n{"path": "a.md"}</tool_call>', '<tool_call>files__read_file(path="a.md")</tool_call>',
                 '<tool_call>{“name”: “files__read_file”, “arguments”: {“path”: “a.md”}}</tool_call>', f"<tool_calls>[{good}]</tool_calls>", f"<function_call>{good}</function_call>",
                 f"<TOOL_CALL>{good}</TOOL_CALL>", f"<|tool_call|>{good}<|/tool_call|>", f"[TOOL_CALLS] [{good}]", '<function=files__read_file>{"path": "a.md"}</function>',
                 '<function_calls>\n<invoke name="files__read_file">\n<parameter name="path">a.md</parameter>\n</invoke>\n</function_calls>', good, f"```json\n{good}\n```", f"```{good}```",
                 '{"tool_calls": [' + good + "]}", 'files__read_file(path="a.md")', '[files__read_file(path="a.md")]', '```tool_code\nprint(files__read_file(path="a.md"))\n```',
                 'files__read_file{"path": "a.md"}', f"<tool_call><tool_call>{good}</tool_call></tool_call>", f"{good}</tool_call>"]
        for form in forms:
            self.assertEqual(self.read(form), ([("files__read_file", {"path": "a.md"})], [], ""), form)
        for form in (f"<tool_call>[{good}, {good}]</tool_call>", f"<tool_call>{good}\n{good}</tool_call>", f"<tool_call>{good}</tool_call>\n<tool_call>{good}</tool_call>", f"<tool_call>{good}<tool_call>{good}",
                     f"[{good}, {good}]", f"{good}; {good}"):
            self.assertEqual(self.read(form), ([("files__read_file", {"path": "a.md"})] * 2, [], ""), form)

    # Each family writes its calls in the markup it learned (call_formats.py): Qwen3.5, Qwen3-Coder and Nemotron with XML parameters, GLM with
    # arg_key, Gemma 4 with its own grammar, gpt-oss in its channels, Kimi and DeepSeek with their special tokens, Mistral with [ARGS], Phi-4-mini
    # with functools, Llama with its python tag. The words around them are the answer, without the markup.
    def testACallIsReadInTheMarkupOfEachFamily(self):
        forms = {"qwen3.5": "<tool_call>\n<function=files__read_file>\n<parameter=path>\na.md\n</parameter>\n</function>\n</tool_call>",
                 "qwen3": "<function=files__read_file>\n<parameter=path>\na.md\n</parameter>\n</function>", "function name": '<function name="files__read_file"><parameter name="path">a.md</parameter></function>',
                 "seed": "<seed:tool_call>\n<function=files__read_file>\n<parameter=path>a.md</parameter>\n</function>\n</seed:tool_call>",
                 "glm": "<tool_call>files__read_file\n<arg_key>path</arg_key>\n<arg_value>a.md</arg_value>\n</tool_call>", "gemma 4": '<|tool_call>call:files__read_file{path:<|"|>a.md<|"|>}<tool_call|>',
                 "functiongemma": "<start_function_call>call:files__read_file{path:<escape>a.md<escape>}<end_function_call>",
                 "gpt-oss": '<|channel|>analysis<|message|>I need it.<|end|><|start|>assistant<|channel|>commentary to=functions.files__read_file <|constrain|>json<|message|>{"path":"a.md"}<|call|>',
                 "gpt-oss to first": '<|start|>assistant to=functions.files__read_file<|channel|>commentary json<|message|>{"path":"a.md"}<|call|>',
                 "kimi": '<|tool_calls_section_begin|><|tool_call_begin|>functions.files__read_file:0<|tool_call_argument_begin|>{"path": "a.md"}<|tool_call_end|><|tool_calls_section_end|>',
                 "deepseek v3": '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>files__read_file\n```json\n{"path": "a.md"}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
                 "deepseek v3.1": '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>files__read_file<｜tool▁sep｜>{"path": "a.md"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
                 "deepseek dsml": '<｜DSML｜function_calls>\n<｜DSML｜invoke name="files__read_file">\n<｜DSML｜parameter name="path" string="true">a.md</｜DSML｜parameter>\n</｜DSML｜invoke>\n</｜DSML｜function_calls>',
                 "minimax": '<minimax:tool_call>\n<invoke name="files__read_file">\n<parameter name="path">a.md</parameter>\n</invoke>\n</minimax:tool_call>',
                 "mistral": '[TOOL_CALLS]files__read_file[ARGS]{"path": "a.md"}', "mistral id": '[TOOL_CALLS]files__read_file[CALL_ID]a1b2c3d4e[ARGS]{"path": "a.md"}',
                 "phi-4-mini": 'functools[{"name": "files__read_file", "arguments": {"path": "a.md"}}]', "llama": '<|python_tag|>{"name": "files__read_file", "parameters": {"path": "a.md"}}<|eom_id|>',
                 "named tags": '<tool_call><name>files__read_file</name><arguments>{"path": "a.md"}</arguments></tool_call>', "functionary": '>>>files__read_file\n{"path": "a.md"}',
                 "chatglm": 'files__read_file\n{"path": "a.md"}', "kimi without its tokens": 'functions.files__read_file:0 {"path": "a.md"}',
                 "gemma without its tokens": "call:files__read_file{path:a.md}"}
        for family, form in forms.items():
            self.assertEqual(self.read(form), ([("files__read_file", {"path": "a.md"})], [], ""), family)
        # Without its special tokens, gpt-oss runs its channels together: the call is still read.
        self.assertEqual(self.read('analysisI need it.assistantcommentary to=functions.files__read_file json{"path":"a.md"}')[:2], ([("files__read_file", {"path": "a.md"})], []))
        two = [("files__read_file", {"path": "a.md", "start_line": 3}), ("files__write_file", {"path": "b.md", "content": "x"})]
        many = {"qwen3.5": "<tool_call>\n<function=files__read_file>\n<parameter=path>\na.md\n</parameter>\n<parameter=start_line>\n3\n</parameter>\n</function>\n</tool_call>\n"
                           "<tool_call>\n<function=files__write_file>\n<parameter=path>\nb.md\n</parameter>\n<parameter=content>\nx\n</parameter>\n</function>\n</tool_call>",
                "glm": "<tool_call>files__read_file<arg_key>path</arg_key><arg_value>a.md</arg_value><arg_key>start_line</arg_key><arg_value>3</arg_value></tool_call>"
                       "<tool_call>files__write_file<arg_key>path</arg_key><arg_value>b.md</arg_value><arg_key>content</arg_key><arg_value>x</arg_value></tool_call>",
                "gemma 4": '<|tool_call>call:files__read_file{path:<|"|>a.md<|"|>,start_line:3}<tool_call|><|tool_call>call:files__write_file{path:<|"|>b.md<|"|>,content:<|"|>x<|"|>}<tool_call|>',
                "mistral": '[TOOL_CALLS]files__read_file[ARGS]{"path": "a.md", "start_line": 3}[TOOL_CALLS]files__write_file[ARGS]{"path": "b.md", "content": "x"}',
                "olmo": '<function_calls>\nfiles__read_file(path="a.md", start_line=3)\nfiles__write_file(path="b.md", content="x")\n</function_calls>',
                "mistral without its tokens": 'files__read_file{"path": "a.md", "start_line": 3}files__write_file{"path": "b.md", "content": "x"}'}
        for family, form in many.items():
            self.assertEqual(self.read(form), (two, [], ""), family)
        self.assertEqual(self.read("I read it first.\n<function=files__read_file>\n<parameter=path>\na.md\n</parameter>\n</function>"), ([("files__read_file", {"path": "a.md"})], [], "I read it first."))
        # A tag named after the tool, with JSON or a tag for each argument in it (Gemma 3 4B, real runs). A tag that holds nothing to read is words.
        for form in ('<files__read_file>{"path": "a.md"}</files__read_file>', '[Message from Helper]\n<files__read_file>{"path": "a.md"}<end_of_turn>',
                     "<files__read_file><path>a.md</path></files__read_file>", '<read_file>{"name": "files__read_file", "arguments": {"path": "a.md"}}</read_file>'):
            self.assertEqual(self.read(form)[:2], ([("files__read_file", {"path": "a.md"})], []), form)
        self.assertEqual(readToolCalls("I used <files__read_file> to read it.", self.TOOLS), ([], "I used <files__read_file> to read it."))

    # In XML parameters a text is written as it is: quotes, backslashes and even the closing tag of a parameter followed by more words stay in it.
    # A number is read as the schema says, and a parameter whose closing tag was forgotten ends with the call.
    def testATextInXmlParametersArrivesExactlyAsItWasWritten(self):
        code = 'def f(x):\n    return "a\\b" + \'</parameter> is text\'\n'
        form = f"<tool_call>\n<function=files__write_file>\n<parameter=path>\na.py\n</parameter>\n<parameter=content>\n{code}\n</parameter>\n</function>\n</tool_call>"
        self.assertEqual(self.read(form), ([("files__write_file", {"path": "a.py", "content": code})], [], ""))
        self.assertEqual(self.read("<tool_call>\n<function=files__read_file>\n<parameter=path>\na.md\n<parameter=start_line>\n3\n</function>")[0], [("files__read_file", {"path": "a.md", "start_line": 3})])
        self.assertEqual(self.read("<function=files__read_file>\n<parameter=path>\n12\n</parameter>\n</function>")[0], [("files__read_file", {"path": "12"})])
        # Gemma 3 4B wrote its calls so in a real run: values without their closing tags, each part on its own line.
        sloppy = "<tool_call>\n<function=files__write_file>\n<parameter=path>b.md\n<parameter=content>\nline one\nline two\n</parameter>\n</function>\n</tool_call>"
        self.assertEqual(self.read(sloppy), ([("files__write_file", {"path": "b.md", "content": "line one\nline two"})], [], ""))
        self.assertEqual(self.read("<tool_call>\n<function=files__read_file>\n<parameter=path>a.md\n<parameter=start_line>2\n</tool_call>")[0], [("files__read_file", {"path": "a.md", "start_line": 2})])
        self.assertEqual(self.read("```tool_call>" + self.GOOD + "</tool_call>"), ([("files__read_file", {"path": "a.md"})], [], ""))
        cut, rest = readCutCalls("<tool_call>\n<function=files__write_file>\n<parameter=path>\nb.md\n</parameter>\n<parameter=content>\nThe long te", self.TOOLS)
        self.assertEqual(([call["name"] for call in cut], rest), (["files__write_file"], ""))

    # What a model thinks, in the markup of its family, is not what it asks for, and the answer leaves it out.
    def testACallInTheThinkingOfAnyFamilyIsNoCall(self):
        call = '<tool_call>{"name": "files__read_file", "arguments": {"path": "x.md"}}</tool_call>'
        for thinking in (f"<think>{call}</think>", f"[THINK]{call}[/THINK]", f"<|channel>thought\n{call}<channel|>", f"<seed:think>{call}</seed:think>",
                         '<|channel|>analysis<|message|>to=functions.files__read_file {"path": "x.md"}<|end|>'):
            self.assertEqual(self.read(f"{thinking}{self.GOOD}")[0], [("files__read_file", {"path": "a.md"})], thinking)
            self.assertEqual(answerText(f"{thinking}The answer."), "The answer.", thinking)
        self.assertEqual(answerText("<|channel|>analysis<|message|>Hmm.<|end|><|start|>assistant<|channel|>final<|message|>The answer.<|return|>"), "The answer.")
        self.assertEqual(answerText("An answer, as it was. "), "An answer, as it was. ")
        for prose in ("Send it to=functions, the old way.", "Call me at call:{maybe}", "I will use files__read_file later.", "Write <function> tags."):
            self.assertEqual(readToolCalls(prose, self.TOOLS), ([], prose), prose)

    # A model that writes its calls in its text is told one form of a call, with one of its own tools and no real value, and each of its tools with its
    # arguments. The example is a call that SwarmUP reads, and no other tool is named. A second form for long texts was dropped: Gemma 3 4B wrote every
    # call in it, without closing it (real runs).
    def testAModelThatWritesItsCallsIsToldTheFormWithItsOwnTools(self):
        tools = [{"name": "team__send_message", "description": "Send a message.", "parameters": {"type": "object", "properties": {
                    "to": {"type": "string", "description": "Who reads it."}, "text": {"type": "string"}}, "required": ["to", "text"]}},
                 {"name": "files__write_file", "description": "Write a file.", "parameters": {"type": "object", "properties": {
                    "path": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["path", "content"]}},
                 {"name": "team__read_team", "description": "See the team.", "parameters": {"type": "object", "properties": {}}}]
        prompt = textToolsPrompt(tools)
        example = '<tool_call>{"name": "team__send_message", "arguments": {"to": "...", "text": "..."}}</tool_call>'
        self.assertIn(example, prompt)
        self.assertIn("team__send_message: Send a message.\n  - to* (text): Who reads it.\n  - text* (text)", prompt)
        self.assertIn("  - append (true or false)", prompt)
        self.assertIn("team__read_team: See the team. It takes no argument.", prompt)
        self.assertNotIn("files__read_file", prompt)
        self.assertNotIn("<function=", prompt)
        self.assertEqual([(call["name"], call["arguments"]) for call in readToolCalls(example, tools)[0]], [("team__send_message", {"to": "...", "text": "..."})])
        self.assertIn('<tool_call>{"name": "team__read_team", "arguments": {}}</tool_call>', textToolsPrompt(tools[2:]))
        self.assertEqual(textToolsPrompt([]), "")

    def testACallAmongTheWordsOfAnAnswerIsReadAndTheWordsStay(self):
        good = self.GOOD
        self.assertEqual(self.read(f"I will read the file.\n{good}")[2], "I will read the file.")
        self.assertEqual(self.read(f"I will read the file.\n```json\n{good}\n```\nThen I go on."), ([("files__read_file", {"path": "a.md"})], [], "I will read the file.\n\nThen I go on."))
        self.assertEqual(self.read('Thought: I need the file.\nAction: files__read_file\nAction Input: {"path": "a.md"}'), ([("files__read_file", {"path": "a.md"})], [], "Thought: I need the file."))
        self.assertEqual(self.read(f"I look.\n<tool_call>{good}</tool_call>\nThen I go on.")[2], "I look.\n\nThen I go on.")

    # A text of an argument is the agent's work: it may hold the tags of a call, quotes that are not escaped, or what looks like broken JSON.
    def testTheTextsOfACallArriveAsTheModelWroteThem(self):
        content = "write <tool_call> like </tool_call> this, {x: true, } and [1, 2,]"
        calls = self.read('<tool_call>{"name": "files__write_file", "arguments": {"path": "a.md", "content": "' + content + '"}}</tool_call>')
        self.assertEqual(calls, ([("files__write_file", {"path": "a.md", "content": content})], [], ""))
        calls = self.read('<tool_call>{"name": "files__write_file", "arguments": {"path": "a.py", "content": "print("it is true")\\n"}}}</tool_call>')
        self.assertEqual(calls[0], [("files__write_file", {"path": "a.py", "content": 'print("it is true")\n'})])
        calls = self.read("<tool_call>{'name': 'files__write_file', 'arguments': {'path': 'a.md', 'content': 'it is true, null and false'}}</tool_call>")
        self.assertEqual(calls[0][0][1]["content"], "it is true, null and false")
        invoked = self.read('<invoke name="files__read_file"><parameter name="path">12</parameter><parameter name="start_line">3</parameter></invoke>')
        self.assertEqual(invoked[0], [("files__read_file", {"path": "12", "start_line": 3})])

    def testACallThatCannotBeReadSaysWhatToWriteInstead(self):
        good, bad, rest = self.read('<tool_call>{"name": "files__read_file", "arguments": "a.md"}</tool_call>')
        self.assertEqual((good, rest), ([], ""))
        self.assertIn('the arguments of files__read_file must be an object that names each of them, like {"path": "..."}, not a text', bad[0])
        self.assertIn("does not name a tool", self.read('<tool_call>{"path": "a.md"}</tool_call>')[1][0])
        self.assertIn("does not name a tool", self.read("<tool_call></tool_call>")[1][0])
        self.assertIn("does not name a tool", self.read('<tool_call>{"name": 12, "arguments": {}}</tool_call>')[1][0])
        calls, rest = readToolCalls('<tool_call>{"name": "files__write_file", "arguments": {"path": "a.md", "content": "it ends he</tool_call>', self.TOOLS)
        self.assertEqual((calls[0]["name"], calls[0]["arguments"]), ("files__write_file", {}))
        self.assertIn("not valid JSON", calls[0]["problem"])
        # A model that writes nothing but calls nobody can read is told about the first ones, not about hundreds.
        self.assertEqual(len(readToolCalls("<tool_call>{" * 500, self.TOOLS)[0]), BAD_LIMIT)
        self.assertEqual(readToolCalls("<tool_call>" * 500, self.TOOLS)[0][1:], [])

    def testWhatIsNotACallStaysInTheAnswer(self):
        answers = ['{"name": "John", "arguments": {"age": 3}}', '{"verdict": "good", "name": "x"}', 'I ran:\nfiles__read_file(path="a.md")\nand it worked.', "The answer is {4}.",
                   f"<think>I could write <tool_call>{self.GOOD}</tool_call></think>The answer is 4.", "", "[1, 2, 3]", "```python\nprint(1)\n```"]
        for answer in answers:
            self.assertEqual(readToolCalls(answer, self.TOOLS), ([], answer), answer)
        # A model that has no tools now answers in JSON when it is asked to: only a call written with its tags is a call.
        self.assertEqual(readToolCalls(self.GOOD, []), ([], self.GOOD))
        self.assertEqual(readToolCalls('{"name": "Coder", "task": "author"}', []), ([], '{"name": "Coder", "task": "author"}'))
        self.assertEqual([call["name"] for call in readToolCalls(f"<tool_call>{self.GOOD}</tool_call>", [])[0]], ["files__read_file"])
        self.assertEqual(readToolCalls(None, self.TOOLS), ([], ""))

    def testACallThatWasBeingWrittenWhenTheTokensEndedIsTheCallTheModelMeant(self):
        calls, rest = readCutCalls('I write.\n<tool_call>{"name": "files__write_file", "arguments": {"path": "a", "content": "abc', self.TOOLS)
        self.assertEqual(([(call["name"], call.get("problem")) for call in calls], rest), ([("files__write_file", None)], ""))
        self.assertEqual(readCutCalls("The answer starts here and", self.TOOLS), ([], "The answer starts here and"))

    # Deep or huge texts are read in a time that grows with their length, and never end the stack of Python.
    def testATextOfAnySizeIsReadWithoutHanging(self):
        started = time.monotonic()
        for text in ("<tool_call>" + "[" * 100000, "{\n" * 50000, '<invoke name="a">' + '<parameter name="b">' * 30000, "files__read_file {\n" * 20000, "<tool_call>" + '{"a":' * 50000,
                     "<tool_call>" + self.GOOD[:-2] + ', "content": "' + "x" * 1000000 + '"}}</tool_call>'):
            readToolCalls(text, self.TOOLS)
            readCutCalls(text, self.TOOLS)
        self.assertLess(time.monotonic() - started, 20)

    def testTheCallsOfAnApiAndOfEveryAdapterAreMadeWhole(self):
        self.assertEqual(apiCall("c1", "t", '{"a": 1,}'), {"id": "c1", "name": "t", "arguments": {"a": 1}})
        self.assertEqual([apiCall("c1", "t", raw)["arguments"] for raw in ({"a": 1}, None, "", "null", " ")], [{"a": 1}, {}, {}, {}, {}])
        self.assertIn("not valid JSON", apiCall("c1", "t", '{"a": ')["problem"])
        self.assertEqual((apiCall("c1", "t", "[1]")["loose"], "must be an object that names each of them" in apiCall("c1", "t", "[1]")["problem"]), ([1], True))
        calls = tidyCalls([{"name": "t", "arguments": None}, {"id": 5, "name": " t ", "arguments": '{"a": 1}'}, {"id": "c3", "name": None}, {"id": "c4", "name": "t", "arguments": [1]}, "junk", None])
        self.assertEqual([(call["name"], call["arguments"], bool(call.get("problem"))) for call in calls], [("t", {}, False), ("t", {"a": 1}, False), ("unknown", {}, True), ("t", {}, True)])
        self.assertTrue(all(isinstance(call["id"], str) and call["id"] for call in calls))
        self.assertEqual((tidyCalls(None), tidyCalls({"name": "t"}), tidyCalls("calls")), ([], [], []))

    def testAnApiThatAnswersOddlyIsReadOrToldInWords(self):
        class ApiError(Exception):
            pass
        def written(arguments):
            return types.SimpleNamespace(id="c1", function=types.SimpleNamespace(name="read_file", arguments=arguments), model_dump=lambda **options: {})
        message = types.SimpleNamespace(content=None, refusal=None, tool_calls=[written({"path": "a"}), written('{"path": "a",}'), written("[1]"), written("{oops")])
        replies = [types.SimpleNamespace(choices=[types.SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None), types.SimpleNamespace(choices=[], usage=None)]
        model = ApiModel("gemini", "gemini-x", "key")
        model.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=lambda **options: replies.pop(0))))
        model.connect = lambda: types.SimpleNamespace(APIError=ApiError)
        calls = model.converse("S", [{"role": "user", "content": "Work."}], [])["calls"]
        self.assertEqual([call["arguments"] for call in calls], [{"path": "a"}, {"path": "a"}, {}, {}])
        self.assertEqual([bool(call.get("problem")) for call in calls], [False, False, True, True])
        with self.assertRaisesRegex(ModelError, "gave no answer"):
            model.converse("S", [{"role": "user", "content": "Work."}], [])

    def testClaudeIsAskedWithItsToolsAndItsCache(self):
        message = types.SimpleNamespace(content=[FakeBlock(type="text", text="I read."), FakeBlock(type="tool_use", id="t1", name="read_file", input={"path": "a"})],
                                        stop_reason="tool_use", stop_details=None, usage=types.SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=3, cache_creation_input_tokens=0))
        asked = []
        class Stream:
            def __enter__(self):
                if len(asked) == 1:
                    raise ValueError("bad JSON")
                return types.SimpleNamespace(get_final_message=lambda: message)
            def __exit__(self, *problem):
                return False
        model = ApiModel("claude", "claude-opus-5-5", "key")
        model.client = types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **options: asked.append(options) or Stream()))
        model.connect = lambda: types.SimpleNamespace(APIError=RuntimeError)
        reply = model.converse("System", [{"role": "user", "content": "Work."}], [{"name": "read_file", "description": "Read", "parameters": {"type": "object"}}])
        self.assertEqual(reply, {"text": "I read.", "calls": [{"id": "t1", "name": "read_file", "arguments": {"path": "a"}}],
                                 "raw": {"claude": [{"type": "text", "text": "I read."}, {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}}]}, "cut": False})
        self.assertEqual(len(asked), 2)
        self.assertEqual(asked[1]["tools"], [{"name": "read_file", "description": "Read", "input_schema": {"type": "object"}, "eager_input_streaming": True}])
        self.assertEqual((asked[1]["cache_control"], asked[1]["system"][0]["cache_control"]), ({"type": "ephemeral"}, {"type": "ephemeral"}))
        self.assertEqual(model.usage["calls"], 1)
        self.assertFalse(model.canShorten)

    def testClaudeGivesItsTextWhileItWritesAndAStopEndsIt(self):
        message = types.SimpleNamespace(content=[FakeBlock(type="text", text="Hello bees")], stop_reason="end_turn", stop_details=None,
                                        usage=types.SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0))
        model = ApiModel("claude", "claude-opus-5-5", "key")

        class Stream:
            def __enter__(self):
                return types.SimpleNamespace(text_stream=iter(["Hello ", "bees"]), get_final_message=lambda: message)

            def __exit__(self, *problem):
                return False
        model.client = types.SimpleNamespace(messages=types.SimpleNamespace(stream=lambda **options: Stream()))
        model.connect = lambda: types.SimpleNamespace(APIError=RuntimeError)
        pieces = []
        self.assertEqual(model.converse("System", [{"role": "user", "content": "Hi"}], [], onText=pieces.append)["text"], "Hello bees")
        self.assertEqual(pieces, ["Hello ", "bees"])
        self.assertTrue(model.streams)
        model.connect = lambda: types.SimpleNamespace(APIError=RuntimeError)
        stream = model.client.messages.stream
        model.client.messages.stream = lambda **options: (model.cancel(), stream(**options))[1]
        with self.assertRaisesRegex(Exception, "was stopped while it wrote"):
            model.converse("System", [{"role": "user", "content": "Hi"}], [], onText=pieces.append)

    def testAGptModelCallsItsToolsThroughTheResponsesApi(self):
        output = [FakeBlock(type="reasoning", id="r1", encrypted_content="secret thinking", summary=[]),
                  FakeBlock(type="function_call", call_id="c1", name="files__read_file", arguments='{"path": "a"}')]
        response = types.SimpleNamespace(output=output, status="completed", usage=types.SimpleNamespace(input_tokens=10, output_tokens=5, input_tokens_details=types.SimpleNamespace(cached_tokens=4)))
        asked = []
        model = ApiModel("gpt", "gpt-6-luna", "key")
        model.client = types.SimpleNamespace(responses=types.SimpleNamespace(create=lambda **options: asked.append(options) or response))
        model.connect = lambda: types.SimpleNamespace(APIError=RuntimeError)
        tools = [{"name": "files__read_file", "description": "Read", "parameters": {"type": "object"}}]
        reply = model.converse("System", [{"role": "user", "content": "Work."}], tools)
        self.assertEqual(reply["calls"], [{"id": "c1", "name": "files__read_file", "arguments": {"path": "a"}}])
        self.assertEqual((asked[0]["instructions"], asked[0]["store"], asked[0]["tools"][0]["name"]), ("System", False, "files__read_file"))
        history = [{"role": "user", "content": "Work."}, {"role": "assistant", "content": "", "calls": reply["calls"], "raw": reply["raw"]},
                   {"role": "tool", "id": "c1", "name": "files__read_file", "content": "text"}]
        model.converse("System", history, tools)
        self.assertEqual([item.get("type") for item in asked[1]["input"]], [None, "reasoning", "function_call", "function_call_output"])
        self.assertEqual(asked[1]["input"][-1], {"type": "function_call_output", "call_id": "c1", "output": "text"})
        self.assertEqual((model.usage["calls"], model.usage["input"]), (2, 20))

    def testOpenAiCallsAreReadAndGivenBackAsTheyCame(self):
        item = FakeBlock(id="c1", type="function", function=types.SimpleNamespace(name="read_file", arguments='{"path": "a"}'), extra_content={"google": {"thought_signature": "x"}})
        broken = FakeBlock(id="c2", type="function", function=types.SimpleNamespace(name="list_files", arguments="{oops"))
        response = types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(finish_reason="tool_calls", message=types.SimpleNamespace(
            content=None, refusal=None, tool_calls=[item, broken], reasoning_content="thinking"))])
        asked = []
        model = ApiModel("gemini", "gemini-3-pro", "key")
        model.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=lambda **options: asked.append(options) or response)))
        model.connect = lambda: types.SimpleNamespace(APIError=RuntimeError)
        reply = model.converse("System", [{"role": "user", "content": "Work."}], [{"name": "read_file", "description": "Read", "parameters": {"type": "object"}}])
        self.assertEqual(reply["calls"][0], {"id": "c1", "name": "read_file", "arguments": {"path": "a"}})
        self.assertEqual(reply["calls"][1]["problem"], "its arguments were not valid JSON. Write them again.")
        self.assertEqual(reply["raw"]["openai"]["tool_calls"][0]["extra_content"], {"google": {"thought_signature": "x"}})
        self.assertEqual(reply["raw"]["openai"]["reasoning_content"], "thinking")
        self.assertEqual(asked[0]["tools"][0], {"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object"}}})
        self.assertTrue(model.canShorten)

    # A local model's text is read with its special tokens, which mark the calls of many families ([TOOL_CALLS] of Mistral, the channels of gpt-oss),
    # and the answer has none of them, nor the thinking.
    def testALocalModelIsReadWithItsSpecialTokensAndAnswersWithoutThem(self):
        class Inputs(dict):
            def to(self, device):
                return self
        class Output:
            shape = (1, 7)
            def __getitem__(self, index):
                return self
        decoded = []
        texts = ['[TOOL_CALLS]list_files[ARGS]{}</s>', "<|channel|>analysis<|message|>Think.<|end|><|start|>assistant<|channel|>final<|message|>Done.<|return|>",
                 "<think>Hmm</think>The answer.<|im_end|><|endoftext|>"]
        model = LocalModel("x/y")
        model.model = types.SimpleNamespace(device="cpu", generate=lambda **options: Output())
        model.torch = types.SimpleNamespace(no_grad=contextlib.nullcontext)
        model.tokenizer = types.SimpleNamespace(chat_template="{{ tools }}", all_special_tokens=["</s>", "<|im_end|>", "<|endoftext|>"],
                                                decode=lambda tokens, skip_special_tokens: decoded.append(skip_special_tokens) or texts.pop(0),
                                                apply_chat_template=lambda messages, **options: Inputs(input_ids=types.SimpleNamespace(shape=(1, 4))))
        tools = [{"name": "list_files", "description": "List", "parameters": {"type": "object"}}]
        reply = model.converse("System", [{"role": "user", "content": "Work."}], tools)
        self.assertEqual(([item["name"] for item in reply["calls"]], reply["text"]), (["list_files"], ""))
        self.assertEqual(model.converse("System", [{"role": "user", "content": "Work."}], tools)["text"], "Done.")
        self.assertEqual(model.input("Hi"), "The answer.")
        self.assertEqual(decoded, [False, False, False])

    # A model whose configuration does not name the token that ends its turn went on after it in a real run (Qwen3.5), wrote a turn of the user with
    # the result of a tool, and called again: it is stopped at the tokens of its tokenizer that end a turn, and what it wrote of another turn is not read.
    def testALocalModelStopsAtTheEndOfItsTurn(self):
        class Inputs(dict):
            def to(self, device):
                return self
        class Output:
            shape = (1, 7)
            def __getitem__(self, index):
                return self
        options = []
        model = LocalModel("x/y")
        model.model = types.SimpleNamespace(device="cpu", generation_config=types.SimpleNamespace(eos_token_id=5), generate=lambda **kwargs: options.append(kwargs) or Output())
        model.torch = types.SimpleNamespace(no_grad=contextlib.nullcontext)
        ids = {"<|im_end|>": 7, "<|endoftext|>": 5}
        model.tokenizer = types.SimpleNamespace(chat_template="{{ tools }}", all_special_tokens=list(ids) + ["<|im_start|>"], convert_tokens_to_ids=ids.get,
                                                decode=lambda tokens, skip_special_tokens: '<tool_call>{"name": "list_files", "arguments": {}}</tool_call><|im_end|>\n<|im_start|>user\n'
                                                                                           '<tool_response>made up</tool_response><|im_end|>\n<|im_start|>assistant\n<tool_call>{"name": "list_files", "arguments": {}}</tool_call>',
                                                apply_chat_template=lambda messages, **kwargs: Inputs(input_ids=types.SimpleNamespace(shape=(1, 4))))
        reply = model.converse("System", [{"role": "user", "content": "Work."}], [{"name": "list_files", "description": "List", "parameters": {"type": "object"}}])
        self.assertEqual(([item["name"] for item in reply["calls"]], reply["text"]), (["list_files"], ""))
        self.assertEqual(options[0]["eos_token_id"], [5, 7])

    def testALocalModelUsesTheToolsOfItsTemplateOrWritesThem(self):
        class Inputs(dict):
            def to(self, device):
                return self
        class Output:
            shape = (1, 7)
            def __getitem__(self, index):
                return self
        asked = []
        model = LocalModel("Qwen/Qwen3-8B")
        model.model = types.SimpleNamespace(device="cpu", generate=lambda **options: Output())
        model.torch = types.SimpleNamespace(no_grad=contextlib.nullcontext)
        model.tokenizer = types.SimpleNamespace(chat_template="{% if tools %}...{% endif %}", decode=lambda tokens, skip_special_tokens: '<tool_call>{"name": "list_files", "arguments": {}}</tool_call>',
                                                apply_chat_template=lambda messages, **options: asked.append((messages, options)) or Inputs(input_ids=types.SimpleNamespace(shape=(1, 4))))
        tools = [{"name": "list_files", "description": "List", "parameters": {"type": "object"}}]
        reply = model.converse("System", [{"role": "user", "content": "Work."}], tools)
        self.assertEqual([item["name"] for item in reply["calls"]], ["list_files"])
        self.assertEqual(asked[0][1]["tools"], [{"type": "function", "function": tools[0]}])
        model.tokenizer.chat_template = "{{ messages }}"
        model.converse("System", [{"role": "user", "content": "Work."}], tools)
        self.assertIsNone(asked[1][1]["tools"])
        self.assertIn("YOUR TOOLS", asked[1][0][0]["content"])
        self.assertEqual((model.usage["calls"], model.usage["output"]), (2, 6))


if __name__ == "__main__":
    unittest.main()
