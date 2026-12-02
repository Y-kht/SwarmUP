# The model clients are the agents of the loops, and the adapters of their models (model_adapters.py): converse(system, messages, tools, onText)
# is one step of the core loop of an agent (agent_conversation.py), with the tools of the MCP servers of SwarmUP, and input(prompt) answers one
# prompt. ApiModel asks the API of a provider with its official library (anthropic for Claude, openai for GPT and for the OpenAI-compatible
# APIs of Gemini and DeepSeek). LocalModel runs a model of Hugging Face on the GPUs of the user with transformers. They translate the messages
# and the tools into those of their provider (model_messages.py), and its answer back into text and calls of tools (call_reader.py).
# The libraries are only imported when a model is used, so a user who only needs one kind of model does not install the others.
# The Hugging Face cache is the folder of the HF_HOME environment variable, so the user chooses where the models are stored.
# The coding agents are in coding_agents.py and codex_agent.py, and what every client needs in model_support.py.
import gc
import os
import re
import threading
import weakref

from call_formats import answerText, ownTurn
from call_reader import apiCall, readCutCalls, readToolCalls  # noqa: F401
from codex_agent import CodexModel
from coding_agents import ClaudeCodeModel
from harness_utils import isOnline
from model_messages import claudeBlock, claudeMessages, explainApiError, localMessages, openAiMessages, readOpenAiUsage, readResponsesUsage, responsesInput
from model_support import API_LIBRARIES, ModelConnectionError, ModelError, ModelMemoryError, getApiKey, importLibrary, isDownloaded, recordCall
from models_library import API_KEYS, isGated


BASE_URLS = {"claude": None, "gpt": None, "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/", "deepseek": "https://api.deepseek.com"}
API_RETRIES = 2
ACCEPTED_ENCODINGS = "gzip, deflate"
CLAUDE_MAX_TOKENS = 32000
# A long text in one call of a tool must fit: a review of 3000 words is about 4500 tokens. It only costs time, and only when the model writes that much.
LOCAL_MAX_TOKENS = 16384
# The tokens that end a turn of a model. Some models do not name theirs in their configuration (Qwen3.5 stops only at <|endoftext|>): they went
# on after <|im_end|> in a real run, wrote a turn of the user with the result of a tool, and called again. A model stops at those it has.
END_OF_TURN = ("<|im_end|>", "<|eot_id|>", "<|eom_id|>", "<end_of_turn>", "<turn|>", "<|endoftext|>", "<|end_of_text|>", "</s>", "<|return|>", "<|call|>")
STREAM_ATTEMPTS = 2


# An API like the one of OpenAI can answer with no choice at all (Gemini does when it blocks an answer): it is said in words, not as an error of Python.
def firstChoice(response, name):
    choices = getattr(response, "choices", None) or []
    if not choices or getattr(choices[0], "message", None) is None:
        raise ModelError(f"{name} gave no answer to this request. Try again, or choose another model for this agent.")
    return choices[0]


class ApiModel:
    def __init__(self, provider, name, apiKey):
        self.provider = provider
        self.name = name
        self.apiKey = apiKey
        self.company = API_KEYS[provider]["company"]
        self.usage = {"calls": 0, "input": 0, "output": 0}
        self.client = None
        self.lock = threading.Lock()
        # Claude needs the conversation to stay exactly as it was, for its cache: its old messages are never shortened (see Conversation.shorten).
        self.canShorten = provider != "claude"
        # Claude gives its text while it writes it, and a stop of the swarm ends it there (cancel). The other APIs give their answer at once.
        self.streams = provider == "claude"
        self.stopping = threading.Event()

    # The answers are only asked compressed with gzip or deflate (ACCEPTED_ENCODINGS). Without it, the HTTP library of the providers asks for
    # Brotli when a brotli package is installed, and an old one (before 1.2, common in conda environments) makes every answer fail to decode.
    def connect(self):
        library = importLibrary(API_LIBRARIES[self.provider])
        if self.client is None:
            options = {"api_key": self.apiKey, "max_retries": API_RETRIES, "default_headers": {"Accept-Encoding": ACCEPTED_ENCODINGS}}
            if BASE_URLS[self.provider]:
                options["base_url"] = BASE_URLS[self.provider]
            self.client = (library.Anthropic if self.provider == "claude" else library.OpenAI)(**options)
        return library

    def addUsage(self, **tokens):
        with self.lock:
            recordCall(self.usage, **tokens)

    # Claude is asked with a stream and not with a single request, because a long answer would hit the time limit of a single request.
    # A refusal is a normal answer of the API (HTTP 200), so it is checked before the text is read. Thinking blocks are not part of the answer.
    def askClaude(self, prompt, onText=None):
        message = self.streamClaude(onText, messages=[{"role": "user", "content": prompt}])
        return "".join(block.text for block in message.content if block.type == "text")

    # A streamed answer can carry a call whose arguments cannot be read (they are streamed as they are written): it is asked once more.
    def streamClaude(self, onText=None, **options):
        for attempt in range(STREAM_ATTEMPTS):
            try:
                with self.client.messages.stream(model=self.name, max_tokens=CLAUDE_MAX_TOKENS, **options) as stream:
                    for text in getattr(stream, "text_stream", None) or []:
                        if self.stopping.is_set():
                            raise ModelError(f"{self.name} was stopped while it wrote.")
                        if onText is not None:
                            onText(text)
                    message = stream.get_final_message()
                break
            except ValueError:
                if attempt + 1 == STREAM_ATTEMPTS:
                    raise ModelError(f"{self.name} wrote a call of a tool that could not be read, twice. Try again, or choose another model.") from None
        usage = message.usage
        self.addUsage(input=usage.input_tokens, cachedInput=getattr(usage, "cache_read_input_tokens", 0), cacheWrite=getattr(usage, "cache_creation_input_tokens", 0),
                      output=usage.output_tokens)
        if message.stop_reason == "refusal":
            category = getattr(message.stop_details, "category", None)
            raise ModelError(f"{self.name} declined this request ({category or 'no reason given'}). Choose another model for this agent, or change what it is asked.")
        return message

    def converseClaude(self, system, messages, tools, onText=None):
        options = {"system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}], "messages": claudeMessages(messages), "cache_control": {"type": "ephemeral"}}
        if tools:
            options["tools"] = [{"name": item["name"], "description": item["description"], "input_schema": item["parameters"], "eager_input_streaming": True} for item in tools]
        message = self.streamClaude(onText, **options)
        calls = [{"id": block.id, "name": block.name, "arguments": block.input} for block in message.content if block.type == "tool_use"]
        return {"text": "".join(block.text for block in message.content if block.type == "text"), "calls": calls, "raw": {"claude": [claudeBlock(block) for block in message.content]},
                "cut": message.stop_reason == "max_tokens"}

    def converseOpenAi(self, system, messages, tools, onText=None):
        options = {"model": self.name, "messages": openAiMessages(system, messages)}
        if tools:
            options["tools"] = [{"type": "function", "function": {"name": item["name"], "description": item["description"], "parameters": item["parameters"]}} for item in tools]
        response = self.client.chat.completions.create(**options)
        self.addUsage(**readOpenAiUsage(response.usage))
        choice = firstChoice(response, self.name)
        message = choice.message
        if getattr(message, "refusal", None) and not message.content and not message.tool_calls:
            raise ModelError(f"{self.name} declined this request: {message.refusal}")
        written = [item for item in message.tool_calls or [] if getattr(item, "function", None)]
        calls = [apiCall(item.id, item.function.name, item.function.arguments) for item in written]
        raw = {"role": "assistant", "content": message.content or ""}
        if written:
            raw["tool_calls"] = [item.model_dump(mode="json", exclude_none=True) for item in written]
        if getattr(message, "reasoning_content", None):
            raw["reasoning_content"] = message.reasoning_content
        return {"text": message.content or "", "calls": calls, "raw": {"openai": raw}, "cut": choice.finish_reason == "length"}

    # A GPT model of OpenAI that reasons can only call tools through the Responses API. Nothing is kept at OpenAI (store is False), so the
    # encrypted reasoning comes back with the answer, and goes with the conversation.
    def converseResponses(self, system, messages, tools, onText=None):
        options = {"model": self.name, "instructions": system, "input": responsesInput(messages), "store": False, "include": ["reasoning.encrypted_content"]}
        if tools:
            options["tools"] = [{"type": "function", "name": item["name"], "description": item["description"], "parameters": item["parameters"], "strict": False}
                                for item in tools]
        response = self.client.responses.create(**options)
        self.addUsage(**readResponsesUsage(response.usage))
        calls, texts, raw = [], [], []
        for item in response.output or []:
            raw.append(item.model_dump(mode="json", exclude_none=True))
            if item.type == "function_call":
                calls.append(apiCall(item.call_id, item.name, item.arguments))
            elif item.type == "message":
                texts += [part.text for part in item.content or [] if getattr(part, "type", "") == "output_text"]
                if any(getattr(part, "type", "") == "refusal" for part in item.content or []) and not texts:
                    raise ModelError(f"{self.name} declined this request.")
        return {"text": "".join(texts), "calls": calls, "raw": {"responses": raw}, "cut": response.status == "incomplete"}

    def askOpenAi(self, prompt):
        response = self.client.chat.completions.create(model=self.name, messages=[{"role": "user", "content": prompt}])
        self.addUsage(**readOpenAiUsage(response.usage))
        choice = firstChoice(response, self.name)
        if getattr(choice.message, "refusal", None) and not choice.message.content:
            raise ModelError(f"{self.name} declined this request: {choice.message.refusal}")
        return choice.message.content or ""

    def ask(self, work):
        library = self.connect()
        try:
            return work()
        except library.APIError as error:
            lost = isinstance(error, library.APIConnectionError)
            raise (ModelConnectionError if lost else ModelError)(explainApiError(library, error, self.company, self.name)) from error

    def input(self, prompt):
        return self.ask(lambda: self.askClaude(prompt) if self.provider == "claude" else self.askOpenAi(prompt))

    # One step of a conversation (agent_conversation.py): {"text", "calls", "raw", "cut"}. onText receives the text while the model writes it.
    def converse(self, system, messages, tools, onText=None):
        self.stopping.clear()
        talk = self.converseClaude if self.provider == "claude" else self.converseResponses if self.provider == "gpt" else self.converseOpenAi
        return self.ask(lambda: talk(system, messages, tools, onText))

    def cancel(self):
        self.stopping.set()


# A Hugging Face model on the GPUs. It is loaded when it is first asked something, one model at a time (a swarm has many),
# spread over all the GPUs. bits below 16 load it compressed (it needs bitsandbytes), and token is the Hugging Face token of gated models.
# report is a function that tells the user what takes time (the download and the loading of a big model take minutes).
# The memory of the GPU has more room now: the model tries again.
class RetryWithRoom(Exception):
    pass


class LocalModel:
    loading = threading.Lock()
    # One lock for each GPU: what a model writes needs memory beyond what it holds, so two models on one GPU write one after the other.
    gpus = {}
    # The models of this program, so one that runs out of memory can ask those that wait on its GPU to let theirs go.
    models = weakref.WeakSet()
    # A model on the GPUs of this computer: a swarm lets its memory go when its agent has finished (Swarm.release), and it loads again if needed.
    local = True
    # It gives its text while it writes it, and a stop of the swarm ends it there (cancel).
    streams = True

    # vram is the memory the model is expected to need (getModelInfo), so it can be put on one GPU that has room for it.
    def __init__(self, name, bits=16, token=None, report=None, maxNewTokens=LOCAL_MAX_TOKENS, vram=None):
        self.name = name
        self.bits = bits
        self.vram = vram
        self.token = token
        self.report = report or (lambda message: None)
        self.maxNewTokens = maxNewTokens
        self.usage = {"calls": 0, "input": 0, "output": 0}
        self.model = None
        self.tokenizer = None
        self.torch = self.transformers = None
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.promptTokens = self.written = 0
        self.footprint = None
        self.specials = (None, None, ())
        LocalModel.models.add(self)

    # True while the model holds memory of the GPUs (Swarm.getLoadedVram).
    @property
    def isLoaded(self):
        return self.model is not None

    # What the model holds now, while it is loaded: the GB of its weights, and the GPUs they are on (their numbers for PyTorch).
    @property
    def held(self):
        model = self.model
        if model is None:
            return {"gb": 0.0, "gpus": []}
        places = {str(place).rpartition(":")[2] for place in (getattr(model, "hf_device_map", None) or {"": getattr(model, "device", "")}).values()}
        return {"gb": self.footprint or self.vram or 0.0, "gpus": sorted(int(place) for place in places if place.isdigit())}

    def load(self):
        # Without this, a small allocation keeps a big block of the GPU reserved after unload: a model that let its memory go would still hold it.
        for variable in ("PYTORCH_ALLOC_CONF", "PYTORCH_CUDA_ALLOC_CONF"):
            os.environ.setdefault(variable, "expandable_segments:True")
        torch, transformers = importLibrary("torch"), importLibrary("transformers")
        importLibrary("accelerate")
        if not torch.cuda.is_available():
            raise ModelError("PyTorch does not see any GPU, so the model would run on the processor and be extremely slow. Install the CUDA version of PyTorch.")
        options = {"device_map": self.placement(torch), "token": self.token}
        if self.bits < 16:
            importLibrary("bitsandbytes")
            options["quantization_config"] = transformers.BitsAndBytesConfig(load_in_8bit=self.bits == 8, load_in_4bit=self.bits == 4,
                                                                             bnb_4bit_compute_dtype=torch.bfloat16)
        else:
            options["dtype"] = "auto"
        self.report(f"Loading {self.name} on the GPUs." + ("" if isDownloaded(self.name) else " The first time it is downloaded, which can take a long time."))
        self.tokenizer = transformers.AutoTokenizer.from_pretrained(self.name, token=self.token)
        try:
            self.model = transformers.AutoModelForCausalLM.from_pretrained(self.name, **options)
        except ValueError:
            multimodal = getattr(transformers, "AutoModelForImageTextToText", None)
            if multimodal is None:
                raise ModelError(f"{self.name} needs a newer version of transformers. Update it with: pip install -U transformers") from None
            self.model = multimodal.from_pretrained(self.name, **options)
        self.torch, self.transformers = torch, transformers
        self.checkPlacement()
        self.checkSpread()
        self.footprint = round(self.model.get_memory_footprint() / 1000000000, 1) if hasattr(self.model, "get_memory_footprint") else None
        self.report(f"{self.name} is ready.")

    # A model is put whole on the GPU with the most free memory when it fits there: it runs faster than spread over several GPUs, and it does
    # not depend on the GPUs passing data to each other. Otherwise the loader spreads it.
    def placement(self, torch):
        if not self.vram or torch.cuda.device_count() < 2:
            return "auto"
        free, index = max((torch.cuda.mem_get_info(index)[0] / 1000000000, index) for index in range(torch.cuda.device_count()))
        return {"": index} if free >= self.vram else "auto"

    # On some computers the GPUs cannot pass data to each other (a problem of the driver, often with the IOMMU): a model spread over them then
    # computes only zeros. One short pass finds it before the model writes nonsense or breaks the GPU.
    def checkSpread(self):
        places = {str(place) for place in (getattr(self.model, "hf_device_map", None) or {}).values()}
        if len(places) < 2:
            return
        inputs = self.tokenizer("Hello", return_tensors="pt").to(self.model.device)
        with self.torch.no_grad():
            logits = self.model(**inputs).logits.float()
        if bool(self.torch.isfinite(logits).all()) and float(logits.abs().max()) > 0:
            return
        self.model = self.tokenizer = None
        gc.collect()
        self.torch.cuda.empty_cache()
        raise ModelError(f"{self.name} had to be spread over several GPUs, and the GPUs of this computer do not pass data to each other correctly (a "
                         "problem of the driver, often of the IOMMU): it would only write nonsense. Choose a model that fits in one GPU, free one GPU for it, "
                         "or use a compressed model (4 or 8 bits).")

    # When other jobs fill the GPUs, the loader puts the part that does not fit on the processor (or the disk) without saying it. Such a model
    # is extremely slow, and its answers can break the GPU (an error of CUDA that only a restart clears), so it is refused at once.
    def checkPlacement(self):
        places = {str(place) for place in (getattr(self.model, "hf_device_map", None) or {}).values()}
        if places & {"cpu", "disk", "meta"}:
            self.model = self.tokenizer = None
            gc.collect()
            self.torch.cuda.empty_cache()
            raise ModelError(f"{self.name} does not fit in the memory of the GPUs that is free now: a part of it would run on the processor, which is "
                             "too slow and unstable. Other jobs may be using the GPUs. Wait until they free some memory, or choose a smaller model "
                             "(or a compressed one, in 4 or 8 bits).")

    def answer(self, prompt):
        with self.lock:
            return self.plainAnswer(self.generate([{"role": "user", "content": prompt}]))

    # A step of a conversation. The chat template of the model says if it knows tools; otherwise they are written in its system prompt.
    # The calls are read in the text as the model wrote it, with its special tokens: many families mark their calls with them.
    def dialogue(self, system, messages, tools, onText=None):
        with self.lock:
            self.ensureLoaded()
            native = bool(tools) and "tools" in str(self.tokenizer.chat_template or "")
            text = self.generate(localMessages(system, messages, tools, native), [{"type": "function", "function": item} for item in tools] if native else None, onText)
            cut = self.written >= self.maxNewTokens
        calls, text = readCutCalls(text, tools) if cut else readToolCalls(text, tools)
        return {"text": self.plainAnswer(text), "calls": calls, "raw": None, "cut": cut}

    # The answer as the user reads it: without the thinking of the model (answerText) and without the special tokens of its tokenizer.
    def plainAnswer(self, text):
        pattern = self.specials[1]
        text = answerText(text)
        return pattern.sub("", text).strip() if pattern is not None else text

    # The special tokens of the tokenizer (an end of turn, a padding...) as one pattern, made once for each tokenizer.
    def keepSpecials(self):
        tokenizer = self.tokenizer
        if self.specials[0] != id(tokenizer):
            found = {str(token) for token in getattr(tokenizer, "all_special_tokens", None) or [] if isinstance(token, str)}
            found |= {str(getattr(token, "content", "")) for token in (getattr(tokenizer, "added_tokens_decoder", None) or {}).values() if getattr(token, "special", False)}
            found = sorted((token for token in found if token.strip()), key=len, reverse=True)
            self.specials = (id(tokenizer), re.compile("|".join(re.escape(token) for token in found)) if found else None, tuple(found))

    # The ids of the tokens that end a turn: those of the configuration of the model, and those of END_OF_TURN that its tokenizer has.
    def stopTokens(self):
        self.keepSpecials()
        configured = getattr(getattr(self.model, "generation_config", None), "eos_token_id", None)
        ids = set(configured if isinstance(configured, (list, tuple)) else [configured] if isinstance(configured, int) else [])
        convert = getattr(self.tokenizer, "convert_tokens_to_ids", None)
        for token in END_OF_TURN if callable(convert) else ():
            if token in self.specials[2]:
                found = convert(token)
                ids |= {found} if isinstance(found, int) else set()
        return sorted(ids)

    def ensureLoaded(self):
        if self.model is None:
            with LocalModel.loading:
                self.load()

    # Must be called with self.lock held. With onText the text is given while it is written (the model writes in a thread of its own).
    def generate(self, messages, tools=None, onText=None):
        self.ensureLoaded()
        inputs = self.tokenizer.apply_chat_template(messages, tools=tools, add_generation_prompt=True, return_tensors="pt", return_dict=True, enable_thinking=False)
        inputs = inputs.to(self.model.device)
        start = self.promptTokens = inputs["input_ids"].shape[-1]
        options = {**inputs, "max_new_tokens": self.maxNewTokens, **self.stoppingOptions()}
        stops = self.stopTokens()
        if stops:
            options["eos_token_id"] = stops
        streamer = getattr(self.transformers, "TextIteratorStreamer", None) if onText is not None else None
        with LocalModel.gpus.setdefault(str(self.model.device), threading.Lock()):
            if streamer is None:
                with self.torch.no_grad():
                    output = self.model.generate(**options)
            else:
                output = self.generateWhileReading(options, streamer(self.tokenizer, skip_prompt=True, skip_special_tokens=True), onText)
        self.written = output.shape[-1] - start
        recordCall(self.usage, input=start, output=self.written)
        self.keepSpecials()
        return ownTurn(self.tokenizer.decode(output[0][start:], skip_special_tokens=False))

    def generateWhileReading(self, options, streamer, onText):
        done = {}

        def work():
            try:
                with self.torch.no_grad():
                    done["output"] = self.model.generate(**options, streamer=streamer)
            except BaseException as error:
                done["error"] = error
                streamer.end()
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        for text in streamer:
            onText(text)
        thread.join()
        if "error" in done:
            raise done["error"]
        return done["output"]

    # A stop of the swarm ends the text the model writes at its next token.
    def stoppingOptions(self):
        base = getattr(self.transformers, "StoppingCriteria", None)
        if base is None or self.torch is None:
            return {}
        stopping, torch = self.stopping, self.torch

        class StopWhenCancelled(base):
            def __call__(self, input_ids, scores, **options):
                return torch.full((input_ids.shape[0],), stopping.is_set(), dtype=torch.bool, device=input_ids.device)
        return {"stopping_criteria": self.transformers.StoppingCriteriaList([StopWhenCancelled()])}

    def input(self, prompt):
        return self.guard(lambda: self.answer(prompt))

    def converse(self, system, messages, tools, onText=None):
        self.stopping.clear()
        return self.guard(lambda: self.dialogue(system, messages, tools, onText))

    def cancel(self):
        self.stopping.set()

    # The two things that go wrong most with a local model are told in words a user understands.
    def guard(self, work):
        while True:
            self.promptTokens = 0
            try:
                return self.attempt(work)
            except RetryWithRoom:
                continue

    def attempt(self, work):
        try:
            return work()
        except OSError as error:
            if not isOnline():
                raise ModelConnectionError(f"{self.name} could not be loaded because it needs the internet and the connection is lost.") from error
            gated = f" It is a gated model: accept its license on https://huggingface.co/{self.name} and give a Hugging Face token (HF_TOKEN)." if isGated(self.name) else ""
            raise ModelError(f"{self.name} could not be downloaded or opened ({str(error).splitlines()[0] if str(error) else type(error).__name__}).{gated}") from error
        except RuntimeError as error:
            if "device-side assert" in str(error) or "cuda error" in str(error).lower():
                raise ModelError(f"{self.name} broke on the GPU ({str(error).splitlines()[0]}). The GPUs of this program cannot be used again before it "
                                 "restarts: close it, and start it again to continue the swarm.") from error
            if "out of memory" not in str(error).lower():
                raise
        # The frames of the error hold tensors, so what the model used can only be freed here, after it.
        self.freeCache()
        if self.freePeers():
            self.report(f"{self.name} needed more memory of its GPU: the models that wait on it let theirs go, and they load again when they work.")
            raise RetryWithRoom()
        tokens = self.promptTokens
        reading = f" while it read a conversation of {tokens:,} tokens" if tokens else ""
        raise ModelMemoryError(f"The GPUs ran out of memory with {self.name}{reading}. A long conversation needs memory beyond the model itself, and other models or jobs on that GPU "
                               "use it too. Give the agent less to read at once, give this model a GPU of its own, or choose a smaller or compressed model.", tokens)

    def freeCache(self):
        gc.collect()
        if self.torch is not None:
            self.torch.cuda.empty_cache()

    # A model that waits on the same GPU holds memory that this one needs now: it lets it go, and loads again when it works. It says if one did.
    def freePeers(self):
        place = str(getattr(self.model, "device", ""))
        freed = False
        for model in list(LocalModel.models):
            if model is self or model.model is None or str(getattr(model.model, "device", "")) != place or not model.lock.acquire(blocking=False):
                continue
            try:
                model.model = model.tokenizer = None
                freed = True
            finally:
                model.lock.release()
        if freed:
            self.freeCache()
        return freed

    # Frees the memory of the GPUs. After an error of CUDA the GPU cannot be cleared anymore, and that must not stop the program.
    def unload(self):
        with self.lock:
            self.model = self.tokenizer = None
            gc.collect()
            if self.torch is not None:
                try:
                    self.torch.cuda.empty_cache()
                except RuntimeError:
                    pass


# The client of a model chosen with getModelInfo (models_library.py). apiKeys is {provider: key}, and the environment variable of the provider is the other source.
# Claude Code takes the key of Anthropic, and Codex needs none: it is signed in with ChatGPT through Codex itself.
def createModel(info, apiKeys=None, token=None, report=None):
    if info.get("cli") == "codex":
        return CodexModel(info["name"], report)
    if info["local"]:
        return LocalModel(info["name"], info["bits"], token, report, vram=info.get("vram"))
    key = (apiKeys or {}).get(info["provider"]) or getApiKey(info["provider"])
    if not key:
        raise ModelError(f"There is no API key for {API_KEYS[info['provider']]['company']}. Set {API_KEYS[info['provider']]['variable']} or give the key.")
    if info.get("cli") == "claude-code":
        return ClaudeCodeModel(info["name"], key, report)
    return ApiModel(info["provider"], info["name"], key)
