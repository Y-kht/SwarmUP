# The transfer server: exact copies of files, folders and blocks of text, also from one place to another (agent_transfer.py does the work).
from agent_tools import hasSession, onToolbox
from mcp_kit import ServerSpec, ToolSpec
from server_files import PATH, REASON


VERSION = "1.1.0"
LINE = {"type": "integer"}
CLIP = {"type": "string", "description": "The name of the clipboard, main by default."}

TOOLS = [
    ToolSpec("copy_path", "Copy a file or a folder with everything in it, exactly, also from one place to another: for example from your folder to @temp, "
             "to work on a copy or keep a backup, and back. A target that is an existing folder receives the copy inside it. An existing file is replaced "
             "only with overwrite. A copy into your folder waits for the user, and can be put back.",
             {"source": PATH, "target": PATH, "overwrite": {"type": "boolean", "description": "True: replace a file that is already at target."}, "reason": REASON}, ["source", "target"],
             run=onToolbox("copy_path"), destructive=True),
    ToolSpec("copy_text", "Copy a block of text into one of your clipboards, exactly: lines start_line to end_line of a file (both included; the whole file "
             "without them), or the text you give. Use it instead of typing a long text again. It changes no file.",
             {"path": PATH, "start_line": {**LINE, "description": "The first line to copy, 1 for the first line of the file."},
              "end_line": {**LINE, "description": "The last line to copy, included."}, "text": {"type": "string", "description": "A text to copy, instead of lines of a file."}, "clip": CLIP},
             run=onToolbox("copy_text"), readOnly=True, when=hasSession),
    ToolSpec("paste_text", "Paste a clipboard into a text file, exactly: before the line at_line, after the passage after_text, in place of the passage "
             "replace_text (found once), or at the end (at_end, also to create a file). Give exactly one of them. A paste into your folder waits for the user.",
             {"path": PATH, "clip": CLIP, "at_line": {**LINE, "description": "Paste before this line, 1 for the first line."},
              "after_text": {"type": "string", "description": "Paste right after this passage of the file, found once."},
              "replace_text": {"type": "string", "description": "Paste in place of this passage of the file, found once."},
              "at_end": {"type": "boolean", "description": "True: paste at the end of the file, which is created if it does not exist."}, "reason": REASON}, ["path"],
             run=onToolbox("paste_text"), destructive=True, when=hasSession),
    ToolSpec("list_clips", "List your clipboards, with their size and their first line.", run=onToolbox("list_clips"), readOnly=True, idempotent=True, when=hasSession),
]

SERVER = ServerSpec("transfer", VERSION, "Exact copies of files, folders and blocks of text.", TOOLS)
