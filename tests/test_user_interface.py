import http.client
import json
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from patching import everywhere
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The modules of SwarmUP are in the folders of src/backend. Their names have hyphens, so they are not packages: each folder goes on the path.
sys.path[:0] = [str(folder) for folder in sorted((Path(__file__).resolve().parent.parent / "src" / "backend").iterdir()) if folder.is_dir() and not folder.name.startswith(("_", "."))]
import agent_prompts as prompts
import coding_agents
import harness_utils
import interface_views
import mcp_external
import leader_manager
import leader_utils
import model_clients
import model_support
import saved_swarms
import session_core
import session_desk
import session_models
import user_interface as gui
import web_server
from model_clients import ApiModel
from test_leader_utils import usePrices
from test_saved_swarms import waitUntil
from agent_journal import Journal
from interface_views import FormError
from architect_admin import patternBrief
from pattern_registry import saveNote
from pattern_store import DB_FILE, PatternStore
from project_identity import projectDir, projectFor, registerMission
from wheel_store import isApproved, loadWheel, readCatalog, saveWheel

GPUS = [{"name": "RTX A5000", "total": 25.8, "free": 25.3}]


# A swarm that still runs when a test ends is stopped, and its questions are answered until its thread ends: otherwise it would keep
# the lock of the user (USER_LOCK) and the next tests would wait for it.
def settle(session):
    swarm = session.swarm
    if swarm and swarm.isRunning():
        swarm.stopWork()
    end = time.monotonic() + 10
    while True:
        with session.lock:
            for question in list(session.questions.values()):
                session.questions.pop(question["id"])
                session.release(question, "", shown=False)
        if not (swarm and swarm.isRunning()) or time.monotonic() > end:
            return
        time.sleep(0.01)


# A pretend model: plans, drafts and summaries that pass the checks of the loops, and the names of the agents in every summary.
class Model:
    def __init__(self, info=None):
        self.usage = {"calls": 0, "input": 0, "output": 0}
        self.prompts = []

    def input(self, prompt):
        self.prompts.append(prompt)
        self.usage["calls"] += 1
        # The conversation comes before the request, and the fake only reads the newest request.
        prompt = prompt.split("\n\n[SwarmUP]\n")[-1]
        names = re.findall(r"^- ([A-Za-z][\w.-]*) \(", prompt, re.M)
        if "summary" in prompt.lower() and names:
            return "Where the team stands: " + ", ".join(names) + "."
        if "write a plan" in prompt.lower():
            return "1. Read the mission. 2. Write the text. 3. Show it to the user."
        return "Bees keep our gardens alive."


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for target, name, value in ((harness_utils, "AGENT_FILES", self.folder), (harness_utils, "readGpus", lambda: GPUS), (gui, "readGpus", lambda: GPUS),
                                    (gui, "createModel", lambda info, keys=None, token=None, report=None: Model(info))):
            patcher = everywhere(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        usePrices(self)
        self.session = session_core.Session()
        self.addCleanup(lambda: settle(self.session))

    def act(self, action, **payload):
        return self.session.act(action, payload)

    def addWriter(self, subject="bees", name=""):
        return self.act("saveAgent", task="author", values={"subject": subject, "length": "200"}, name=name)["agentId"]

    def chooseApi(self, agentId, name="claude-sonnet-5-5"):
        return self.act("chooseModel", agentId=agentId, name=name, local=False, apiKey="sk-test")

    def buildTwoWriters(self):
        self.act("setMission", mission="Write two texts about bees.")
        first, second = self.addWriter("bees"), self.addWriter("honey")
        self.chooseApi(first)
        self.chooseApi(second)
        return first, second

    def waitForQuestion(self, kind=None):
        waitUntil(lambda: any(kind in (None, question["kind"]) for question in self.session.questions.values()), "a question")
        return next(question for question in self.session.questions.values() if kind in (None, question["kind"]))

    def waitForEnd(self):
        waitUntil(lambda: self.session.swarm and not self.session.swarm.isRunning() and self.session.runInfo.get("finishedAt"), "the end of the run")
        return self.session.describe()["run"]


class QuestionTests(unittest.TestCase):
    def testTheQuestionsOfTheSwarmGetTheirButtons(self):
        cases = {
            "Do you approve? Type yes to approve all of them, no to reject all of them, the name of an agent to look at it alone, or write what you want changed:": ("review", ["yes", "no"]),
            "Is this good to go? Type yes, no, or what you want changed:": ("approval", ["yes", "no"]),
            "Type continue to try again, or cancel to stop here:": ("connection", ["continue", "cancel"]),
            "Type stop to stop here, or continue to go on until the end:": ("stop", ["continue", "stop"]),
            "I will write code into a.py and run: python a.py\nThis changes files on your computer. Continue? (yes/no)": ("yesno", ["yes", "no"]),
            "Username for ieeexplore.ieee.org:": ("text", [""]),
            "Please enter EMAIL_SMTP_SERVER:": ("text", []),
        }
        for text, (kind, values) in cases.items():
            found, replies = interface_views.describeQuestion(text)
            self.assertEqual((found, [reply["value"] for reply in replies]), (kind, values), text)
        self.assertEqual(interface_views.describeQuestion("Password for x:", secret=True), ("secret", []))

    # The window answers with buttons, so its questions never say "type yes": the question stays as it was asked for the command line.
    def testTheWordsOfAQuestionMatchItsButtons(self):
        words = {
            "Do you approve? Type yes to approve, no to reject, or write what you want changed:": "Do you approve? Approve it, reject it, or write what you want changed.",
            "Coder: type yes to approve, no to reject, or write what you want changed:": "Coder: Approve it, reject it, or write what you want changed.",
            "Type continue to try again, or cancel to stop here:": "Try again, or cancel the swarm?",
            "Type stop to stop here, or continue to go on until the end:": "Stop here, or go on until the end?",
            "Send it again? (yes/no)": "Send it again?",
            "Username for ieeexplore.ieee.org:": "Username for ieeexplore.ieee.org:",
        }
        for text, shown in words.items():
            self.assertEqual(interface_views.windowWords(text), shown, text)
        self.assertNotIn("type", interface_views.windowWords(prompts.LOST_AGENT_QUESTION.format(name="A", task="t", missing="- B")).lower())

    def testTheCommandLineHintIsKeptForEditing(self):
        field = {"key": "testCommand", "kind": "command"}
        self.assertEqual(interface_views.describeRawValue(field, ["python", "-m", "pytest", "my tests"]), "python -m pytest 'my tests'" if interface_views.os.name != "nt" else 'python -m pytest "my tests"')
        self.assertEqual(interface_views.describeRawValue({"key": "password", "kind": "secret"}, "hunter2"), "")


class BuilderTests(SessionTestCase):
    def testTheMissionIsNeeded(self):
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("setMission", mission="   ")
        self.assertIn("mission", caught.exception.errors)
        self.assertEqual(self.act("setMission", mission="Write about bees.")["state"]["mission"], "Write about bees.")

    def testAnAgentIsCheckedFieldByFieldAndDescribed(self):
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("saveAgent", task="author", values={"subject": "", "length": "zero"})
        self.assertEqual(set(caught.exception.errors), {"subject", "length"})
        agentId = self.addWriter("bees")
        agent = self.session.describe()["agents"][0]
        self.assertEqual((agent["id"], agent["name"], agent["isLeader"]), (agentId, "Writer", True))
        self.assertEqual(agent["description"], "Write a text about bees in at most 200 words.")
        self.assertEqual(self.addWriter("honey") and self.session.describe()["agents"][1]["name"], "Writer2")
        with self.assertRaises(interface_views.FormError) as caught:
            self.addWriter("wax", name="writer")
        self.assertIn("already an agent", caught.exception.errors["name"])

    def testTheFormFollowsTheAnswers(self):
        form = self.act("taskForm", task="email", values={"provider": "Gmail"})["form"]
        fields = {field["key"]: field for field in form["fields"]}
        self.assertEqual((fields["smtp"]["default"], fields["imap"]["default"]), ("smtp.gmail.com", "imap.gmail.com"))
        self.assertIn("app password", fields["password"]["help"])
        news = {field["key"]: field["visible"] for field in self.act("taskForm", task="news", values={"messenger": "WhatsApp"})["form"]["fields"]}
        self.assertTrue(news["whatsappToken"] and news["whatsappTo"])
        self.assertFalse(news["telegramToken"])

    def testAPasswordIsNeverSentBackAndIsKeptWhenLeftEmpty(self):
        values = {"provider": "Gmail", "sender": "me@example.com", "password": "hunter2", "receiver": "you@example.com", "subject": "Hi", "request": "Say hello"}
        agentId = self.act("saveAgent", task="email", values=values)["agentId"]
        form = self.act("taskForm", task="email", agentId=agentId)["form"]
        self.assertEqual(form["values"]["password"], "")
        self.assertTrue(next(field for field in form["fields"] if field["key"] == "password")["saved"])
        self.act("saveAgent", task="email", agentId=agentId, values={**values, "password": ""})
        self.assertEqual(self.session.findSpec(agentId)["answers"]["password"], "hunter2")
        self.assertNotIn("hunter2", json.dumps(self.session.describe()))

    def testTheTelegramChatIsFoundWhenTheUserDidNotGiveIt(self):
        values = {"outlets": ["BBC World"], "messenger": "Telegram", "telegramToken": "123:abc", "telegramChat": ""}
        with everywhere(gui, "findTelegramChats", return_value=[{"id": 42, "name": "Me"}]):
            agentId = self.act("saveAgent", task="news", values=values)["agentId"]
        self.assertEqual(self.session.findSpec(agentId)["answers"]["telegramChat"], "42")
        with everywhere(gui, "findTelegramChats", return_value=[]), self.assertRaises(interface_views.FormError) as caught:
            self.act("saveAgent", task="news", values=values)
        self.assertIn("send it any message", caught.exception.errors["telegramChat"])

    def testTheLiteratureReviewerNeedsAPlaceToSearch(self):
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("saveAgent", task="literature", values={"subject": "bees", "searches": [], "publishers": {}})
        self.assertIn("place to search", caught.exception.errors["searches"])

    def testARemovedAgentComesBackWithUndoAndTheLeaderWaitsForNobody(self):
        self.act("setMission", mission="Bees.")
        first, second, third = self.addWriter("a"), self.addWriter("b"), self.addWriter("c")
        self.act("setOrder", order="custom", waits={"Writer3": ["Writer2"]})
        self.act("removeAgent", agentId=second)
        self.assertEqual([agent["name"] for agent in self.session.describe()["agents"]], ["Writer", "Writer3"])
        self.assertEqual(self.session.findSpec(third)["waitsFor"], [])
        self.act("undoRemove")
        self.assertEqual([agent["name"] for agent in self.session.describe()["agents"]], ["Writer", "Writer2", "Writer3"])
        self.act("setOrder", order="custom", waits={"Writer3": ["Writer2"]})
        self.act("moveAgent", agentId=second, position=0)
        self.assertEqual([agent["name"] for agent in self.session.describe()["agents"]], ["Writer2", "Writer", "Writer3"])
        self.assertEqual((self.session.findSpec(second)["waitsFor"], self.session.findSpec(third)["waitsFor"]), ([], []))

    def testAgentsCannotWaitForEachOtherInACircle(self):
        self.act("setMission", mission="Bees.")
        self.addWriter("a"), self.addWriter("b"), self.addWriter("c")
        with self.assertRaises(ValueError) as caught:
            self.act("setOrder", order="custom", waits={"Writer2": ["Writer3"], "Writer3": ["Writer2"]})
        self.assertIn("circle", str(caught.exception))
        self.assertEqual(self.act("setOrder", order="custom", waits={"Writer3": ["Writer2"]})["stages"], [["Writer2"], ["Writer3"]])

    def testAFolderMustExistAndHoldTheFilesOfTheAgent(self):
        document = self.folder / "inside" / "paper.md"
        document.parent.mkdir()
        document.write_text("Theorem 1.", encoding="utf-8")
        agentId = self.act("saveAgent", task="math", values={"filePath": str(document)})["agentId"]
        with self.assertRaises(interface_views.FormError):
            self.act("setFolder", agentId=agentId, folder=str(self.folder / "missing"))
        other = self.folder / "other"
        other.mkdir()
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("setFolder", agentId=agentId, folder=str(other))
        self.assertIn("not inside", caught.exception.errors["folder"])
        state = self.act("setFolder", agentId=agentId, folder=str(document.parent))["state"]
        self.assertEqual(state["agents"][0]["folder"], str(document.parent.resolve()))
        self.assertEqual(state["agents"][0]["suggestion"], str(document.parent.resolve()))

    def testTheBrowserOfFoldersListsFoldersFirst(self):
        (self.folder / "b-folder").mkdir()
        (self.folder / "a-file.txt").write_text("x", encoding="utf-8")
        (self.folder / ".hidden").mkdir()
        listing = self.act("browse", path=str(self.folder), files=True)["browse"]
        self.assertEqual([entry["name"] for entry in listing["entries"]], ["b-folder", "a-file.txt"])
        self.assertEqual([entry["name"] for entry in self.act("browse", path=str(self.folder))["browse"]["entries"]], ["b-folder"])


class GeneralAgentTests(SessionTestCase):
    def testAgentsAreAddedWithTheirInstructionsAndWorkInTheFolderOfTheSwarm(self):
        self.act("setMission", mission="A report on my notes")
        ids = self.act("addAgents", count=2)["agentIds"]
        state = self.session.describe()
        self.assertEqual([(agent["task"], agent["name"], agent["prompt"], agent["rules"]) for agent in state["agents"]], [("agent", "Agent", "", []), ("agent", "Agent2", "", [])])
        self.act("saveAgent", task="agent", agentId=ids[0], name="Analyst", values={"prompt": "List the findings of the notes", "rules": ["Author"]})
        with self.assertRaises(interface_views.FormError):
            self.act("saveAgent", task="agent", agentId=ids[1], values={"prompt": "", "rules": []})
        work = self.folder / "work"
        work.mkdir()
        self.assertEqual(self.act("setSwarmFolder", folder=str(work))["kept"], [])
        state = self.session.describe()
        self.assertEqual((state["swarmFolder"], state["mixedFolders"], state["agents"][0]["rules"]), (str(work.resolve()), False, ["Author"]))
        third = self.act("addAgents", count=1)["agentIds"][0]
        self.assertEqual(self.session.findSpec(third)["answers"]["folder"], str(work.resolve()))
        for agentId in (*ids, third):
            self.chooseApi(agentId)
        with self.assertRaisesRegex(ValueError, "Write what Agent2, Agent must do, in the step of the agents."):
            self.session.buildSwarm()
        self.assertIn("rules", self.act("taskForm", task="agent")["form"]["fields"][1]["key"])
        catalog = interface_views.catalog()
        self.assertEqual([task["key"] for task in catalog["tasks"] if not task["specialised"]], ["agent"])
        self.assertIn({"name": "Author", "file": "AUTHOR_RULES.md", "about": "Rules for the text the agent writes"}, catalog["rules"])

    def testAnAgentWhoseFileIsElsewhereKeepsItsFolder(self):
        document = self.folder / "paper.tex"
        document.write_text("Theorem 1.", encoding="utf-8")
        agentId = self.act("saveAgent", task="math", values={"filePath": str(document)})["agentId"]
        self.act("setFolder", agentId=agentId, folder=str(self.folder))
        work = self.folder / "work"
        work.mkdir()
        kept = self.act("setSwarmFolder", folder=str(work))["kept"]
        self.assertEqual(len(kept), 1)
        self.assertIn("MathChecker keeps its folder", kept[0])
        self.assertEqual(self.session.findSpec(agentId)["answers"]["folder"], str(self.folder.resolve()))


class ModelTests(SessionTestCase):
    def testALocalModelThatDoesNotFitIsRefusedAndOneThatFitsIsChosen(self):
        self.act("setMission", mission="Bees.")
        agentId = self.addWriter()
        catalog = self.act("modelCatalog", agentId=agentId)["catalog"]
        statuses = {entry["name"]: entry["status"] for entry in catalog["local"]}
        self.assertEqual(statuses["google/gemma-4-E4B-it"], "fits")
        self.assertNotIn("meta-llama/Llama-3.3-70B-Instruct", statuses)
        self.assertEqual(catalog["hiddenLocal"], 4)
        family = {entry["name"]: entry["status"] for entry in catalog["families"]["llama"]}
        self.assertEqual(family["meta-llama/Llama-3.3-70B-Instruct"], "tooBig")
        with self.assertRaises(ValueError) as caught:
            self.act("chooseModel", agentId=agentId, name="meta-llama/Llama-3.3-70B-Instruct", local=True)
        self.assertIn("only have 25.8 GB", str(caught.exception))
        self.assertEqual(self.act("modelCatalog", agentId=agentId, bits=4)["catalog"]["local"][0]["vram"], 4.8)
        result = self.act("chooseModel", agentId=agentId, name="google/gemma-4-E4B-it", local=True)
        self.assertEqual(result["download"]["size"], 16.0)
        self.assertEqual(self.session.describe()["gpu"]["needed"], 19.2)

    def testAnApiModelNeedsAKeyThatIsNeverShown(self):
        self.act("setMission", mission="Bees.")
        agentId = self.addWriter()
        with mock.patch.dict(interface_views.os.environ, {"ANTHROPIC_API_KEY": ""}), self.assertRaises(interface_views.FormError) as caught:
            self.act("chooseModel", agentId=agentId, name="claude-sonnet-5-5", local=False)
        self.assertIn("apiKey", caught.exception.errors)
        with everywhere(gui, "createModel", model_clients.createModel):
            state = self.act("chooseModel", agentId=agentId, name="claude-sonnet-5-5", local=False, apiKey="sk-secret-123")["state"]
        self.assertIsInstance(self.session.findSpec(agentId)["client"], ApiModel)
        self.assertEqual(state["keys"]["claude"]["source"], "typed")
        self.assertNotIn("sk-secret-123", json.dumps(state))

    def testTheMissingPackagesOfAModelAreShown(self):
        self.act("setMission", mission="Bees.")
        agentId = self.addWriter()
        with everywhere(gui, "findMissingPackages", return_value=["anthropic"]):
            self.chooseApi(agentId)
        self.assertEqual(self.session.describe()["agents"][0]["missing"], ["anthropic"])
        with everywhere(gui, "findMissingPackages", return_value=[]):
            self.act("checkPackages")
        self.assertEqual(self.session.describe()["agents"][0]["missing"], [])

    def testTheSwarmNeedsAModelForEveryAgent(self):
        self.act("setMission", mission="Bees.")
        self.addWriter()
        with self.assertRaises(ValueError) as caught:
            self.act("start", mode="plan")
        self.assertIn("Choose a model for Writer", str(caught.exception))


class RunTests(SessionTestCase):
    def testOneAgentPlansAndTheUserApprovesFromTheInterface(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.act("start", mode="plan")
        question = self.waitForQuestion("review")
        self.assertEqual([reply["label"] for reply in question["replies"]], ["Approve", "Reject"])
        self.assertTrue(self.session.describe()["run"]["running"])
        self.act("answer", id=question["id"], answer="yes")
        run = self.waitForEnd()
        self.assertEqual((run["state"], run["mode"]), ("succeeded", "plan"))
        self.assertEqual(run["agents"][0]["status"], "done")
        self.assertEqual(run["agents"][0]["usage"]["calls"], 1)
        feed = [item["text"] for item in self.session.feed]
        self.assertIn("The swarm starts in plan mode.", feed)
        self.assertIn("yes", feed)

    def testTheApprovedPlansAreExecutedBySameSwarm(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.act("start", mode="plan")
        self.act("answer", id=self.waitForQuestion("review")["id"], answer="yes")
        self.waitForEnd()
        swarm = self.session.swarm
        self.act("execute")
        self.assertIs(self.session.swarm, swarm)
        self.act("answer", id=self.waitForQuestion("review")["id"], answer="yes")
        run = self.waitForEnd()
        self.assertEqual((run["state"], run["mode"]), ("succeeded", "execute"))
        self.assertEqual(run["agents"][0]["result"], "Bees keep our gardens alive.")
        self.assertIn("Your plan, approved by the user", self.session.specs[0]["client"].prompts[-1])

    def testASummaryWithNothingLeftToDecideAnswersItself(self):
        self.buildTwoWriters()
        self.act("start", mode="plan")
        question = self.waitForQuestion("review")
        run = self.session.describe()["run"]
        self.assertEqual(sorted(run["ready"]), ["Writer", "Writer2"])
        for agent in run["agents"]:
            self.act("approve", agent=agent["name"], revision=agent["revision"])
        waitUntil(lambda: question["id"] not in self.session.questions, "the summary to answer itself")
        run = self.waitForEnd()
        self.assertEqual(run["state"], "succeeded")
        self.assertNotIn("yes", [item["text"] for item in self.session.feed if item["kind"] == "answer"])

    def testAMessageToAnAgentRewritesItsDraft(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.act("start", mode="execute")
        question = self.waitForQuestion("review")
        self.act("correct", agent="Writer", text="Mention honey.")
        waitUntil(lambda: question["id"] not in self.session.questions or self.session.swarm.getInfo("Writer")["revision"] > 1, "the correction")
        self.assertIn("Mention honey.", [item["text"] for item in self.session.feed])

    def testAnAgentJoinsTheRunningSwarmAndAnotherLeavesIt(self):
        self.buildTwoWriters()
        self.act("start", mode="plan")
        self.waitForQuestion("review")
        agentId = self.act("saveAgent", task="author", values={"subject": "wax", "length": "100"}, name="Waxer", live=True)["agentId"]
        state = self.session.describe()
        self.assertEqual((state["agents"][-1]["name"], state["agents"][-1]["pending"]), ("Waxer", True))
        self.assertNotIn("Waxer", self.session.swarm.getAgents())
        with self.assertRaises(interface_views.FormError):
            self.act("joinLive", agentId=agentId, waitsFor=[])
        self.chooseApi(agentId)
        self.assertTrue(self.session.describe()["run"]["canJoin"])
        self.act("joinLive", agentId=agentId, waitsFor=[])
        self.assertIn("Waxer", self.session.swarm.getAgents())
        self.assertFalse(self.session.describe()["agents"][-1]["pending"])
        self.assertIn("Waxer joined the swarm (writer). Every agent was told.", [item["text"] for item in self.session.feed])
        self.act("removeLive", agent="Writer2", reason="Two texts are enough.")
        state = self.session.describe()
        self.assertEqual([agent["name"] for agent in state["agents"]], ["Writer", "Waxer"])
        self.assertEqual(state["run"]["removed"][0]["reason"], "Two texts are enough.")
        with self.assertRaises(ValueError):
            self.act("removeLive", agent="Writer")
        while self.session.swarm.isRunning():
            question = self.waitForQuestion()
            self.act("answer", id=question["id"], answer="yes")
            time.sleep(0.05)
        run = self.waitForEnd()
        self.assertEqual({agent["name"]: agent["status"] for agent in run["agents"]}, {"Writer": "done", "Waxer": "done"})

    def testAPendingAgentCanBeDroppedAndTheOtherAgentsStayLocked(self):
        self.buildTwoWriters()
        self.act("start", mode="plan")
        self.waitForQuestion("review")
        with self.assertRaises(ValueError):
            self.addWriter("not now")
        agentId = self.act("saveAgent", task="author", values={"subject": "wax", "length": "100"}, live=True)["agentId"]
        with self.assertRaises(ValueError):
            self.act("removeAgent", agentId=self.session.specs[1]["id"])
        self.act("removeAgent", agentId=agentId)
        self.assertEqual(len(self.session.describe()["agents"]), 2)

    def testStoppingReleasesTheQuestionsAndEndsTheRun(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.act("start", mode="execute")
        self.waitForQuestion("review")
        self.act("stop")
        run = self.waitForEnd()
        self.assertEqual(run["state"], "stopped")
        self.assertEqual(self.session.questions, {})

    def testAnInterruptedSwarmIsContinuedWithItsSecretsGivenAgain(self):
        values = {"provider": "Gmail", "sender": "me@example.com", "password": "hunter2", "receiver": "you@example.com", "subject": "Hi", "request": "Say hello"}
        self.act("setMission", mission="Say hello.")
        self.chooseApi(self.act("saveAgent", task="email", values=values)["agentId"])
        self.act("start", mode="plan")
        self.waitForQuestion("review")
        self.session.swarm.saveForExit()
        saved = json.loads(next((self.folder / saved_swarms.RUNS_FOLDER).glob("swarm_*.json")).read_text(encoding="utf-8"))
        self.assertNotIn("hunter2", json.dumps(saved))
        settle(self.session)
        saved_swarms.saveSwarmState(saved["id"], saved)
        later = session_core.Session()
        self.addCleanup(lambda: settle(later))
        self.assertEqual([swarm["mission"] for swarm in later.describe()["unfinished"]], ["Say hello."])
        form = later.act("resumeForm", {"id": saved["id"]})["resume"]
        self.assertEqual([field["key"] for field in form["agents"][0]["fields"]], ["password"])
        self.assertEqual(list(form["providers"]), ["claude"])
        with self.assertRaises(interface_views.FormError) as caught:
            later.act("resume", {"id": saved["id"], "secrets": {}})
        self.assertEqual(set(caught.exception.errors), {"Emailer.password", "key.claude"})
        later.act("resume", {"id": saved["id"], "secrets": {"Emailer": {"password": "hunter2"}}, "keys": {"claude": "sk-test"}})
        self.assertEqual(later.specs[0]["answers"]["password"], "hunter2")
        waitUntil(lambda: later.questions, "the continued swarm to ask")
        question = next(iter(later.questions.values()))
        later.act("answer", {"id": question["id"], "answer": "yes"})
        waitUntil(lambda: not later.swarm.isRunning() and later.runInfo.get("finishedAt"), "the end of the continued run")
        self.assertEqual(later.describe()["run"]["state"], "succeeded")
        self.assertEqual(saved_swarms.findUnfinishedSwarms(), [])


# A pretend coding agent: before its first answer it asks for a permission and asks a question, through the same helpers as Claude Code and Codex.
# Plan mode refuses every action that does more than look (mcp_policy.py), so the tests run it in execute mode.
class CodingAgent(Model):
    def __init__(self, info=None):
        super().__init__(info)
        self.loop, self.decisions, self.answers, self.runs = None, [], [], 0

    def attach(self, loop):
        self.loop = loop

    def newRun(self):
        self.runs += 1

    def input(self, prompt):
        if not self.decisions:
            self.decisions.append(coding_agents.askPermission(self.loop, {"action": "run a command", "detail": "npm test", "folder": "/work", "reason": "Check the code"}))
            self.answers.append(coding_agents.askQuestions(self.loop, [{"id": "tone", "header": "Tone", "question": "Which tone?",
                                                                         "options": [{"label": "Warm", "description": ""}], "multiple": False, "secret": False}]))
        return super().input(prompt)


class CodingAgentTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.agent = CodingAgent()
        self.account = {"signedIn": True, "type": "chatgpt", "email": "me@example.com", "plan": "plus"}
        for name, value in (("createModel", lambda info, keys=None, token=None, report=None: self.agent if info.get("cli") else Model(info)),
                            ("checkCodex", lambda: {"path": "codex", "version": "0.160.0", "problem": ""}), ("readCodexAccount", lambda: dict(self.account)),
                            ("listCodexModels", lambda: [{"id": "gpt-6-luna", "name": "GPT-6 Luna", "description": "", "isDefault": False}])):
            patcher = everywhere(gui, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def chooseCodex(self):
        self.act("setMission", mission="Write about bees.")
        agentId = self.addWriter()
        self.act("chooseModel", agentId=agentId, name=interface_views.DEFAULT_CLI_MODEL, cli="codex")
        return agentId

    def testTheRequestsOfACodingAgentAreAnsweredInTheConversation(self):
        self.chooseCodex()
        model = self.session.describe()["agents"][0]["model"]
        self.assertEqual((model["cli"], model["label"]), ("codex", "Codex · its default model"))
        self.act("start", mode="execute")
        question = self.waitForQuestion("permission")
        self.assertEqual((question["payload"]["detail"], [reply["value"] for reply in question["replies"]]), ("npm test", ["once", "run", "all", "deny"]))
        with self.assertRaises(ValueError):
            self.act("answer", id=question["id"], answer="yes")
        self.act("answer", id=question["id"], answer={"decision": "run", "message": ""})
        form = self.waitForQuestion("form")
        self.assertEqual(form["payload"][0]["question"], "Which tone?")
        self.act("answer", id=form["id"], answer={"tone": ["Warm"]})
        self.act("answer", id=self.waitForQuestion("review")["id"], answer="yes")
        self.assertEqual(self.waitForEnd()["state"], "succeeded")
        self.assertEqual((self.agent.decisions[0]["decision"], self.agent.answers, self.agent.runs), ("run", [{"tone": ["Warm"]}], 1))
        self.assertIn("Allowed until the next run: npm test", [item["text"] for item in self.session.feed])

    def testStoppingTheSwarmDeniesAPermissionThatWaits(self):
        self.chooseCodex()
        self.act("start", mode="execute")
        self.waitForQuestion("permission")
        self.act("stop")
        self.waitForEnd()
        self.assertEqual(self.agent.decisions[-1]["decision"], "deny")

    def testCodexMustBeInstalledAndSignedIn(self):
        self.act("setMission", mission="Write about bees.")
        agentId = self.addWriter()
        self.account = {"signedIn": False, "type": None, "email": None, "plan": None}
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("chooseModel", agentId=agentId, name=interface_views.DEFAULT_CLI_MODEL, cli="codex")
        self.assertIn("codex", caught.exception.errors)
        self.assertEqual(self.act("codexAccount")["codex"]["account"]["signedIn"], False)
        with everywhere(gui, "checkCodex", lambda: {"path": None, "version": None, "problem": "Codex is not installed."}):
            with self.assertRaises(ValueError) as caught:
                self.act("chooseModel", agentId=agentId, name=interface_views.DEFAULT_CLI_MODEL, cli="codex")
            self.assertIn("not installed", str(caught.exception))
            self.assertEqual(self.act("codexAccount")["codex"]["problem"], "Codex is not installed.")
        with self.assertRaises(ValueError):
            self.act("price", name="x", cli="codex")

    def testClaudeCodeIsUsedWithTheAnthropicKeyOnly(self):
        self.act("setMission", mission="Write about bees.")
        agentId = self.addWriter()
        with mock.patch.dict(interface_views.os.environ, {"ANTHROPIC_API_KEY": ""}), self.assertRaises(interface_views.FormError) as caught:
            self.act("chooseModel", agentId=agentId, name=interface_views.DEFAULT_CLI_MODEL, cli="claude-code")
        self.assertIn("apiKey", caught.exception.errors)
        state = self.act("chooseModel", agentId=agentId, name=interface_views.DEFAULT_CLI_MODEL, cli="claude-code", apiKey="sk-ant-secret")["state"]
        self.assertEqual((state["agents"][0]["model"]["label"], state["keys"]["claude"]["source"]), ("Claude Code · its default model", "typed"))
        self.assertNotIn("sk-ant-secret", json.dumps(state))
        self.assertTrue(interface_views.hasCredentials(session_models.getModelInfo("", cli="codex"), {}))
        with mock.patch.dict(interface_views.os.environ, {"ANTHROPIC_API_KEY": ""}):
            self.assertFalse(interface_views.hasCredentials(session_models.getModelInfo("", cli="claude-code"), {}))

    def testTheSignInOfCodexIsShownUntilItEnds(self):
        finished = threading.Event()
        class Login:
            def start(self, kind):
                return {"url": "https://auth.openai.com/codex/device", "code": "ABCD-1234" if kind == "code" else None}
            def wait(self, timeout=None):
                finished.wait(10)
                return ""
            def cancel(self):
                finished.set()
        self.account = {"signedIn": False, "type": None, "email": None, "plan": None}
        with everywhere(gui, "CodexLogin", Login), everywhere(session_models.webbrowser, "open") as opened:
            login = self.act("codexSignIn", method="code")["state"]["codexLogin"]
            self.assertEqual((login["state"], login["code"], login["url"]), ("waiting", "ABCD-1234", "https://auth.openai.com/codex/device"))
            self.assertNotIn("login", login)
            opened.assert_not_called()
            self.account = {"signedIn": True, "type": "chatgpt", "email": "me@example.com", "plan": "plus"}
            finished.set()
            waitUntil(lambda: self.session.describe()["codexLogin"]["state"] == "done", "the end of the sign-in")
            self.assertEqual(self.session.describe()["codexLogin"]["account"]["email"], "me@example.com")
            finished.clear()
            self.act("codexSignIn", method="browser")
            opened.assert_called_once_with("https://auth.openai.com/codex/device")
            self.act("codexCancel")
            self.assertIsNone(self.session.describe()["codexLogin"])


# The leader builds the swarm (leader_utils.py). Its model answers the prompts of the leader with the blocks a test gives it.
class NewSwarmTests(SessionTestCase):
    def working(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        swarm = self.session.currentSwarm()
        ended, gate = [], threading.Event()
        architect = swarm.architect
        architect.thread = threading.Thread(target=lambda: (gate.wait(10), ended.append(True)), daemon=True)
        architect.thread.start()
        self.addCleanup(gate.set)
        return swarm, architect, gate, ended

    # The last pass of the architect is what the swarm learned: the tab is cleared once it ended, not before.
    def testANewSwarmWaitsForTheLastPassOfTheArchitect(self):
        swarm, architect, gate, ended = self.working()
        data = self.act("newSwarm")
        self.assertTrue(data["waiting"])
        self.assertEqual(data["state"]["jobs"]["newSwarm"]["state"], "running")
        self.assertEqual(self.session.mission, "Write about bees.")
        self.assertIs(self.session.swarm, swarm)
        self.assertFalse(architect.cancelled.is_set())
        with self.assertRaisesRegex(ValueError, "work in progress"):
            self.act("newSwarm")
        gate.set()
        waitUntil(lambda: self.session.jobs.get("newSwarm", {}).get("state") == "done", "the tab to be cleared")
        self.assertEqual(ended, [True])
        self.assertEqual(self.session.mission, "")
        self.assertIsNone(self.session.swarm)
        self.assertEqual(self.session.specs, [])

    def testTheUserCanChooseNotToWaitForIt(self):
        swarm, architect, gate, ended = self.working()
        architect.finish = lambda seconds=0: gate.wait(10)
        calls = []
        architect.cancel = lambda model=False: (calls.append(model), gate.set())
        self.act("newSwarm")
        self.act("skipLastPass")
        waitUntil(lambda: self.session.jobs.get("newSwarm", {}).get("state") == "done", "the tab to be cleared")
        self.assertIsNone(self.session.swarm)
        self.assertIs(calls[0], True)

    def testWithNoPassAtWorkTheTabIsClearedAtOnce(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.session.currentSwarm()
        data = self.act("newSwarm")
        self.assertNotIn("waiting", data)
        self.assertEqual((self.session.mission, data["state"]["jobs"]), ("", {}))


class VramTests(SessionTestCase):
    def testTheStateOfARunHasWhatTheGpusHoldNow(self):
        self.act("setMission", mission="Write about bees.")
        agentId = self.addWriter()
        self.act("chooseModel", agentId=agentId, name="Qwen/Qwen3-8B", local=True, bits=8)
        self.act("start", mode="execute")
        run = self.session.describe()["run"]
        live = run["liveVram"]
        self.assertEqual((live["needed"], [gpu["index"] for gpu in live["gpus"]]), (self.session.specs[0]["model"]["vram"], [0]))
        self.session.swarm.stopWork()

    def testASwarmOfApiModelsHasNoMemoryToShow(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        self.act("start", mode="execute")
        self.assertIsNone(self.session.describe()["run"]["liveVram"])
        self.session.swarm.stopWork()

    # An agent deleted from the steps frees the memory of its model at once. It loads again if the user brings it back.
    def testAnAgentDeletedFromTheStepsFreesItsMemory(self):
        self.act("setMission", mission="Write about bees.")
        agentId = self.addWriter()
        self.chooseApi(agentId)
        spec, freed = self.session.specs[0], []
        spec["client"].unload = lambda: freed.append(True)
        self.act("removeAgent", agentId=agentId)
        self.assertEqual(freed, [True])
        self.assertEqual(self.session.trash["spec"]["name"], spec["name"])

    # A run that ended keeps its models for a follow-up: the user frees the GPUs, never while the swarm or the architect works with them.
    def testTheModelsOfARunThatEndedCanLetTheirMemoryGo(self):
        self.act("setMission", mission="Write about bees.")
        self.chooseApi(self.addWriter())
        client, freed = self.session.specs[0]["client"], []
        client.isLoaded, client.unload = True, lambda: freed.append(True)
        with everywhere(session_core.Session, "isBusy", lambda session: True):
            with self.assertRaisesRegex(ValueError, "still works with its models"):
                self.session.act("freeMemory", {})
        with everywhere(session_core.Session, "architectWorks", lambda session: True):
            with self.assertRaisesRegex(ValueError, "The architect still writes"):
                self.session.act("freeMemory", {})
        self.assertEqual(freed, [])
        self.assertEqual(self.session.act("freeMemory", {})["freed"], 1)
        self.assertEqual(freed, [True])


class LeaderModeTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        from test_leader_utils import LeaderModel, block
        self.block = block
        self.leaderModel = LeaderModel()
        for target, name, value in ((leader_utils, "checkCodex", lambda: {"problem": "Codex is not installed."}), (leader_utils, "findMissingPackages", lambda info: []),
                                    (leader_utils, "readGpus", lambda: GPUS), (leader_utils, "DEBOUNCE_SECONDS", 0.02),
                                    (gui, "createModel", lambda info, keys=None, token=None, report=None: self.leaderModel if info["name"] == "claude-opus-5-5" else Model(info))):
            patcher = everywhere(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.folder / "notes.md").write_text("Bees pollinate.", encoding="utf-8")

    def prepareLeader(self):
        self.act("setMission", mission="Write a text about bees and a shorter version of it.")
        self.act("setBuildMode", mode="leader")
        leader = self.session.describe()["agents"][0]
        self.act("setFolder", agentId=leader["id"], folder=str(self.folder))
        self.chooseApi(leader["id"], "claude-opus-5-5")
        return leader

    def answerProposal(self, decision="approve", message=""):
        question = self.waitForQuestion("proposal")
        self.act("answer", id=question["id"], answer={"decision": decision, "message": message})
        return question

    def testTheLeaderBuildsTheSwarmOnceTheUserApprovesItsProposal(self):
        agents = [{"name": "Writer", "task": "author", "model": "claude-sonnet-5-5", "settings": {"subject": "bees", "length": 300}, "why": "It writes the text."},
                  {"name": "Shortener", "task": "author", "model": "claude-haiku-4-5", "waits_for": ["Writer"], "settings": {"subject": "the text of Writer in 50 words",
                   "length": 50}, "why": "It writes the short version."}]
        self.leaderModel.replies = {"build": [self.block("build", agents=agents[:1])], "revise": ["Here it is.\n" + self.block("build", agents=agents)]}
        leader = self.prepareLeader()
        self.assertEqual((leader["name"], leader["task"], leader["builder"], leader["isLeader"]), ("Leader", "leader", True, True))
        with self.assertRaises(ValueError):
            self.act("removeAgent", agentId=leader["id"])
        with self.assertRaises(ValueError):
            self.act("start", mode="execute")
        self.act("buildWithLeader")
        question = self.answerProposal("reject", "Add a short version too.")
        self.assertEqual((question["kind"], question["payload"]["action"], [agent["name"] for agent in question["payload"]["agents"]]), ("proposal", "build", ["Writer"]))
        question = self.answerProposal()
        self.assertEqual(question["payload"]["why"], "Here it is.")
        waitUntil(lambda: self.session.jobs["leader"]["state"] == "done", "the leader to build the swarm")
        state = self.session.describe()
        self.assertEqual([(agent["name"], agent["task"], agent["model"]["name"], agent["waitsFor"]) for agent in state["agents"]],
                         [("Leader", "leader", "claude-opus-5-5", []), ("Writer", "author", "claude-sonnet-5-5", []), ("Shortener", "author", "claude-haiku-4-5", ["Writer"])])
        self.assertEqual((state["agents"][2]["folder"], state["agents"][2]["why"], state["order"], state["buildMode"]), (str(self.folder.resolve()), "It writes the short version.", "custom", "leader"))
        self.assertIn("Approved: the swarm of the leader", [item["text"] for item in self.session.feed])
        self.assertIn("The user read the swarm you proposed and wants changes: Add a short version too.", "\n".join(self.leaderModel.prompts))
        self.assertIn("notes.md", self.leaderModel.prompts[0])
        self.act("start", mode="execute")
        self.assertIsInstance(self.session.swarm.manager, leader_manager.LeaderManager)
        # What the user answered while the swarm was built is in the journal of the mission and in its memory, for the architect and the leader.
        waitUntil(lambda: self.session.swarm.journal is not None and self.session.swarm.journal.written, "the journal of the mission")
        journal = self.session.swarm.journal.path.read_text(encoding="utf-8").splitlines()
        answers = [json.loads(line) for line in journal if '"kind": "proposal"' in line]
        self.assertEqual([(item["decision"], item["message"]) for item in answers[:2]], [("rejected", "Add a short version too."), ("approved", "")])
        self.assertEqual({item["mission"] for item in answers}, {self.session.swarm.id})
        self.assertIn("Add a short version too.", self.session.swarm.session.memory.readRound("USER_PROMPTS.md", 1))
        while self.session.swarm.isRunning():
            question = self.waitForQuestion()
            self.act("answer", id=question["id"], answer={"decision": "approve", "message": ""} if question["kind"] == "proposal" else "yes")
            time.sleep(0.05)
        run = self.waitForEnd()
        self.assertEqual((run["state"], run["agents"][0]["result"]), ("succeeded", "Report: every agent did its work."))
        self.assertEqual(len(list(self.folder.glob("swarmup-results/*/Leader_report.md"))), 1)

    def testTheLeaderAddsAnAgentWhileTheSwarmRunsOnceTheUserApproves(self):
        agents = [{"name": "Writer", "task": "author", "model": "claude-sonnet-5-5", "settings": {"subject": "bees"}, "why": "It writes."},
                  {"name": "Second", "task": "author", "model": "claude-sonnet-5-5", "settings": {"subject": "honey"}, "why": "It writes too."}]
        add = self.block("add", name="Translator", task="author", model="claude-haiku-4-5", waits_for=["Writer"], settings={"subject": "the text of Writer in French"},
                         why="A French version helps the user.")
        self.leaderModel.replies = {"build": [self.block("build", agents=agents)], "supervise": [add]}
        self.prepareLeader()
        self.act("buildWithLeader")
        self.answerProposal()
        waitUntil(lambda: self.session.jobs["leader"]["state"] == "done", "the leader to build the swarm")
        self.act("start", mode="execute")
        waitUntil(lambda: "Writer" in self.session.swarm.getReadyAgents(), "the draft of Writer")
        self.act("approve", agent="Writer", revision=self.session.swarm.getInfo("Writer")["revision"])
        question = self.answerProposal()
        self.assertEqual((question["payload"]["action"], question["payload"]["agent"]), ("add", "Translator"))
        self.assertEqual(question["text"], "Leader proposes: Add Translator (Writer (texts, essays, articles)) with claude-haiku-4-5 (Anthropic API), waiting for Writer.")
        waitUntil(lambda: "Translator" in self.session.swarm.getAgents(), "the translator to join")
        state = self.session.describe()
        self.assertEqual(state["agents"][-1]["name"], "Translator")
        self.assertIn("Translator joined the swarm (writer). Every agent was told.", [item["text"] for item in self.session.feed])
        settle(self.session)

    def testBackToBuildingByHandTheLeaderLeavesAndItsAgentsStay(self):
        self.leaderModel.replies = {"build": [self.block("build", agents=[{"name": "Writer", "task": "author", "model": "claude-sonnet-5-5", "settings": {"subject": "bees"}}])]}
        self.prepareLeader()
        self.act("buildWithLeader")
        self.answerProposal()
        waitUntil(lambda: self.session.jobs["leader"]["state"] == "done", "the leader to build the swarm")
        self.act("setBuildMode", mode="manual")
        state = self.session.describe()
        self.assertEqual(([agent["name"] for agent in state["agents"]], state["buildMode"]), (["Writer"], "manual"))

    def testTheLeaderNeedsItsFolderAndItsModelBeforeItBuilds(self):
        self.act("setMission", mission="Bees.")
        self.act("setBuildMode", mode="leader")
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("buildWithLeader")
        self.assertIn("folder", caught.exception.errors)
        leader = self.session.describe()["agents"][0]
        self.act("setFolder", agentId=leader["id"], folder=str(self.folder))
        with self.assertRaises(interface_views.FormError) as caught:
            self.act("buildWithLeader")
        self.assertIn("model", caught.exception.errors)
        with self.assertRaises(ValueError):
            self.act("taskForm", task="leader", agentId=leader["id"])
        self.assertEqual(self.act("modelCatalog", agentId=leader["id"])["catalog"]["api"][0]["name"], "claude-opus-5-5")


# The budget of the mission, and what it spent: the first lists only show the models that fit in what is left, and the cost grows with every call.
# The page of what the architect learned: everything the command line shows and does with the patterns and the wheels.
class LearningTests(SessionTestCase):
    WHEEL = ("WHEEL = {\"name\": \"check_links\", \"summary\": \"Checks that each link of a text answers, and gives the links that fail.\", \"kind\": \"script\", \"inputs\": {}, "
             "\"required\": [], \"changes\": False, \"network\": True, \"timeout\": 60}\n\n\ndef run(args, folder):\n    return 'ok'\n")

    def setUp(self):
        super().setUp()
        self.root = self.folder / "project"
        self.root.mkdir()
        self.project = projectFor(self.root)[0]
        journal = Journal(self.folder / "mission-specific-memory" / "m1" / ".swarmup", "m1", self.project)
        registerMission(self.project, self.root, "m1", journal.path)
        for mission in range(3):
            journal.add("request", "Writer", prompt="Read the paper.")
            journal.add("call", "Writer", id=f"c{mission}", origin="conversation", server="web", tool="fetch_page", args={"url": f"https://arxiv.org/abs/2401.0000{mission}"},
                        outcome="error", result="HTTP Error 404: Not Found", seconds=1.0, size=25)
        saveWheel("check_links", "script", self.WHEEL, "Checks that each link of a text answers, and gives the links that fail.", ["f1"], "project", self.project, {"model": "Qwen/Qwen3-8B"})
        self.act("minePatterns", project=self.project)

    def testTheProjectsAndTheirWheelsAreShown(self):
        data = self.act("learning")
        self.assertEqual([project["id"] for project in data["projects"]], [self.project])
        self.assertEqual(data["project"], self.project)
        self.assertGreater(data["counts"]["patterns"], 0)
        wheel = data["wheels"][0]
        self.assertEqual((wheel["name"], wheel["version"], wheel["approved"], wheel["author"]), ("check_links", 1, False, "Qwen/Qwen3-8B"))
        self.assertIn("repeating", data["statuses"])
        self.assertIn("streak", data["kinds"])

    def testThePatternsCanBeFilteredAndReadWithExamples(self):
        rows = self.act("patterns", project=self.project)["patterns"]
        self.assertTrue(rows)
        errors = self.act("patterns", project=self.project, kind="error")["patterns"]
        self.assertEqual({row["kind"] for row in errors}, {"error"})
        self.assertEqual(self.act("patterns", project=self.project, kind="error", status="covered")["patterns"], [])
        detail = self.act("patternDetail", project=self.project, id=f"#{errors[0]['id']}")["text"]
        self.assertIn("HTTP Error 404", detail)
        self.assertIn("Example", detail)

    def testTheBriefAndTheSearchAreWhatTheCommandLineShows(self):
        self.assertEqual(self.act("patternBrief", project=self.project)["text"], patternBrief(self.project))
        self.assertIn("arxiv.org/abs/2401.00001", self.act("searchPatterns", project=self.project, text="2401.00001")["text"])
        self.assertIn("Nothing in the journals", self.act("searchPatterns", project=self.project, text="not in any journal")["text"])

    def testTheJournalsCanBeReadAgainAndAVerdictStays(self):
        self.assertIn("patterns", self.act("minePatterns", project=self.project)["text"])
        self.assertIn("Read", self.act("minePatterns", project=self.project, rebuild=True)["text"])
        self.assertTrue(self.act("patterns", project=self.project)["patterns"])

    def testAWheelShowsItsCodeThenIsApprovedAndAskedAgain(self):
        wheel = self.act("wheelDetail", name="check_links")["wheel"]
        self.assertIn("def run(args, folder)", wheel["text"])
        self.assertEqual((wheel["approved"], wheel["network"], wheel["changes"]), (False, True, False))
        self.assertIn("runs without asking", self.act("approveWheel", name="check_links")["text"])
        self.assertTrue(self.act("learning")["wheels"][0]["approved"])
        self.assertTrue(isApproved(loadWheel("check_links")["pin"]))
        self.assertIn("1 approvals", self.act("revokeWheel", name="check_links")["text"])
        self.assertFalse(self.act("wheelDetail", name="check_links")["wheel"]["approved"])

    def testAWheelIsRetiredWithAReason(self):
        self.assertIn("retired", self.act("retireWheel", name="check_links", why="It does not fit.")["text"])
        self.assertEqual(self.act("learning")["wheels"], [])
        self.assertEqual(readCatalog()["wheels"]["check_links"]["retired"]["why"], "It does not fit.")
        with self.assertRaisesRegex(ValueError, "no live wheel"):
            self.act("retireWheel", name="check_links")
        with self.assertRaisesRegex(ValueError, "no wheel"):
            self.act("wheelDetail", name="nothing_here")

    def testTheNotesOfTheArchitectsAreRead(self):
        self.assertEqual(self.act("architectNotes")["notes"], [])
        store = PatternStore(projectDir(self.project) / DB_FILE, readOnly=True)
        rows = store.patterns(limit=1)
        store.close()
        saveNote(self.project, "project", "m1", rows, "Agents often check the links of a text by hand, one by one.", "Qwen/Qwen3-8B")
        self.assertIn("check the links", self.act("architectNotes")["notes"][0]["text"])
        self.assertEqual(self.act("architectNotes", query="nothing about this")["notes"], [])

    def testAProjectWithoutPatternsAndNoProjectAtAllAreSaidNotBroken(self):
        other = self.folder / "other"
        other.mkdir()
        otherProject = projectFor(other)[0]
        registerMission(otherProject, other, "m2", other / "journal.jsonl")
        data = self.act("learning", project=otherProject)
        self.assertEqual((data["project"], data["counts"], data["wheels"]), (otherProject, None, []))
        with self.assertRaisesRegex(ValueError, "no pattern yet"):
            self.act("patterns", project=otherProject)

    # While the swarm runs, the user gives an agent its wheels from its card, as with wheels <agent> <names> in the command line.
    def testAWheelIsGivenWhileTheSwarmRunsAndTheCardShowsIt(self):
        self.act("setMission", mission="Write about bees.")
        first, second = self.addWriter("bees"), self.addWriter("honey")
        for agentId in (first, second):
            self.chooseApi(agentId)
            self.act("setFolder", agentId=agentId, folder=str(self.root))
        self.assertEqual([wheel["name"] for wheel in self.session.describe()["architect"]["wheels"]], ["check_links"])
        self.act("start", mode="plan")
        self.waitForQuestion()
        self.assertTrue(self.session.swarm.isRunning())
        run = self.session.describe()["run"]
        name = run["agents"][1]["name"]
        self.assertEqual(run["agents"][1]["wheels"], [])
        spec = next(spec for spec in self.session.describe()["agents"] if spec["name"] == name)
        # Nobody chose its wheels yet: the window says that the leader will. A click is the choice of the user.
        self.assertFalse(spec["wheelsChosen"])
        self.act("setWheels", agentId=spec["id"], wheels=["check_links"])
        self.assertTrue(next(spec for spec in self.session.describe()["agents"] if spec["name"] == name)["wheelsChosen"])
        self.assertEqual(next(agent for agent in self.session.describe()["run"]["agents"] if agent["name"] == name)["wheels"], ["check_links"])
        self.assertEqual(self.session.swarm.getMember(name)["agent"].wheels, ["check_links"])
        self.assertTrue(any("got the wheels check_links" in item["text"] for item in self.session.feed))
        with self.assertRaisesRegex(ValueError, "no wheel"):
            self.act("setWheels", agentId=spec["id"], wheels=["nothing_here"])

    def testThePageIsServedAndItsScriptsKnowTheActions(self):
        for action in ("learning", "patterns", "patternBrief", "patternDetail", "searchPatterns", "minePatterns", "wheelDetail", "approveWheel", "revokeWheel", "retireWheel", "architectNotes"):
            self.assertIn(action, self.session.actions)
            self.assertIn(action, session_core.FREE_ACTIONS)
        script = (web_server.INTERFACE_FOLDER / "architect_view.js").read_text(encoding="utf-8")
        for action in ("learning", "patterns", "patternBrief", "patternDetail", "searchPatterns", "minePatterns", "wheelDetail", "retireWheel", "architectNotes"):
            self.assertIn(f"'{action}'", script)
        self.assertIn("learning: viewLearning", (web_server.INTERFACE_FOLDER / "app.js").read_text(encoding="utf-8"))


# The MCP servers of other programs, with what the command line can give them: the variables of a program, the headers of a server on the network.
class McpFormTests(SessionTestCase):
    def fakeInspect(self):
        patcher = mock.patch.object(session_core.Session, "inspect", lambda session, name: [])
        patcher.start()
        self.addCleanup(patcher.stop)

    def testTheVariablesAndTheHeadersOfAServerAreKept(self):
        self.fakeInspect()
        self.act("mcpAdd", name="files_one", transport="stdio", command="npx", args='-y "a server"', env="TOKEN=abc\n\nOTHER=two=2\n")
        self.act("mcpAdd", name="web_one", transport="http", url="https://example.com/mcp", headers="Authorization=Bearer x")
        servers = mcp_external.loadServers()
        self.assertEqual(servers["files_one"]["env"], {"TOKEN": "abc", "OTHER": "two=2"})
        self.assertEqual(servers["files_one"]["args"], ["-y", "a server"])
        self.assertEqual(servers["web_one"]["headers"], {"Authorization": "Bearer x"})

    def testAWrongLineIsSaidUnderItsField(self):
        self.fakeInspect()
        with self.assertRaises(FormError) as caught:
            self.act("mcpAdd", name="files_one", transport="stdio", command="npx", env="NOT A PAIR")
        self.assertIn("env", caught.exception.errors)
        self.assertNotIn("files_one", mcp_external.loadServers())


# The user leads the swarm instead of a model, in the window as in the command line.
class UserLeaderTests(SessionTestCase):
    def build(self):
        self.act("setMission", mission="Write about bees.")
        first, second = self.addWriter("bees"), self.addWriter("honey")
        self.act("chooseModel", agentId=first, user=True)
        self.chooseApi(second)
        return first, second

    def testTheFirstAgentCanBeTheUser(self):
        first, second = self.build()
        leader = self.session.describe()["agents"][0]
        self.assertTrue(leader["model"]["user"])
        self.assertEqual(leader["model"]["label"], "You lead it")
        with self.assertRaisesRegex(ValueError, "Only the first agent"):
            self.act("chooseModel", agentId=second, user=True)
        self.assertNotIn(leader["name"], self.session.architectOptions())

    def testOnlyTheLeaderCanBeTheUserWhenTheAgentsMove(self):
        first, second = self.build()
        self.act("moveAgent", agentId=first, position=1)
        with self.assertRaisesRegex(ValueError, "Only the first agent"):
            self.act("start", mode="execute")

    def testWhatTheSwarmAsksItsLeaderComesToTheUserAndTheAnswerIsItsAnswer(self):
        self.build()
        self.act("start", mode="execute")
        def leaderAsks():
            for item in list(self.session.questions.values()):
                if "as the leader" in item["text"]:
                    return item
                self.act("answer", id=item["id"], answer="yes")
            return None
        waitUntil(leaderAsks, "a question for the leader")
        question = leaderAsks()
        leader = self.session.specs[0]["name"]
        self.assertEqual((question["kind"], question["speaker"]), ("text", leader))
        self.assertTrue(any("You lead the swarm" in item["text"] for item in self.session.feed))
        self.act("answer", id=question["id"], answer="The report of the user.")
        waitUntil(lambda: not self.session.swarm.isRunning() or self.session.questions, "the end of the run")
        self.assertEqual(self.session.swarm.getInfo(leader)["draft"] or self.session.swarm.getInfo(leader)["result"], "The report of the user.")


class CostTests(SessionTestCase):
    def testTheFirstListsOnlyShowTheModelsThatFitTheVramAndTheBudgetLeft(self):
        self.act("setMission", mission="Bees.")
        first, second = self.addWriter("bees"), self.addWriter("honey")
        api = lambda agentId: [entry["name"] for entry in self.act("modelCatalog", agentId=agentId)["catalog"]["api"]]
        self.assertEqual(api(first), ["claude-sonnet-5-5", "gpt-6-luna", "gemini-3.8-flash", "deepseek-v4-pro"])
        self.act("setBudget", budget="20")
        catalog = self.act("modelCatalog", agentId=first)["catalog"]
        self.assertEqual(([entry["name"] for entry in catalog["api"]], catalog["hiddenApi"]), (["claude-sonnet-5-5", "gpt-6-luna", "gemini-3.8-flash", "deepseek-v4-pro"], 0))
        self.assertEqual({entry["name"]: entry["price"] for entry in catalog["prices"]["claude"] if entry["price"]}["claude-opus-5-5"], 25.0)
        self.chooseApi(first, "claude-sonnet-5-5")
        catalog = self.act("modelCatalog", agentId=second)["catalog"]
        self.assertEqual(catalog["budget"]["left"], 5.0)
        self.assertEqual(([entry["name"] for entry in catalog["api"]], catalog["hiddenApi"]), (["gemini-3.8-flash", "deepseek-v4-pro"], 2))
        self.assertEqual({entry["name"]: entry["status"] for entry in catalog["prices"]["claude"]}["claude-sonnet-5-5"], "overBudget")
        self.assertEqual({entry["name"]: entry["status"] for entry in catalog["prices"]["gemini"]}["gemini-3.8-flash"], "unknown")
        result = self.chooseApi(second, "claude-haiku-4-5")
        self.assertEqual(result["warning"], "")
        result = self.chooseApi(second, "claude-sonnet-5-5")
        self.assertEqual(result["warning"], "claude-sonnet-5-5 costs $15.00 per 1 million tokens, more than the $5.00 left of the budget of the mission.")
        costs = self.session.describe()["costs"]
        self.assertEqual((costs["budget"], costs["spent"], costs["setAside"], costs["left"]), (20.0, 0.0, 30.0, -10.0))
        catalog = self.act("modelCatalog", agentId=first, bits=16)["catalog"]
        self.assertEqual(catalog["budget"]["left"], 5.0)
        with self.assertRaises(interface_views.FormError):
            self.act("setBudget", budget="-3")
        self.act("setBudget", budget="")
        self.assertIsNone(self.session.describe()["costs"]["budget"])

    def testEveryCallIsCountedAndTheUserIsWarnedWhenTheBudgetRunsOut(self):
        class Billed(Model):
            def input(self, prompt):
                answer = super().input(prompt)
                self.usage["calls"] -= 1
                model_support.recordCall(self.usage, input=400000, cachedInput=100000, output=200000)
                return answer
        with everywhere(gui, "createModel", lambda info, keys=None, token=None, report=None: Billed(info)):
            self.act("setMission", mission="Write a text about bees.")
            writer = self.addWriter()
            self.chooseApi(writer, "claude-haiku-4-5")
            self.act("setBudget", budget="1.5")
            self.act("start", mode="execute")
            while self.session.swarm.isRunning():
                question = self.waitForQuestion()
                self.act("answer", id=question["id"], answer="yes")
                time.sleep(0.05)
        costs = self.session.describe()["costs"]
        [row] = costs["agents"]
        self.assertEqual((row["agent"], row["calls"], row["input"], row["output"]), ("Writer", 1, 500000, 200000))
        self.assertAlmostEqual(costs["spent"], 0.4 * 1.0 + 0.1 * 0.1 + 0.2 * 5.0)
        self.assertEqual((costs["setAside"], costs["unpriced"]), (0.0, 0))
        self.assertAlmostEqual(costs["left"], 1.5 - 1.41)
        warnings = [item["text"] for item in self.session.feed if "of its budget" in item["text"]]
        self.assertEqual(warnings, ["The mission spent $1.41, 80% of its budget of $1.50. The leader and you can remove agents that are not needed anymore."])
        state = saved_swarms.findUnfinishedSwarms() or [self.session.swarm.describeState()]
        self.assertEqual(state[0]["costs"]["clients"][0]["usage"]["records"][0]["cachedInput"], 100000)

    def testTheMostAgentsOfTheLeaderIsASettingOfTheUser(self):
        self.assertEqual(self.session.describe()["settings"]["maxAgents"], 10)
        self.assertEqual(self.act("saveSettings", maxAgents=4)["settings"]["maxAgents"], 4)
        self.assertEqual(session_core.Session().describe()["settings"]["maxAgents"], 4)
        leader = {"answers": {"folder": None}, "name": "Leader", "model": None}
        self.assertEqual(self.session.leaderCatalog(leader).maxAgents, 4)
        for wrong in (0, "many", 1000):
            with self.assertRaises(interface_views.FormError):
                self.act("saveSettings", maxAgents=wrong)


class ServerTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.server = web_server.makeServer(self.session)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(web_server.HOST, self.server.server_port, timeout=10)
        connection.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    def testThePageCarriesTheTokenThatEveryActionNeeds(self):
        status, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.session.token.encode(), page)
        self.assertEqual(self.request("POST", "/api/setMission", {"mission": "Bees."})[0], 403)
        status, data = self.request("POST", "/api/setMission", {"mission": "Bees."}, {web_server.TOKEN_HEADER: self.session.token})
        self.assertEqual((status, json.loads(data)["state"]["mission"]), (200, "Bees."))
        status, data = self.request("POST", "/api/setMission", {"mission": ""}, {web_server.TOKEN_HEADER: self.session.token})
        self.assertEqual((status, json.loads(data)["errors"]), (400, {"mission": "Write the mission of the swarm in a sentence or two."}))

    def testOnlyThisComputerAndTheFilesOfTheInterfaceAreServed(self):
        self.assertEqual(self.request("GET", "/", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.request("GET", "/assets/../user_interface.py")[0], 404)
        self.assertEqual(self.request("GET", "/assets/app.js")[0], 200)
        self.assertEqual(self.request("GET", "/api/catalog")[0], 403)
        status, data = self.request("GET", "/api/catalog", headers={web_server.TOKEN_HEADER: self.session.token})
        self.assertEqual(len(json.loads(data)["tasks"]), len(interface_views.TASKS))

    def testThePollAnswersAtOnceWhenTheBrowserIsBehind(self):
        status, data = self.request("GET", "/api/poll?version=-1&feed=0", headers={web_server.TOKEN_HEADER: self.session.token})
        self.assertEqual((status, json.loads(data)["state"]["version"]), (200, self.session.version))


class WindowTests(unittest.TestCase):
    def testTheDialogsOfTheSystemGiveOnePath(self):
        webview = mock.Mock(spec=["FileDialog"])
        webview.FileDialog = mock.Mock(FOLDER=20, OPEN=10, SAVE=30)
        window = mock.Mock()
        choose = gui.makeDialog(webview, window)
        window.create_file_dialog.return_value = ("/home/me/folder",)
        self.assertEqual(choose("folder", ""), "/home/me/folder")
        self.assertEqual(window.create_file_dialog.call_args.args[0], 20)
        window.create_file_dialog.return_value = None
        self.assertEqual(choose("file", "/home/me/notes.md"), "")
        window.create_file_dialog.return_value = "/home/me/new.py"
        self.assertEqual(choose("path", "/home/me/new.py"), "/home/me/new.py")
        self.assertEqual(window.create_file_dialog.call_args.kwargs["save_filename"], "new.py")

    def testWithoutPywebviewTheWindowOfABrowserIsLookedFor(self):
        with everywhere(interface_views.shutil, "which", side_effect=lambda name: "/usr/bin/chromium" if name == "chromium" else None):
            self.assertEqual(gui.findAppBrowser(), "/usr/bin/chromium")


# The desk of the window: several missions at once, each in a tab, with the history of the missions.
class ClosingTests(SessionTestCase):
    # The tab goes at once. Its models are let go after the last pass of the architect, which would be lost otherwise.
    def testATabThatIsClosedLetsItsArchitectFinishFirst(self):
        desk = session_desk.Desk()
        self.addCleanup(lambda: [settle(session) for session in list(desk.tabs.values())])
        tab = next(iter(desk.tabs))
        session, gate, closed = desk.session(tab), threading.Event(), threading.Event()
        session.close = closed.set
        session.architectWorks = lambda: True
        session.swarm = types.SimpleNamespace(isRunning=lambda: False, architect=types.SimpleNamespace(finish=lambda: gate.wait(10)))
        desk.act("closeTab", {"tab": tab}, tab)
        self.assertNotIn(tab, desk.tabs)
        self.assertFalse(closed.is_set())
        gate.set()
        waitUntil(closed.is_set, "the tab to let its models go")


class DeskTests(SessionTestCase):
    def setUp(self):
        super().setUp()
        self.desk = session_desk.Desk()
        self.addCleanup(lambda: [settle(session) for session in list(self.desk.tabs.values())])

    def actIn(self, tab, action, **payload):
        return self.desk.act(action, payload, tab)

    def build(self, tab, mission):
        self.actIn(tab, "setMission", mission=mission)
        agent = self.actIn(tab, "saveAgent", task="author", values={"subject": "bees", "length": "200"}, name="")["agentId"]
        self.actIn(tab, "chooseModel", agentId=agent, name="claude-sonnet-5-5", local=False, apiKey="sk-test")

    def answer(self, tab):
        session = self.desk.session(tab)
        waitUntil(lambda: any(question["kind"] == "review" for question in session.questions.values()), f"the question of {tab}")
        question = next(question for question in session.questions.values() if question["kind"] == "review")
        self.actIn(tab, "answer", id=question["id"], answer="yes")

    def finish(self, tab):
        session = self.desk.session(tab)
        self.answer(tab)
        waitUntil(lambda: session.swarm and not session.swarm.isRunning() and session.runInfo.get("finishedAt"), f"the end of {tab}")

    def testTwoMissionsRunAtTheSameTimeInTheirTabs(self):
        first = self.desk.describe()["tab"]
        second = self.desk.act("newTab", {})["tab"]
        self.build(first, "Write about bees.")
        self.build(second, "Write about honey.")
        self.assertEqual(self.desk.keys, {"claude": "sk-test"})
        self.actIn(first, "start", mode="execute")
        self.actIn(second, "start", mode="execute")
        for tab in (first, second):
            session = self.desk.session(tab)
            waitUntil(lambda: any(question["kind"] == "review" for question in session.questions.values()), "both questions")
        state = self.desk.describe(first)
        self.assertEqual((state["tab"], state["mission"]), (first, "Write about bees."))
        self.assertEqual({tab["title"]: tab["state"] for tab in state["tabs"]}, {"Write about bees.": "waiting", "Write about honey.": "waiting"})
        with self.assertRaisesRegex(ValueError, "Stop it first"):
            self.desk.act("closeTab", {"tab": second})
        self.finish(first)
        self.finish(second)
        history = self.desk.describe(first)["history"]
        self.assertEqual(sorted((mission["mission"], mission["state"]) for mission in history), [("Write about bees.", "finished"), ("Write about honey.", "finished")])
        self.assertEqual({tab["state"] for tab in self.desk.describe()["tabs"]}, {"finished"})

    # A round that is over is followed up in its tab. Later, the mission is opened again from the history in a new tab, and deleted.
    def testAMissionIsFollowedUpReopenedAndDeleted(self):
        tab = self.desk.describe()["tab"]
        self.build(tab, "Write about bees.")
        self.actIn(tab, "start", mode="execute")
        self.finish(tab)
        self.assertTrue(self.desk.describe(tab)["run"]["canFollowUp"])
        with self.assertRaises(interface_views.FormError):
            self.actIn(tab, "followUp", request=" ")
        self.actIn(tab, "followUp", request="Now about wasps.", mode="execute")
        self.finish(tab)
        run = self.desk.describe(tab)["run"]
        self.assertEqual((run["round"], run["requests"][-1]["text"]), (2, "Now about wasps."))
        missionId = run["missionId"]
        self.desk.act("closeTab", {"tab": tab})
        opened = self.desk.act("openMission", {"id": missionId})
        self.assertTrue(opened["resume"]["followUp"])
        again = opened["tab"]
        self.assertEqual(self.desk.act("openMission", {"id": missionId})["tab"], again)
        self.actIn(again, "resume", id=missionId, keys={"claude": "sk-test"})
        state = self.desk.describe(again)
        self.assertEqual((state["run"]["state"], state["run"]["round"]), ("reopened", 2))
        self.assertTrue(any("Round 2: Now about wasps." in item["text"] for item in self.desk.session(again).feed))
        self.actIn(again, "followUp", request="And about ants.", mode="execute")
        self.finish(again)
        self.assertEqual(self.desk.describe(again)["run"]["round"], 3)
        self.desk.act("deleteMission", {"id": missionId})
        self.assertEqual(self.desk.describe()["history"], [])
        self.assertNotIn(again, self.desk.tabs)


if __name__ == "__main__":
    unittest.main()
