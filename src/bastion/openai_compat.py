"""Translation between Ollama's OpenAI-compatible routes and its native API.

Ollama's OpenAI layer (``/v1/*``) has no field for ``use_mmap`` or ``num_ctx``,
and Ollama reloads a loaded model whenever those options differ from the copy
in memory. Scheduling ``/v1`` requests untouched would therefore still load at
the Modelfile context, outside every VRAM booking. BASTION instead rewrites the
three inference routes as their native twins — which do accept ``options`` —
runs them through the scheduler like any ``/api`` request, and rewrites the
native answer back into the OpenAI shape.

Fields map the way Ollama's own OpenAI layer maps them, with one exception: that
layer sends 1.0 for a missing ``temperature`` or ``top_p``, and here the model's
own default stays. A field whose silent drop would change the shape of the answer
(``n`` > 1, ``echo``, ``logprobs``) is refused with a 400 instead. See
docs/adrs/ADR-013-openai-route-translation.md.

Everything here is pure except the stream translator, which holds at most one
partial NDJSON line between chunks; nothing buffers a whole reply.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Client path -> native twin. Only these are translated and scheduled.
TRANSLATED_PATHS: dict[str, str] = {
    "/v1/chat/completions": "/api/chat",
    "/v1/completions": "/api/generate",
    "/v1/embeddings": "/api/embed",
}

_FINGERPRINT = "fp_ollama"  # what Ollama's own layer reports

# Sampling fields that are native options of the same name. The second row is not
# part of OpenAI's API: clients written for llama.cpp or vLLM send it.
_SAMPLING_FIELDS = (
    "temperature", "top_p", "seed", "frequency_penalty", "presence_penalty",
    "top_k", "min_p", "typical_p", "repeat_penalty", "repeat_last_n",
)

# The fields each route acts on. Any other one is dropped, and named to the
# operator, unless it could not change an answer in the first place.
_TEXT_FIELDS = frozenset({
    "model", "stream", "stream_options", "n", "logprobs", "max_tokens",
    "max_completion_tokens", "stop", "think", "reasoning", "reasoning_effort",
    "chat_template_kwargs", "options", *_SAMPLING_FIELDS,
})
_READ_FIELDS: dict[str, frozenset[str]] = {
    "/v1/chat/completions": _TEXT_FIELDS | {"messages", "tools", "response_format"},
    "/v1/completions": _TEXT_FIELDS | {"prompt", "suffix", "echo", "best_of"},
    "/v1/embeddings": frozenset({
        "model", "input", "encoding_format", "dimensions", "options",
    }),
}
_MESSAGE_FIELDS = frozenset({
    "role", "content", "reasoning", "tool_calls", "tool_call_id", "name",
})
_BOOKKEEPING_FIELDS = frozenset({
    "user", "store", "metadata", "service_tier", "safety_identifier", "prompt_cache_key",
})
# The settings inside chat_template_kwargs that Ollama has a switch for.
_TEMPLATE_SETTINGS = frozenset({"enable_thinking", "reasoning_effort"})
# OpenAI's levels of effort that Ollama has under another name.
_EFFORTS: dict[str, bool | str] = {"none": False, "minimal": "low", "xhigh": "max"}


class TranslationError(ValueError):
    """An OpenAI request BASTION cannot express natively; answered with a 400."""

    def __init__(self, message: str, param: str | None = None) -> None:
        super().__init__(message)
        self.param = param


@dataclass(frozen=True)
class NativeCall:
    """One OpenAI request rewritten as its native twin."""

    client_path: str
    native_path: str
    payload: dict[str, Any]
    stream: bool
    include_usage: bool = False
    encoding_format: str = "float"  # embeddings only; applied on the way back
    ignored: tuple[str, ...] = ()  # fields the native call has no place for


def is_management_path(path: str) -> bool:
    """True for the model listing, which loads nothing and stays passthrough."""
    return path == "/v1/models" or path.startswith("/v1/models/")


def new_response_id(client_path: str) -> str:
    """An OpenAI-style answer id for ``client_path``."""
    prefix = "chatcmpl" if client_path == "/v1/chat/completions" else "cmpl"
    return f"{prefix}-{secrets.token_hex(12)}"


def error_envelope(
    message: str, status: int, code: str | None = None, param: str | None = None,
) -> dict[str, Any]:
    """OpenAI's error body: ``{"error": {"message", "type", "param", "code"}}``."""
    if status == 429:
        kind = "rate_limit_error"
    elif 400 <= status < 500:
        kind = "invalid_request_error"
    else:
        kind = "api_error"
    return {"error": {"message": message, "type": kind, "param": param, "code": code}}


# ── request ──────────────────────────────────────────────────────────────────


def to_native(client_path: str, body: Mapping[str, Any]) -> NativeCall:
    """Rewrite an OpenAI request body as its native twin.

    Raises
    ------
    TranslationError
        When the request cannot be expressed natively, or a field's silent
        drop would change the shape of the answer.
    """
    native_path = TRANSLATED_PATHS.get(client_path)
    if native_path is None:
        raise TranslationError(f"{client_path} is not a translated route")
    if not isinstance(body, Mapping):
        raise TranslationError("request body must be a JSON object")

    model = body.get("model")
    if not isinstance(model, str) or not model:
        raise TranslationError("you must provide a model parameter", param="model")

    if client_path == "/v1/embeddings":
        return _embeddings(client_path, native_path, model, body)

    _refuse_shape_changers(client_path, body)
    stream = body.get("stream")
    if stream is None:  # OpenAI's null means "not set"
        stream = False
    if not isinstance(stream, bool):
        raise TranslationError("stream must be a boolean", param="stream")
    stream_options = body.get("stream_options") or {}
    include_usage = bool(isinstance(stream_options, Mapping)
                         and stream_options.get("include_usage"))

    payload: dict[str, Any] = {"model": model}
    if client_path == "/v1/chat/completions":
        payload["messages"] = _messages(body.get("messages"))
        if body.get("tools"):
            payload["tools"] = body["tools"]
        fmt = _response_format(body.get("response_format"))
        if fmt is not None:
            payload["format"] = fmt
    else:
        payload["prompt"] = _prompt(body.get("prompt"))
        if body.get("suffix"):
            payload["suffix"] = body["suffix"]
    payload["stream"] = stream

    think = _think(body)
    if think is not None:
        payload["think"] = think
    options = _options(body)
    if options:
        payload["options"] = options
    return NativeCall(
        client_path, native_path, payload, stream, include_usage,
        ignored=_ignored(client_path, body),
    )


def _ignored(client_path: str, body: Mapping[str, Any]) -> tuple[str, ...]:
    """The fields with a value in them that the native call has no place for."""
    known = _READ_FIELDS[client_path] | _BOOKKEEPING_FIELDS
    names = [name for name, value in body.items() if value is not None and name not in known]
    if client_path != "/v1/embeddings":
        names += [
            f"chat_template_kwargs.{name}" for name, value in _template_settings(body).items()
            if value is not None and name not in _TEMPLATE_SETTINGS
        ]
    if client_path == "/v1/chat/completions":
        # Empty values are common here: SDKs send back every field of an answer.
        names += {
            f"messages[].{name}" for msg in body["messages"] for name, value in msg.items()
            if value and (name not in _MESSAGE_FIELDS
                          or (name == "name" and msg["role"] != "tool"))
        }
    return tuple(sorted(names))


def _template_settings(body: Mapping[str, Any]) -> Mapping[str, Any]:
    """``chat_template_kwargs``: how llama.cpp and vLLM clients switch thinking off."""
    settings = body.get("chat_template_kwargs")
    if settings is None:
        return {}
    if not isinstance(settings, Mapping):
        raise TranslationError(
            "chat_template_kwargs must be a JSON object", param="chat_template_kwargs",
        )
    if not isinstance(settings.get("enable_thinking"), bool | None):
        raise TranslationError(
            "enable_thinking must be a boolean", param="chat_template_kwargs",
        )
    return settings


def _refuse_shape_changers(client_path: str, body: Mapping[str, Any]) -> None:
    n = body.get("n")
    if n is not None and n != 1:
        raise TranslationError("only n=1 is supported", param="n")
    if body.get("logprobs"):
        raise TranslationError("logprobs are not supported", param="logprobs")
    if client_path == "/v1/completions":
        if body.get("echo"):
            raise TranslationError("echo is not supported", param="echo")
        best_of = body.get("best_of")
        if best_of is not None and best_of != 1:
            raise TranslationError("only best_of=1 is supported", param="best_of")


def _options(body: Mapping[str, Any]) -> dict[str, Any]:
    """Sampling fields as native options, then the client's own ``options`` on top."""
    options: dict[str, Any] = {}
    length = "max_tokens" if body.get("max_completion_tokens") is None else "max_completion_tokens"
    for field in (length, *_SAMPLING_FIELDS):
        value = body.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise TranslationError(f"{field} must be a number", param=field)
        options["num_predict" if field == length else field] = value
    stop = body.get("stop")
    if isinstance(stop, str):
        options["stop"] = [stop]
    elif isinstance(stop, list) and all(isinstance(s, str) for s in stop):
        options["stop"] = list(stop)
    elif stop is not None:
        raise TranslationError("stop must be a string or a list of strings", param="stop")
    extension = body.get("options")
    if extension is not None:
        if not isinstance(extension, Mapping):
            raise TranslationError("options must be a JSON object", param="options")
        options.update(extension)
    return options


def _think(body: Mapping[str, Any]) -> bool | str | None:
    if body.get("think") is not None:  # OpenAI's null means "not set"
        return body["think"]
    effort = body.get("reasoning_effort")
    reasoning = body.get("reasoning")
    if effort is None and isinstance(reasoning, Mapping):
        effort = reasoning.get("effort")
    if effort is None:
        template = _template_settings(body)
        effort = template.get("reasoning_effort")
        if effort is None or template.get("enable_thinking") is False:
            return template.get("enable_thinking")
    return _EFFORTS.get(effort, effort)


def _response_format(fmt: Any) -> Any:
    if fmt is None:
        return None
    kind = fmt.get("type") if isinstance(fmt, Mapping) else None
    if kind == "text":
        return None
    if kind == "json_object":
        return "json"
    if kind == "json_schema":
        spec = fmt.get("json_schema")
        schema = spec.get("schema") if isinstance(spec, Mapping) else None
        if not isinstance(schema, Mapping):
            raise TranslationError(
                "response_format.json_schema.schema must be an object",
                param="response_format",
            )
        return dict(schema)
    raise TranslationError(f"unsupported response_format {kind!r}", param="response_format")


def _messages(messages: Any) -> list[dict[str, Any]]:
    if not isinstance(messages, list):
        raise TranslationError("messages must be a list", param="messages")
    tool_names: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for i, msg in enumerate(messages):
        if not isinstance(msg, Mapping):
            raise TranslationError("each message must be an object", param=f"messages[{i}]")
        role = msg.get("role")
        if not isinstance(role, str):
            raise TranslationError("role must be a string", param=f"messages[{i}].role")
        native: dict[str, Any] = {"role": "system" if role == "developer" else role}
        content, param = msg.get("content"), f"messages[{i}].content"
        if role == "user" and isinstance(content, list):
            # A native message holds its pictures apart from its text. Like Ollama's
            # own layer, give every picture a message, so it keeps its place among
            # the words.
            *before, content = _cut_at_pictures(content)
            for run in before:
                text, images = _content(run, param)
                out.append({**native, "content": text} | ({"images": images} if images else {}))
        text, images = _content(content, param)
        native["content"] = text
        if images:
            native["images"] = images
        reasoning = _text(msg, "reasoning", i)
        if reasoning:
            native["thinking"] = reasoning
        if msg.get("tool_calls"):
            native["tool_calls"] = _request_tool_calls(msg["tool_calls"], tool_names, i)
        if role == "tool":
            call_id = _text(msg, "tool_call_id", i)
            name = _text(msg, "name", i) or tool_names.get(call_id)
            if name:
                native["tool_name"] = name
            if call_id:
                native["tool_call_id"] = call_id
        out.append(native)
    return out


def _text(msg: Mapping[str, Any], field: str, index: int) -> str:
    """A field of a message that has to be text; "" when it is not set."""
    value = msg.get(field)
    if value is not None and not isinstance(value, str):
        raise TranslationError(f"{field} must be a string", param=f"messages[{index}].{field}")
    return value or ""


def _cut_at_pictures(parts: list[Any]) -> list[list[Any]]:
    """Each picture alone, and the texts between two pictures together.

    Ollama's layer cuts texts from each other as well, but Ollama then leaves some of
    them out of the prompt.
    """
    runs: list[list[Any]] = [[]]
    after_text = False
    for part in parts:
        is_text = isinstance(part, Mapping) and part.get("type") == "text"
        if runs[-1] and not (is_text and after_text):
            runs.append([])
        runs[-1].append(part)
        after_text = is_text
    return runs


def _content(content: Any, param: str) -> tuple[str, list[str]]:
    """Text and base64 pictures or sound from a string or a list of content parts."""
    if content is None:
        return "", []
    if isinstance(content, str):
        return content, []
    if not isinstance(content, list):
        raise TranslationError("content must be a string or a list of parts", param=param)
    texts: list[str] = []
    images: list[str] = []
    for part in content:
        kind = part.get("type") if isinstance(part, Mapping) else None
        if kind == "text":
            text = part.get("text", "")
            if not isinstance(text, str):
                raise TranslationError("a text part's text must be a string", param=param)
            texts.append(text)
        elif kind == "image_url":
            ref = part.get("image_url")
            url = ref.get("url") if isinstance(ref, Mapping) else ref
            if not isinstance(url, str) or not url.startswith("data:") or "," not in url:
                # The broker never fetches a URL on a client's behalf.
                raise TranslationError("image_url must be a base64 data: URI", param=param)
            images.append(url.split(",", 1)[1])
        elif kind == "input_audio":
            audio = part.get("input_audio")
            data = audio.get("data") if isinstance(audio, Mapping) else None
            if not isinstance(data, str):
                raise TranslationError("input_audio needs its data as base64", param=param)
            images.append(data)  # Ollama takes sound in the same field as pictures
        else:
            raise TranslationError(f"unsupported content part {kind!r}", param=param)
    return "\n".join(texts), images


def _request_tool_calls(
    calls: Any, tool_names: dict[str, str], index: int,
) -> list[dict[str, Any]]:
    param = f"messages[{index}].tool_calls"
    if not isinstance(calls, list):
        raise TranslationError("tool_calls must be a list", param=param)
    out: list[dict[str, Any]] = []
    for call in calls:
        fn = call.get("function") if isinstance(call, Mapping) else None
        if not isinstance(fn, Mapping):
            raise TranslationError("each tool call needs a function", param=param)
        arguments = fn.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError as exc:
                raise TranslationError(
                    "tool call arguments must be valid JSON", param=param,
                ) from exc
        name = fn.get("name", "")
        call_id = call.get("id")
        if not isinstance(name, str) or (call_id is not None and not isinstance(call_id, str)):
            raise TranslationError("tool call id and name must be strings", param=param)
        if call_id:
            tool_names[call_id] = name
        native = {"function": {"name": name, "arguments": arguments}}
        out.append({"id": call_id, **native} if call_id else native)
    return out


def _prompt(prompt: Any) -> str:
    if isinstance(prompt, list) and len(prompt) == 1 and isinstance(prompt[0], str):
        return prompt[0]
    if isinstance(prompt, str):
        return prompt
    raise TranslationError("prompt must be one string", param="prompt")


def _embeddings(
    client_path: str, native_path: str, model: str, body: Mapping[str, Any],
) -> NativeCall:
    value = body.get("input")
    is_texts = isinstance(value, list) and all(isinstance(v, str) for v in value)
    if not (isinstance(value, str) or is_texts):
        raise TranslationError("input must be a string or a list of strings", param="input")
    encoding = body.get("encoding_format")
    if encoding is None:  # OpenAI's null means "not set"
        encoding = "float"
    if encoding not in ("float", "base64"):
        raise TranslationError(
            f"unsupported encoding_format {encoding!r}", param="encoding_format",
        )
    payload: dict[str, Any] = {"model": model, "input": value}
    if body.get("dimensions") is not None:
        payload["dimensions"] = body["dimensions"]
    extension = body.get("options")
    if extension is not None:
        if not isinstance(extension, Mapping):
            raise TranslationError("options must be a JSON object", param="options")
        payload["options"] = dict(extension)
    # The native call never streams; encoding_format is applied on the way back.
    return NativeCall(client_path, native_path, payload, stream=False,
                      encoding_format=encoding, ignored=_ignored(client_path, body))


# ── answer ───────────────────────────────────────────────────────────────────


def from_native(
    call: NativeCall, native: Mapping[str, Any], *, created: int, response_id: str,
) -> dict[str, Any]:
    """Rewrite a complete native answer into the OpenAI shape."""
    model = native.get("model") or call.payload["model"]
    if call.client_path == "/v1/embeddings":
        return _embedding_answer(call, native, model)
    usage = _usage(native)
    if call.client_path == "/v1/chat/completions":
        msg = native.get("message") or {}
        message: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or ""}
        if msg.get("thinking"):
            message["reasoning"] = msg["thinking"]
        tool_calls = _answer_tool_calls(msg.get("tool_calls"))
        if tool_calls:
            message["tool_calls"] = tool_calls
        choice: dict[str, Any] = {
            "index": 0,
            "message": message,
            "finish_reason": _finish_reason(native, bool(tool_calls)),
        }
        kind = "chat.completion"
    else:
        choice = {
            "text": native.get("response") or "",
            "index": 0,
            "logprobs": None,
            "finish_reason": _finish_reason(native, False),
        }
        kind = "text_completion"
    return {
        "id": response_id,
        "object": kind,
        "created": created,
        "model": model,
        "system_fingerprint": _FINGERPRINT,
        "choices": [choice],
        "usage": usage,
    }


def _embedding_answer(
    call: NativeCall, native: Mapping[str, Any], model: str,
) -> dict[str, Any]:
    data = []
    for i, vector in enumerate(native.get("embeddings") or []):
        embedding: Any = vector
        if call.encoding_format == "base64":
            embedding = base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()
        data.append({"object": "embedding", "embedding": embedding, "index": i})
    tokens = native.get("prompt_eval_count") or 0
    return {
        "object": "list",
        "data": data,
        "model": model,
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


def _usage(native: Mapping[str, Any]) -> dict[str, int]:
    prompt = native.get("prompt_eval_count") or 0
    completion = native.get("eval_count") or 0
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


def _finish_reason(native: Mapping[str, Any], saw_tool_calls: bool) -> str:
    if saw_tool_calls:
        return "tool_calls"
    return "length" if native.get("done_reason") == "length" else "stop"


def _answer_tool_calls(calls: Any, start: int | None = None) -> list[dict[str, Any]]:
    """Native tool calls in OpenAI's shape; ``start`` numbers them for stream deltas."""
    out: list[dict[str, Any]] = []
    for offset, call in enumerate(calls or []):
        fn = call.get("function") or {}
        arguments = fn.get("arguments", {})
        entry: dict[str, Any] = {
            "id": f"call_{secrets.token_hex(8)}",
            "type": "function",
            "function": {
                "name": fn.get("name", ""),
                "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
            },
        }
        if start is not None:
            entry = {"index": start + offset, **entry}
        out.append(entry)
    return out


def _sse(obj: Mapping[str, Any] | str) -> bytes:
    data = obj if isinstance(obj, str) else json.dumps(obj)
    return f"data: {data}\n\n".encode()


class StreamTranslator:
    """Rewrite a native NDJSON stream into OpenAI server-sent events.

    Feed it upstream chunks as they arrive; it returns the SSE bytes to send
    now. It holds at most one partial line between chunks, never the reply.
    ``on_line`` sees every complete native line before translation, so the
    inference tap keeps reading native token counts.
    """

    def __init__(
        self,
        call: NativeCall,
        *,
        created: int,
        response_id: str,
        on_line: Callable[[bytes], None] | None = None,
    ) -> None:
        if call.client_path not in ("/v1/chat/completions", "/v1/completions"):
            raise ValueError(f"{call.client_path} does not stream")
        self._call = call
        self._chat = call.client_path == "/v1/chat/completions"
        self._created = created
        self._id = response_id
        self._on_line = on_line
        self._partial = b""
        self._sent_role = False
        self._tool_calls_seen = 0
        self._finished = False
        self.broke_off = False  # it ended without Ollama's last line, so half an answer

    def feed(self, chunk: bytes) -> bytes:
        """Translate every complete line in ``chunk``; keep the remainder."""
        data = self._partial + chunk
        *lines, self._partial = data.split(b"\n")
        return b"".join(self._line(line) for line in lines)

    def finish(self) -> bytes:
        """Flush a final line that had no newline, then close the stream.

        Ollama's last line says so itself. Without it the answer is not whole, and the
        client gets an error before the end.
        """
        out = self._line(self._partial)
        self._partial = b""
        if not self._finished:
            self.broke_off = True
            out += self.error_event("Ollama's answer broke off")
        return out + _sse("[DONE]")

    def error_event(self, message: str) -> bytes:
        """An in-stream error event (the response status is already sent)."""
        self._finished = True
        return _sse(error_envelope(message, 502))

    def _line(self, line: bytes) -> bytes:
        line = line.strip()
        if not line or self._finished:
            return b""
        if self._on_line is not None:
            self._on_line(line)
        try:
            native = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            logger.warning("Dropping an unparseable native stream line: %.80r", line)
            return b""
        if not isinstance(native, dict):
            return b""
        if "error" in native:
            message = native["error"]
            return self.error_event(message if isinstance(message, str) else json.dumps(message))
        out = self._content_chunk(native) if self._chat else self._text_chunk(native)
        if native.get("done"):
            self._finished = True
            out += self._final_chunks(native)
        return out

    def _envelope(self, choices: list[dict[str, Any]], model: str) -> dict[str, Any]:
        return {
            "id": self._id,
            "object": "chat.completion.chunk" if self._chat else "text_completion",
            "created": self._created,
            "model": model,
            "system_fingerprint": _FINGERPRINT,
            "choices": choices,
        }

    def _model(self, native: Mapping[str, Any]) -> str:
        return native.get("model") or self._call.payload["model"]

    def _content_chunk(self, native: Mapping[str, Any]) -> bytes:
        msg = native.get("message") or {}
        delta: dict[str, Any] = {}
        if msg.get("content"):
            delta["content"] = msg["content"]
        if msg.get("thinking"):
            delta["reasoning"] = msg["thinking"]
        tool_calls = _answer_tool_calls(msg.get("tool_calls"), start=self._tool_calls_seen)
        if tool_calls:
            self._tool_calls_seen += len(tool_calls)
            delta["tool_calls"] = tool_calls
        if not delta:
            return b""
        if not self._sent_role:
            self._sent_role = True
            delta = {"role": "assistant", **delta}
        choice = {"index": 0, "delta": delta, "finish_reason": None}
        return _sse(self._envelope([choice], self._model(native)))

    def _text_chunk(self, native: Mapping[str, Any]) -> bytes:
        text = native.get("response")
        if not text:
            return b""
        choice = {"text": text, "index": 0, "logprobs": None, "finish_reason": None}
        return _sse(self._envelope([choice], self._model(native)))

    def _final_chunks(self, native: Mapping[str, Any]) -> bytes:
        model = self._model(native)
        reason = _finish_reason(native, self._tool_calls_seen > 0)
        if self._chat:
            choice: dict[str, Any] = {"index": 0, "delta": {}, "finish_reason": reason}
        else:
            choice = {"text": "", "index": 0, "logprobs": None, "finish_reason": reason}
        out = _sse(self._envelope([choice], model))
        if self._call.include_usage:
            usage_chunk = self._envelope([], model)
            usage_chunk["usage"] = _usage(native)
            out += _sse(usage_chunk)
        return out
