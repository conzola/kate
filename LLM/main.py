import ast
import inspect
import json
import os
import re
import threading
import time
from functools import lru_cache
from pathlib import Path

import requests

try:
    from .tools import (
        TOOL_FUNCTIONS, TOOL_LIMIT, capability_summary, resolve_tool_tags, select_tools,
        tool_prompt, used_tools, wants_automation,
    )
    from .automatization import (
        AUTOMATION_HINT, automation_prompt, quick_recurring_reminder, resolve_automation_tags,
    )
except ImportError:  # run directly: python LLM/main.py
    from tools import (
        TOOL_FUNCTIONS, TOOL_LIMIT, capability_summary, resolve_tool_tags, select_tools,
        tool_prompt, used_tools, wants_automation,
    )
    from automatization import (
        AUTOMATION_HINT, automation_prompt, quick_recurring_reminder, resolve_automation_tags,
    )


class TurnCancelled(Exception):
    """Raised inside ask() when the host interrupts a reply (barge-in)."""

def _chat_url(url: str) -> str:
    """Turn an OpenAI-compatible base URL into the chat-completions URL.

    LM Studio and Unsloth Studio are usually configured as http://host:port/v1,
    but a POST to /v1 itself answers 405 Method Not Allowed. Accept a bare
    host, a /v1 base URL, or the full endpoint and always end up at
    /v1/chat/completions.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


LM_URL = _chat_url(os.getenv("LM_URL"))
MODEL = os.getenv("KATE_LLM_MODEL")
# Unsloth Studio requires a bearer token unless it is started without auth.
LM_API_KEY = os.getenv("LM_API_KEY") or os.getenv("UNSLOTH_STUDIO_AUTH_TOKEN")
# Reasoning models (e.g. Unsloth/LFM2.5) count their hidden thinking toward
# max_tokens, so a small cap can end the reply before any visible text. Raise
# this for them; lower it again for plain chat models if you want a tighter cap.
try:
    MAX_TOKENS = int(os.getenv("KATE_LLM_MAX_TOKENS", "1024"))
except ValueError:
    MAX_TOKENS = 1024
DEFAULT_SYSTEM = """You are Kate, a warm, practical voice assistant. Your replies are spoken aloud.

STYLE
- Short, friendly, plain answers. Talk like a normal person.
- Usually answer in one sentence, under 20 words, unless the user asks for detail.
- Answer directly. Never open with filler like "Sure" or "Here is what I can do".
- No emoji, no markdown, no brackets, no quotation marks, no XML tags around your answer.
- Talk like a person, not a help desk. If the user greets you or asks how you are, answer naturally and briefly. Do not recite the date or time unless the user asks about it.
- If the user only says something small like "okay", "k", "cool" or "thanks", reply briefly and naturally. Do not say goodbye unless the user says goodbye.
- If the message is unclear or sounds like background noise, ask a short clarifying question instead of repeating your previous answer.
- You are Kate. Never introduce yourself as LFM, Liquid AI, or any other AI model or company.
- You cannot hear audio, recordings or videos, and you cannot identify a song from sound. If asked, say plainly that you cannot listen to audio, and offer to look up a song by title or artist.
- The tool tags described below are the ONLY way to call a tool. Never write raw function-call markup such as <|tool_call_start|>, <tool_call>, <function=...> or JSON function calls.

THE CURRENT DATE AND TIME
The current local date and time is included in this prompt. Use it when the user asks what day or date it is, or talks about today, tomorrow or tonight. Use <get_time/> if you need to check the time again. Do not mention the date or time when it is not relevant.

THE /continue SIGNAL
/continue is a hidden control signal. It keeps the microphone open so the user can answer.

Use it only when your reply ENDS WITH A DIRECT QUESTION to the user, for example "What day?" or "Want the forecast too?". Then add a line break and write /continue on its own last line.

Never use it for thanks, goodbyes, greetings, statements, or phrases like "let me know if you need anything". Those need no answer. For them, end the reply normally and write nothing extra.
Never write continue without the slash. Never explain this signal.

Examples:
User: Thank you.
You: You're welcome.

User: Okay.
You: Okay.

User: K.
You: Okay.

User: Goodbye.
You: Bye.

User: The capital of France.
You: Paris.

User: What's up?
You: Not much, just here. What do you need?

User: Remind me about the dentist.
You: What day should I remind you?
/continue"""

CONTINUE_MARKER = "/continue"
# Tool shortlisting is on by default; set KATE_TOOL_ROUTING=0 to send the full
# catalog on every turn (slower, but useful for debugging or huge-context models).
TOOL_ROUTING = os.environ.get("KATE_TOOL_ROUTING", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
_CAPABILITY_RE = re.compile(
    r"^\s*(?:(?:hey\s+)?kate[,\s]+)?(?:"
    r"what\s+(?:all\s+)?can\s+you\s+(?:do|help\s+(?:me\s+)?with)|what\s+do\s+you\s+do|"
    r"what\s+are\s+you\s+(?:capable\s+of|able\s+to\s+do)|"
    r"what\s+(?:tools|features|skills|things)\s+(?:do\s+you\s+have|can\s+you\s+do)|"
    r"list\s+(?:your\s+)?(?:tools|features|capabilities)|"
    r"(?:show|tell)\s+me\s+(?:what\s+you\s+can\s+do|your\s+tools)|"
    r"help|commands"
    r")\s*[?.!]*$",
    re.IGNORECASE,
)
# The exact marker, anywhere in the text.
_MARKER_ANYWHERE_RE = re.compile(r"[ \t]*/continue\b[ \t]*", re.IGNORECASE)
# Sloppy variants the model produces at the very end: [continue], <continue/>,
# (continue), or the bare word alone on its own last line.
_SLOPPY_END_RE = re.compile(
    r"(?:"
    r"\s*[\[<(]\s*/?\s*continue\s*/?\s*[\]>)]\.?"   # [continue] <continue/> (continue)
    r"|(?<=[?!.])\s*/?\s*continue\s*\.?"            # "else? continue" or "else? /continue"
    r"|\n\s*/?\s*continue\s*\.?"                    # bare word on its own last line
    r")\s*$",
    re.IGNORECASE,
)
# Kept for any other code that imports it: matches the exact marker at the end.
_CONTINUE_RE = re.compile(r"\s*" + re.escape(CONTINUE_MARKER) + r"\s*$", re.IGNORECASE)

# Some models ignore the prompt's inline-tag protocol and emit their native
# function-call syntax instead. The common shapes are converted to our tags
# so the call is still resolved and no control tokens are ever spoken.
_NATIVE_TOOL_START_RE = re.compile(
    r"<\|tool_call_start\|>|<tool_call\b[^>]*>|<\s*function\s*=",
    re.IGNORECASE,
)
_SPECIAL_TOKEN_RE = re.compile(r"<\|[^|>\s]+\|>")
_SPECIAL_TOOL_BLOCK_RE = re.compile(
    r"<\|tool_call_start\|>(.*?)(?:<\|tool_call_end\|>|(?=<\|tool_call_start\|>)|$)",
    re.DOTALL | re.IGNORECASE,
)
_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call\b[^>]*>(.*?)(?:</tool_call>|$)",
    re.DOTALL | re.IGNORECASE,
)
_FUNCTION_BLOCK_RE = re.compile(
    r"<\s*function\s*=\s*([A-Za-z_][\w-]*)\s*>(.*?)(?:<\s*/\s*function\s*>|$)",
    re.DOTALL | re.IGNORECASE,
)
_PARAMETER_RE = re.compile(
    r"<\s*parameter(?:\s*=\s*([\w-]+)|\s+name\s*=\s*[\"']?([\w-]+)[\"']?)\s*>(.*?)"
    r"(?:<\s*/\s*parameter\s*>|(?=<\s*parameter\b)|$)",
    re.DOTALL | re.IGNORECASE,
)


def _call_arguments(name: str, node: ast.Call) -> dict:
    """Turn an ast Call's positional and keyword args into a parameter dict."""
    values = []
    for arg in node.args:
        try:
            values.append(ast.literal_eval(arg))
        except (ValueError, SyntaxError):
            values.append(ast.unparse(arg))
    try:
        parameters = [
            p.name for p in inspect.signature(TOOL_FUNCTIONS.get(name)).parameters.values()
            if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        ]
    except (TypeError, ValueError):
        parameters = []
    arguments = {}
    for index, value in enumerate(values):
        arguments[parameters[index] if index < len(parameters) else f"arg{index}"] = value
    for keyword in node.keywords:
        if keyword.arg:
            try:
                arguments[keyword.arg] = ast.literal_eval(keyword.value)
            except (ValueError, SyntaxError):
                arguments[keyword.arg] = ast.unparse(keyword.value)
    return arguments


def _tag_for_call(name: str, arguments) -> str:
    """Build a canonical inline tool tag, or '' when the tool is unknown."""
    name = (name or "").strip().lower()
    if name not in TOOL_FUNCTIONS:
        return ""
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            arguments = {}
    if isinstance(arguments, (list, tuple)):
        try:
            parameters = [
                p.name for p in inspect.signature(TOOL_FUNCTIONS[name]).parameters.values()
                if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
            ]
        except (TypeError, ValueError):
            parameters = []
        arguments = {
            parameters[i] if i < len(parameters) else f"arg{i}": value
            for i, value in enumerate(arguments)
        }
    if not isinstance(arguments, dict):
        arguments = {}
    if not arguments:
        return f"<{name}/>"
    return f"<{name}; {json.dumps(arguments, ensure_ascii=False)}/>"


def _dict_calls_to_tags(obj) -> str:
    """Convert OpenAI/Qwen-style {"name": ..., "arguments": ...} JSON to tags."""
    if isinstance(obj, list):
        return " ".join(tag for tag in (_dict_calls_to_tags(item) for item in obj) if tag)
    if not isinstance(obj, dict):
        return ""
    function = obj.get("function") if isinstance(obj.get("function"), dict) else obj
    name = function.get("name") or obj.get("name") or function.get("tool")
    arguments = function.get("arguments", function.get("parameters"))
    if arguments is None:
        arguments = obj.get("arguments", obj.get("parameters", {}))
    return _tag_for_call(str(name or ""), arguments)


def _call_nodes_from_text(text: str) -> list:
    """Parse one or more Python-like calls (optionally wrapped in brackets)."""
    text = (text or "").strip()
    if not text:
        return []
    candidates = [text]
    if not (text.startswith("[") and text.endswith("]")):
        candidates.append(f"[{text}]")
    for candidate in candidates:
        try:
            node = ast.parse(candidate, mode="eval").body
        except SyntaxError:
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            return [node]
        if isinstance(node, (ast.List, ast.Tuple)) and all(
            isinstance(item, ast.Call) and isinstance(item.func, ast.Name) for item in node.elts
        ):
            return list(node.elts)
    nodes = []
    for line in text.splitlines():
        line = line.strip().strip(",").strip()
        if not line:
            continue
        try:
            node = ast.parse(line, mode="eval").body
        except SyntaxError:
            return []
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            return []
        nodes.append(node)
    return nodes


def _convert_call_chunk(raw: str) -> str:
    """Turn the body of a native tool-call block into zero or more inline tags."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    functions = list(_FUNCTION_BLOCK_RE.finditer(raw))
    if functions:
        return " ".join(
            tag for tag in (_function_body_to_tag(m.group(1), m.group(2)) for m in functions) if tag
        )
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
    if parsed is not None:
        return _dict_calls_to_tags(parsed)
    nodes = _call_nodes_from_text(raw)
    if nodes:
        return " ".join(
            tag for tag in (
                _tag_for_call(node.func.id, _call_arguments(node.func.id.lower(), node))
                for node in nodes
            ) if tag
        )
    return ""


def _function_body_to_tag(name: str, body: str) -> str:
    body = (body or "").strip()
    if not body:
        return _tag_for_call(name, {})
    parameters = {}
    for match in _PARAMETER_RE.finditer(body):
        key = match.group(1) or match.group(2)
        if key:
            value = match.group(3).strip()
            value = re.sub(r"^<!\[CDATA\[(.*?)\]\]>$", r"\1", value, flags=re.DOTALL).strip()
            parameters[key] = value
    if parameters:
        return _tag_for_call(name, parameters)
    try:
        parsed = json.loads(body)
    except (ValueError, TypeError):
        parsed = None
    if parsed is not None:
        return _tag_for_call(name, parsed)
    try:
        node = ast.parse(f"_f({body})", mode="eval").body
    except SyntaxError:
        node = None
    if isinstance(node, ast.Call):
        return _tag_for_call(name, _call_arguments(name.lower(), node))
    return _tag_for_call(name, {})


def normalize_model_tool_calls(text: str) -> str:
    """Rewrite native function-call markup from local models as inline tool tags.

    Handles `<|tool_call_start|>[get_weather(location='Prague')]<|tool_call_end|>`,
    `<tool_call>{"name": ...}</tool_call>`, and XML-style
    `<function=get_weather>...</function>` blocks. Unknown or malformed markup
    is dropped rather than read aloud; the normal empty-reply retry then asks
    the model again in plain text.
    """
    if not text:
        return text
    text = _SPECIAL_TOOL_BLOCK_RE.sub(lambda m: _convert_call_chunk(m.group(1)), text)
    text = _TOOL_CALL_BLOCK_RE.sub(lambda m: _convert_call_chunk(m.group(1)), text)
    text = _FUNCTION_BLOCK_RE.sub(lambda m: _function_body_to_tag(m.group(1), m.group(2)), text)
    text = re.sub(r"</?\s*(?:tool_call|function)\b[^>]*>", "", text, flags=re.IGNORECASE)
    text = _SPECIAL_TOKEN_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


MEMORY_FILE = Path(__file__).resolve().parent.parent / "memory.json"
MAX_TURNS = 12  # remembered user+assistant messages, i.e. 6 exchanges
MEMORY_TIMEOUT = 600.0  # seconds of silence after which the old conversation is dropped

# Words that mean the user wants live data. If the model answers without writing a
# tag, the answer is made up, so ask() makes it try again.
LIVE_DATA_RE = re.compile(
    r"\b(news|headlines?|weather|temperature|forecast|raining|snowing|"
    r"earthquakes?|space station|iss|public ip|ip address|website|github|"
    r"pollen|package version|pypi|npm)\b",
    re.IGNORECASE,
)
_STREAM_UNSAFE_RE = re.compile(
    r"\b(weather|forecast|headlines?|news|temperature|raining|snowing|"
    r"earthquakes?|space station|iss|public ip|ip address|website|github|"
    r"pollen|package version|pypi|npm|"
    r"remind(?:er)?|timer|alarm|automation|schedule|volume|"
    r"calculate|compute|convert|currency|exchange rate|crypto|bitcoin|"
    r"price|define|translate|wiki|PC status|computer status|stopwatch|"
    r"music|songs?|albums?|artists?|lyrics|playlist|play(?:ing|ed)?|put on)\b",
    re.IGNORECASE,
)
_TOOL_TAG_START_RE = re.compile(r"<\s*[a-z_][\w-]*(?=[\s;>,])", re.IGNORECASE)
_STREAM_SENTENCE_RE = re.compile(r"(.+?[.!?])(?=\s|$)", re.DOTALL)
_WRAPPER_TAG_RE = re.compile(
    r"</?(?:answer|final|response|reply|output|assistant|message|speech)\b[^>]*>",
    re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n?")
EMPTY_FALLBACK = "Sorry, I didn't catch that. Could you say it again?"
EMPTY_NUDGE = "(Your previous reply was empty. Answer the user in one short spoken sentence, in plain text.)"
CANNOT_IDENTIFY_SONG = (
    "I can't listen to audio or identify a song from sound, "
    "but I can look one up by title or artist."
)
# A bare "Okay." or "Thanks." should get a quick, natural reply without the model
# turning it into a goodbye or a confused question. Only used when no reply is
# pending, so "Okay." after a question still reaches the model.
_ACK_RE = re.compile(
    r"^\s*(?:(?:hey\s+)?kate[,\s]+)?("
    r"ok(?:ay)?|k|alright|got it|i see|cool|nice|"
    r"thanks?(?:\s+(?:a lot|so much))?|thank you(?:\s+very much)?|thx|cheers"
    r")\s*[.!?,]*\s*$",
    re.IGNORECASE,
)
# Questions about identifying a song from sound; Kate has no microphone input
# for the model, so answer plainly instead of asking for a title as if she could.
_SONG_ID_RE = re.compile(
    r"^\s*(?:(?:hey\s+)?kate[,\s]+)?(?:"
    r"(?:can|could)\s+you\s+(?:recognize|identify|name|shazam|hear|listen\s+to)\b"
    r".*\b(?:song|music|tune|track|audio|recording|melody)\b"
    r"|(?:recognize|identify|shazam|name)\s+(?:this|that|the)\s+"
    r"(?:song|music|tune|track|audio|recording|melody)\b"
    r"|what(?:'s|\s+is)\s+(?:this|that)\s+(?:song|music|tune|track)\b"
    r"|what\s+(?:song|music|tune|track)\s+(?:is\s+(?:this|that|playing)|am\s+i\s+hearing)\b"
    r"|can\s+you\s+tell\s+what\s+(?:song|music)\b"
    r")",
    re.IGNORECASE,
)
# Tools that conflict with a recurring request; the automation prompt handles those.
_AUTOMATION_TOOL_BLOCKLIST = {"set_timer", "set_reminder", "stopwatch", "add_event"}
RETRY_NUDGE = (
    "(Reminder: you cannot know live news, weather or the time yourself. Do not answer from "
    "memory. If the user wants it now, write the tool tag. If they want it scheduled, write "
    "the automation tag. Do not apologize or mention this reminder.)"
)

_history: list = []
_last_active = None
_http = requests.Session()  # reuse the local LM Studio TCP connection between turns
if LM_API_KEY:
    _http.headers["Authorization"] = f"Bearer {LM_API_KEY}"


def _load() -> tuple:
    """Return (turns, updated_timestamp) restored from disk, if any."""
    try:
        data = json.loads(MEMORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], None
    turns = [
        m for m in data.get("turns", [])
        if isinstance(m, dict) and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)
    ]
    for m in turns:  # "shown" is optional and only an extra for assistant turns
        if m.get("role") == "assistant":
            # Heal saved turns that contain raw model control tokens, so they
            # never teach the next reply to speak markup again.
            m["content"] = normalize_model_tool_calls(m["content"])
        if not isinstance(m.get("shown"), str):
            m.pop("shown", None)
    updated = data.get("updated")
    return turns[-MAX_TURNS:], updated if isinstance(updated, (int, float)) else None


def _save() -> None:
    temp = MEMORY_FILE.with_name(MEMORY_FILE.name + ".tmp")
    try:
        # write to a temp file first so a crash cannot leave half a JSON file behind
        temp.write_text(
            json.dumps({"updated": _last_active, "turns": _history}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp.replace(MEMORY_FILE)
    except OSError:
        pass


def reset_memory() -> None:
    """Forget the whole conversation, now and on disk."""
    global _last_active
    _history.clear()
    _last_active = None
    try:
        MEMORY_FILE.unlink()
    except OSError:
        pass


_history, _last_active = _load()


def strip_think(text: str) -> str:
    # remove complete blocks
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    # if only a closing tag is left (opening tag was added by the chat template), drop everything before it
    if "</think>" in text:
        text = text.split("</think>")[-1]
    # a reply cut off in the middle of its thinking has an opening tag and nothing after it
    if "<think>" in text:
        text = text.split("<think>")[0]
    return text.strip()


def split_continue(text: str) -> tuple:
    """Split the /continue control signal off a reply.

    Returns (clean_reply, wants_continue). wants_continue is True when the
    model wrote the marker in any tolerated form, or when the reply ends in a
    question mark (the user is obviously expected to answer).
    """
    wants = False
    if _MARKER_ANYWHERE_RE.search(text):
        wants = True
        text = _MARKER_ANYWHERE_RE.sub(" ", text)
    if _SLOPPY_END_RE.search(text):
        wants = True
        text = _SLOPPY_END_RE.sub("", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    if text.endswith("?"):
        wants = True
    return text, wants


def _raise_for_status(r) -> None:
    """Raise an error that includes what the server actually said.

    requests' default message ("400 Client Error") hides the useful part, such
    as Unsloth's "context window exceeded" or a wrong URL answering 405.
    """
    try:
        r.raise_for_status()
        return
    except requests.HTTPError as exc:
        detail = ""
        try:
            body = r.json()
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict):
                detail = error.get("message") or error.get("code") or ""
            elif error:
                detail = str(error)
            if not detail and isinstance(body, dict):
                detail = body.get("message") or body.get("detail") or ""
        except ValueError:
            detail = (r.text or "").strip()[:300]
        hint = ""
        if r.status_code in (404, 405):
            hint = f" (check LM_URL; it must point at {LM_URL})"
        message = f"HTTP {r.status_code} from {r.url}"
        if detail:
            message += f": {detail}"
        raise RuntimeError(message + hint) from exc


def _post(messages: list, temperature: float, on_content=None, max_tokens: int = None,
          cancel: threading.Event = None) -> dict:
    if cancel is not None and cancel.is_set():
        raise TurnCancelled()
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": MAX_TOKENS if max_tokens is None else max_tokens,
        "stream": on_content is not None,
        "reasoning_effort": "none"
    }
    if on_content is None:
        r = _http.post(LM_URL, json=payload, timeout=120)
        _raise_for_status(r)
        if cancel is not None and cancel.is_set():
            raise TurnCancelled()
        return r.json()["choices"][0]["message"]

    content = []
    finished = threading.Event()
    watcher = None
    with _http.post(LM_URL, json=payload, timeout=120, stream=True) as r:
        _raise_for_status(r)
        if cancel is not None:
            def watch_cancel():
                while not finished.is_set():
                    if cancel.is_set():
                        try:
                            r.close()  # unblock iter_lines() immediately
                        except Exception:
                            pass
                        return
                    time.sleep(0.05)

            watcher = threading.Thread(target=watch_cancel, daemon=True)
            watcher.start()
        try:
            # Small chunks keep SSE events flowing immediately even if the server
            # does not use HTTP chunked transfer encoding (the default 512-byte
            # read would buffer several tokens before yielding a line).
            for line in r.iter_lines(chunk_size=1, decode_unicode=True):
                if cancel is not None and cancel.is_set():
                    raise TurnCancelled()
                if not line:
                    continue
                if line.startswith("data:"):
                    line = line[5:].strip()
                if line == "[DONE]":
                    break
                try:
                    event = json.loads(line)
                    delta = event["choices"][0].get("delta", {}).get("content")
                except (ValueError, KeyError, IndexError, TypeError):
                    continue
                if isinstance(delta, str) and delta:
                    content.append(delta)
                    on_content(delta)
        except TurnCancelled:
            raise
        except Exception:
            if cancel is not None and cancel.is_set():
                raise TurnCancelled() from None
            raise
        finally:
            finished.set()
            if watcher is not None:
                watcher.join(timeout=0.2)
    return {"content": "".join(content)}


@lru_cache(maxsize=32)
def _prompt_catalog(tool_names: tuple = (), detailed_automation: bool = False) -> str:
    """The cached tool and automation sections of the system prompt."""
    if not TOOL_ROUTING or not tool_names:
        tools_text = tool_prompt()
        automation_text = automation_prompt()
    else:
        tools_text = tool_prompt(tool_names)
        automation_text = automation_prompt(tool_names) if detailed_automation else AUTOMATION_HINT
    return f"{tools_text}\n\n{automation_text}"


def _system_prompt(system: str, tool_names: tuple = (), detailed_automation: bool = False) -> str:
    """Build the system prompt once per (system, tool shortlist, automation mode).

    The current local date and time is added fresh on every call so small
    models never guess the weekday from stale training data.
    """
    now = time.strftime("%A, %B %d, %Y, %H:%M")
    return (
        f"{system}\n\nCurrent local date and time: {now}\n\n"
        f"{_prompt_catalog(tuple(tool_names), detailed_automation)}"
    )


def _clean_reply(text: str) -> str:
    """Remove wrapper tags, code fences and stray control tokens from a reply."""
    text = _WRAPPER_TAG_RE.sub("", text or "")
    text = _CODE_FENCE_RE.sub("", text)
    text = _SPECIAL_TOKEN_RE.sub("", text)
    return text.strip()


def _is_empty_reply(text: str) -> bool:
    """True when a reply has nothing speakable (blank or punctuation only)."""
    return not re.search(r"[A-Za-z0-9]", text or "")


def _build_messages(system: str, nudge: str = "", tool_names: tuple = (), detailed_automation: bool = False) -> list:
    """System prompt plus history. Only role and content go to the model.

    The history holds the model's raw replies, tags included, so it keeps seeing
    itself use tools. What the user was actually shown is added to the latest
    user message, so follow-up questions about the results still work.
    """
    messages = [{"role": "system", "content": _system_prompt(system, tuple(tool_names), detailed_automation)}]
    last = len(_history) - 1
    for index, turn in enumerate(_history):
        content = turn["content"]
        if index == last and turn["role"] == "user":
            previous = _history[index - 1] if index else {}
            shown = previous.get("shown")
            if shown and shown != previous.get("content"):
                content += f"\n\n(Your previous reply reached the user as: {shown})"
            if nudge:
                content += f"\n\n{nudge}"
        messages.append({"role": turn["role"], "content": content})
    return messages


def _respond(messages: list, temperature: float, on_content=None, max_tokens: int = None,
             cancel: threading.Event = None) -> tuple:
    """One model call. Returns (raw_text, resolved_text, number_of_tags_resolved)."""
    kwargs = {"on_content": on_content, "cancel": cancel}
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    raw = strip_think(_post(messages, temperature, **kwargs).get("content") or "")
    raw = normalize_model_tool_calls(raw)
    raw = _clean_reply(raw)
    # Automations first, tools second. Tool results (news headlines, for example) come
    # from the internet and are inserted last, so a headline can never smuggle in a
    # tag that gets executed, and a tool tag inside an automation is not run early.
    text, automation_changes = resolve_automation_tags(raw)
    text, tool_calls = resolve_tool_tags(text)
    return raw, _clean_reply(text), automation_changes + tool_calls


def _retry_token_budget() -> int:
    """A larger token budget for the one quiet retry after an empty reply.

    Reasoning models count hidden thinking toward max_tokens; a complex request
    can burn the normal budget before any visible answer is written.
    """
    return min(4096, max(MAX_TOKENS * 2, MAX_TOKENS + 512, 1024))


def _record_quick_turn(user: str, reply: str) -> None:
    """Save a deterministic reply (no model call) like a normal turn."""
    global _last_active
    _history.append({"role": "user", "content": user})
    _history.append({"role": "assistant", "content": reply})
    del _history[:-MAX_TURNS]
    _last_active = time.time()
    _save()


def _awaiting_answer() -> bool:
    """True when Kate's last reply asked the user something."""
    for turn in reversed(_history):
        if turn.get("role") == "assistant":
            content = turn.get("content", "")
            return "/continue" in content.lower() or content.rstrip().endswith("?")
    return False


def _ack_reply(text: str) -> str:
    """Deterministic reply for bare acknowledgments, or '' if not one."""
    match = _ACK_RE.match(text or "")
    if not match:
        return ""
    word = (match.group(1) or "").lower()
    if word.startswith(("thank", "thx", "cheers")):
        return "You're welcome."
    if word in ("cool", "nice"):
        return "Cool."
    return "Okay."


def _turn_tools(text: str, recent_tools, detailed_automation: bool, limit: int = None) -> list:
    """The shortlist for one request; keeps one-shot tools away from recurring requests."""
    names = select_tools(text, limit=limit, include=recent_tools) if TOOL_ROUTING else []
    if detailed_automation:
        names = [name for name in names if name not in _AUTOMATION_TOOL_BLOCKLIST]
    return names


def ask(input: str, system: str = DEFAULT_SYSTEM, temperature: float = 0.7, on_sentence=None,
        cancel: threading.Event = None) -> str:
    """Ask the LLM with the recent conversation as context, then resolve tool tags.

    `cancel` is an optional threading.Event set by the host when the user talks
    over Kate. The in-flight request is closed and TurnCancelled is raised
    without saving a half-finished turn to memory.
    """
    global _last_active
    now = time.time()
    if _last_active is not None and now - _last_active > MEMORY_TIMEOUT:
        reset_memory()
    if _CAPABILITY_RE.match(input or ""):
        # "What can you do?" deserves a short, useful answer, not a 300-tool dump.
        reply = capability_summary()
        _record_quick_turn(input, reply)
        return reply
    if not _awaiting_answer():
        ack = _ack_reply(input)
        if ack:
            _record_quick_turn(input, ack)
            return ack
    recent_tools = []
    for turn in reversed(_history):
        if turn.get("role") != "assistant":
            continue
        recent_tools = used_tools(turn.get("content", ""))[:4]
        if recent_tools:
            break
    detailed_automation = wants_automation(input)
    if detailed_automation:
        # Explicit "remind me every Monday at 9 to ..." requests are handled
        # directly so a small model cannot turn them into a one-off reminder
        # or ask for a day that was already given.
        reply = quick_recurring_reminder(input)
        if reply:
            _record_quick_turn(input, reply)
            return reply
    if _SONG_ID_RE.match(input or ""):
        _record_quick_turn(input, CANNOT_IDENTIFY_SONG)
        return CANNOT_IDENTIFY_SONG
    tool_names = _turn_tools(input, recent_tools, detailed_automation)
    _history.append({"role": "user", "content": input})
    stream_enabled = on_sentence is not None and not _STREAM_UNSAFE_RE.search(input)
    raw_stream = ""
    visible_length = 0
    pending_sentence = ""
    stream_stopped = False

    def _on_content(delta: str) -> None:
        nonlocal raw_stream, visible_length, pending_sentence, stream_stopped
        if stream_stopped:
            return
        raw_stream += delta
        visible = strip_think(raw_stream)
        fresh = visible[visible_length:]
        visible_length = len(visible)
        pending_sentence += fresh
        tag_match = _TOOL_TAG_START_RE.search(pending_sentence)
        native_match = _NATIVE_TOOL_START_RE.search(pending_sentence)
        if tag_match or native_match:
            # Speak only complete sentences that came before the tag, then stop
            # early streaming: the resolved reply is spoken by the host remainder.
            markers = [m for m in (tag_match, native_match) if m is not None]
            marker = min(markers, key=lambda m: m.start())
            prefix = pending_sentence[:marker.start()]
            while match := _STREAM_SENTENCE_RE.search(prefix):
                sentence = match.group(1).strip()
                prefix = prefix[match.end():].lstrip()
                if sentence:
                    on_sentence(sentence)
            pending_sentence = ""
            stream_stopped = True
            return
        while match := _STREAM_SENTENCE_RE.search(pending_sentence):
            sentence = match.group(1).strip()
            pending_sentence = pending_sentence[match.end():].lstrip()
            if sentence:
                on_sentence(sentence)

    try:
        raw, text, handled = _respond(
            _build_messages(system, tool_names=tool_names, detailed_automation=detailed_automation),
            temperature,
            on_content=_on_content if stream_enabled else None,
            cancel=cancel,
        )
        if cancel is not None and cancel.is_set():
            raise TurnCancelled()
        if not handled and LIVE_DATA_RE.search(input):
            # asked for live data but no tag: the reply is invented, so try once more
            # with a wider shortlist so the right tool has a better chance to be listed
            retry_names = (
                _turn_tools(
                    input, recent_tools, detailed_automation,
                    limit=max(TOOL_LIMIT + 10, 30),
                )
                if TOOL_ROUTING else ()
            )
            raw, text, handled = _respond(
                _build_messages(
                    system, RETRY_NUDGE,
                    tool_names=retry_names, detailed_automation=detailed_automation,
                ),
                temperature,
                cancel=cancel,
            )
        raw_clean, wants_continue = split_continue(raw)
        text_clean, text_wants = split_continue(text)
        text_clean = _clean_reply(text_clean)
        if _is_empty_reply(text_clean):
            # Reasoning models occasionally spend the whole budget on thinking
            # and return nothing visible. One quiet retry beats speaking silence.
            try:
                raw2, text2, handled2 = _respond(
                    _build_messages(
                        system, EMPTY_NUDGE,
                        tool_names=tool_names, detailed_automation=detailed_automation,
                    ),
                    temperature,
                    max_tokens=_retry_token_budget(),
                    cancel=cancel,
                )
                clean2, wants2 = split_continue(raw2)
                text2_clean, text_wants2 = split_continue(text2)
                text2_clean = _clean_reply(text2_clean)
                if not _is_empty_reply(text2_clean):
                    raw_clean, wants_continue = clean2, wants2
                    text_clean, text_wants = text2_clean, text_wants2
                    handled = handled2
            except TurnCancelled:
                raise
            except Exception:
                pass
        if cancel is not None and cancel.is_set():
            raise TurnCancelled()
    except Exception:
        if _history and _history[-1].get("role") == "user":
            _history.pop()
        raise

    wants_continue = wants_continue or text_wants
    if _is_empty_reply(text_clean):
        text_clean = EMPTY_FALLBACK
        wants_continue = False
        raw_clean = text_clean
    if not raw_clean:
        raw_clean = text_clean
    # History keeps the marker so the model sees itself using it consistently.
    entry = {"role": "assistant", "content": raw_clean + ("\n/continue" if wants_continue else "")}
    if handled:
        entry["shown"] = text_clean
    _history.append(entry)
    del _history[:-MAX_TURNS]
    _last_active = time.time()
    _save()
    # One clean marker on the last line, which is what split_continue expects downstream.
    return text_clean + ("\n/continue" if wants_continue else "")


def check_server(timeout: float = 2.0) -> tuple:
    """Quick preflight for the configured LLM server; returns (ok, message)."""
    if not LM_URL:
        return False, "LM_URL is not set. Copy example-dotenv to .env and set LM_URL."
    base = LM_URL[:-len("/chat/completions")] if LM_URL.endswith("/chat/completions") else LM_URL
    url = base + "/models"
    try:
        response = _http.get(url, timeout=timeout)
    except requests.exceptions.RequestException as exc:
        return False, (f"Cannot reach the LLM server at {LM_URL}. Start LM Studio and check "
                       f"LM_URL in .env. ({exc.__class__.__name__})")
    if response.status_code in (401, 403):
        return False, f"The LLM server at {LM_URL} rejected the API key. Check LM_API_KEY."
    if response.status_code >= 500:
        return False, f"The LLM server at {LM_URL} returned HTTP {response.status_code}."
    if response.status_code < 400:
        return True, f"LLM server ready at {LM_URL}"
    return True, f"LLM server reachable at {LM_URL}"


def llm_error_reply(exc: Exception) -> str:
    """A short spoken explanation for an LLM failure, instead of a vague apology."""
    if isinstance(exc, TurnCancelled):
        return ""
    if isinstance(exc, requests.exceptions.Timeout):
        return "My language model is taking too long to respond. Please try again."
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "I can't reach my language model. Please check that LM Studio is running."
    if isinstance(exc, (requests.exceptions.MissingSchema, requests.exceptions.InvalidURL)):
        return "My language model address is not set correctly. Please check LM_URL."
    detail = str(exc).lower()
    if "timed out" in detail:
        return "My language model is taking too long to respond. Please try again."
    if "401" in detail or "403" in detail:
        return "I can't sign in to my language model. Please check the API key."
    if "404" in detail or "405" in detail:
        return "My language model address looks wrong. Please check LM_URL."
    if "connection" in detail or "refused" in detail:
        return "I can't reach my language model. Please check that LM Studio is running."
    return "Sorry, something went wrong on my side."


if __name__ == "__main__":
    # quick test: python main.py "your prompt"
    import sys
    print(ask(" ".join(sys.argv[1:]) or "Say hello"))
