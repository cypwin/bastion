"""Translation between Ollama's OpenAI-compatible routes and its native API.

BASTION schedules ``/v1/chat/completions``, ``/v1/completions`` and
``/v1/embeddings`` by rewriting each one as its native twin (``/api/chat``,
``/api/generate``, ``/api/embed``) — the only routes that accept the
``options`` object carrying ``use_mmap`` and ``num_ctx`` — and rewriting the
native answer back into the OpenAI shape. These tests pin both directions.
"""

from __future__ import annotations

import base64
import json
import struct

import pytest

from bastion.openai_compat import (
    TRANSLATED_PATHS,
    StreamTranslator,
    TranslationError,
    error_envelope,
    from_native,
    is_management_path,
    to_native,
)


def _sse_events(raw: bytes) -> list[str]:
    """Split SSE output into the payload of each ``data:`` event."""
    events = []
    for block in raw.decode().split("\n\n"):
        if not block:
            continue
        assert block.startswith("data: "), block
        events.append(block[len("data: "):])
    return events


def _json_events(raw: bytes) -> list[dict]:
    return [json.loads(e) for e in _sse_events(raw) if e != "[DONE]"]


# ── routing table ────────────────────────────────────────────────────────────


class TestRoutingTable:
    def test_three_inference_routes_map_to_native_twins(self):
        assert TRANSLATED_PATHS == {
            "/v1/chat/completions": "/api/chat",
            "/v1/completions": "/api/generate",
            "/v1/embeddings": "/api/embed",
        }

    @pytest.mark.parametrize("path", ["/v1/models", "/v1/models/qwen3:14b"])
    def test_model_listing_is_management(self, path):
        assert is_management_path(path)

    @pytest.mark.parametrize(
        "path", ["/v1/chat/completions", "/v1/messages", "/v1/responses", "/v1/modelsx"],
    )
    def test_inference_paths_are_not_management(self, path):
        assert not is_management_path(path)


# ── request: chat ────────────────────────────────────────────────────────────


class TestChatRequest:
    def test_minimal_chat_maps_to_api_chat_non_streaming_by_default(self):
        call = to_native("/v1/chat/completions", {
            "model": "qwen3:14b",
            "messages": [{"role": "user", "content": "hi"}],
        })
        assert call.native_path == "/api/chat"
        assert call.client_path == "/v1/chat/completions"
        # OpenAI's default is non-streaming; native's is streaming, so the
        # translation must say stream:false out loud.
        assert call.stream is False
        assert call.payload == {
            "model": "qwen3:14b",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": False,
        }

    def test_stream_true_is_carried(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "stream": True,
            "stream_options": {"include_usage": True},
        })
        assert call.stream is True
        assert call.payload["stream"] is True
        assert call.include_usage is True

    def test_missing_model_is_rejected(self):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"messages": []})
        assert exc.value.param == "model"

    def test_messages_must_be_a_list(self):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"model": "m", "messages": "hi"})
        assert exc.value.param == "messages"

    def test_sampling_fields_map_to_options(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [],
            "max_tokens": 64, "temperature": 0.2, "top_p": 0.9, "seed": 7,
            "frequency_penalty": 0.1, "presence_penalty": 0.3, "stop": "END",
        })
        assert call.payload["options"] == {
            "num_predict": 64, "temperature": 0.2, "top_p": 0.9, "seed": 7,
            "frequency_penalty": 0.1, "presence_penalty": 0.3, "stop": ["END"],
        }

    def test_max_completion_tokens_wins_over_max_tokens(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "max_tokens": 10, "max_completion_tokens": 20,
        })
        assert call.payload["options"]["num_predict"] == 20

    def test_absent_sampling_fields_stay_absent(self):
        """The model's own defaults apply; nothing is forced to OpenAI's 1.0."""
        call = to_native("/v1/chat/completions", {"model": "m", "messages": []})
        assert "options" not in call.payload

    def test_extension_options_merge_and_client_wins(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "max_tokens": 10,
            "options": {"num_ctx": 32768, "num_predict": 99},
        })
        assert call.payload["options"] == {"num_ctx": 32768, "num_predict": 99}

    def test_extension_options_must_be_an_object(self):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {
                "model": "m", "messages": [], "options": [1, 2],
            })
        assert exc.value.param == "options"

    def test_keep_alive_is_not_forwarded(self):
        """keep_alive -1 would pin the model; Ollama's own layer has no such field."""
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "keep_alive": -1,
        })
        assert "keep_alive" not in call.payload

    def test_a_picture_becomes_a_message_of_its_own(self):
        """As in Ollama's own layer: a picture keeps its place among the words."""
        png = base64.b64encode(b"\x89PNG fake").decode()
        call = to_native("/v1/chat/completions", {
            "model": "m",
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "what is"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
                {"type": "text", "text": "this?"},
            ]}],
        })
        assert call.payload["messages"] == [
            {"role": "user", "content": "what is"},
            {"role": "user", "content": "", "images": [png]},
            {"role": "user", "content": "this?"},
        ]

    def test_words_beside_each_other_stay_one_message(self):
        def text(words: str) -> dict:
            return {"type": "text", "text": words}

        def picture(data: str) -> dict:
            return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}

        call = to_native("/v1/chat/completions", {
            "model": "m",
            "messages": [
                {"role": "user", "content": [
                    picture("QUFB"), picture("QkJC"), text("two cats"), text("which is older?"),
                ]},
                {"role": "user", "content": [text("a file"), text("a question")]},
                {"role": "user", "content": []},
            ],
        })
        assert call.payload["messages"] == [
            {"role": "user", "content": "", "images": ["QUFB"]},
            {"role": "user", "content": "", "images": ["QkJC"]},
            {"role": "user", "content": "two cats\nwhich is older?"},
            {"role": "user", "content": "a file\na question"},
            {"role": "user", "content": ""},
        ]

    @pytest.mark.parametrize("role", ["system", "developer"])
    def test_a_system_prompt_in_parts_stays_one_message(self, role):
        """Some of Ollama's prompt renderers read only the first system message."""
        call = to_native("/v1/chat/completions", {
            "model": "m",
            "messages": [{"role": role, "content": [
                {"type": "text", "text": "Be brief."}, {"type": "text", "text": "Be kind."},
            ]}],
        })
        assert call.payload["messages"] == [
            {"role": "system", "content": "Be brief.\nBe kind."},
        ]

    def test_an_assistant_turn_in_parts_keeps_its_tool_call(self):
        """Ollama merges neighbouring turns of one role and keeps only their text."""
        call = to_native("/v1/chat/completions", {
            "model": "m",
            "messages": [{
                "role": "assistant",
                "content": [{"type": "text", "text": "let me"}, {"type": "text", "text": "look"}],
                "tool_calls": [{"id": "c", "function": {"name": "look", "arguments": "{}"}}],
            }],
        })
        assert call.payload["messages"] == [{
            "role": "assistant",
            "content": "let me\nlook",
            "tool_calls": [{"id": "c", "function": {"name": "look", "arguments": {}}}],
        }]

    def test_the_parts_of_a_tool_result_stay_one_result(self):
        """One call has one answer; two would leave the model guessing."""
        call = to_native("/v1/chat/completions", {
            "model": "m",
            "messages": [
                {"role": "assistant", "tool_calls": [
                    {"id": "c", "function": {"name": "look", "arguments": "{}"}},
                ]},
                {"role": "tool", "tool_call_id": "c", "content": [
                    {"type": "text", "text": "a cat"}, {"type": "text", "text": "a dog"},
                ]},
            ],
        })
        assert len(call.payload["messages"]) == 2
        result = call.payload["messages"][1]
        assert (result["content"], result["tool_name"]) == ("a cat\na dog", "look")

    def test_remote_image_url_is_refused(self):
        """The broker never fetches URLs on a client's behalf."""
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {
                "model": "m",
                "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                ]}],
            })
        assert exc.value.param == "messages[0].content"

    def test_developer_role_becomes_system(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [{"role": "developer", "content": "be terse"}],
        })
        assert call.payload["messages"] == [{"role": "system", "content": "be terse"}]

    def test_null_content_becomes_empty_string(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [{"role": "assistant", "content": None}],
        })
        assert call.payload["messages"] == [{"role": "assistant", "content": ""}]

    def test_tool_calls_and_tool_results_round_trip(self):
        tools = [{"type": "function", "function": {
            "name": "get_weather", "parameters": {"type": "object"},
        }}]
        call = to_native("/v1/chat/completions", {
            "model": "m",
            "tools": tools,
            "messages": [
                {"role": "user", "content": "weather?"},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
                }]},
                {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
            ],
        })
        assert call.payload["tools"] == tools
        assert call.payload["messages"][1] == {
            "role": "assistant", "content": "",
            "tool_calls": [{
                "id": "call_1",
                "function": {"name": "get_weather", "arguments": {"city": "Paris"}},
            }],
        }
        assert call.payload["messages"][2] == {
            "role": "tool", "content": "sunny", "tool_name": "get_weather",
            "tool_call_id": "call_1",
        }

    def test_the_name_on_a_tool_result_wins_over_the_call_it_answers(self):
        """Ollama's own layer looks at the name first, too."""
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "function": {"name": "from_the_call", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "name": "from_the_result", "content": "1"},
        ]})
        assert call.payload["messages"][1]["tool_name"] == "from_the_result"

    @pytest.mark.parametrize("field", ["reasoning", "name", "tool_call_id"])
    def test_a_message_field_that_is_no_text_is_named(self, field):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {
                "model": "m", "messages": [{"role": "tool", "content": "x", field: {"a": 1}}],
            })
        assert exc.value.param == f"messages[0].{field}"

    def test_a_field_dropped_from_a_message_is_named(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [
            {"role": "user", "name": "ann", "content": "hi"},
            {"role": "assistant", "content": "a", "reasoning": "r", "reasoning_details": [1]},
            {"role": "assistant", "content": "b", "reasoning_details": [2]},
        ]})
        assert call.ignored == ("messages[].name", "messages[].reasoning_details")

    def test_an_answer_sent_back_whole_names_nothing(self):
        """The OpenAI SDK's message has these fields, empty in nearly every answer."""
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [{
            "role": "assistant", "content": "a", "refusal": None, "annotations": [],
            "audio": None, "function_call": None, "tool_calls": None,
        }]})
        assert call.ignored == ()

    @pytest.mark.parametrize("audio", [None, "AAAA", {}, {"data": 5, "format": "wav"}])
    def test_audio_without_its_data_is_refused(self, audio):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"model": "m", "messages": [
                {"role": "user", "content": [{"type": "input_audio", "input_audio": audio}]},
            ]})
        assert exc.value.param == "messages[0].content"

    def test_tool_call_arguments_must_be_json(self):
        with pytest.raises(TranslationError):
            to_native("/v1/chat/completions", {
                "model": "m",
                "messages": [{"role": "assistant", "tool_calls": [{
                    "id": "c", "type": "function",
                    "function": {"name": "f", "arguments": "{not json"},
                }]}],
            })

    def test_response_format_json_object(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "response_format": {"type": "json_object"},
        })
        assert call.payload["format"] == "json"

    def test_response_format_json_schema(self):
        schema = {"type": "object", "properties": {"a": {"type": "string"}}}
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [],
            "response_format": {
                "type": "json_schema", "json_schema": {"name": "x", "schema": schema},
            },
        })
        assert call.payload["format"] == schema

    def test_response_format_text_adds_nothing(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "response_format": {"type": "text"},
        })
        assert "format" not in call.payload

    @pytest.mark.parametrize(
        ("body", "think"),
        [
            ({"reasoning_effort": "none"}, False),
            ({"reasoning_effort": "high"}, "high"),
            ({"reasoning": {"effort": "low"}}, "low"),
            ({"reasoning_effort": "minimal"}, "low"),
            ({"reasoning_effort": "xhigh"}, "max"),
            ({"reasoning_effort": "max"}, "max"),
            ({"reasoning": {"effort": "xhigh"}}, "max"),
            ({"chat_template_kwargs": {"reasoning_effort": "minimal"}}, "low"),
            ({"think": False, "reasoning_effort": "high"}, False),
        ],
    )
    def test_reasoning_maps_to_think(self, body, think):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [], **body})
        assert call.payload["think"] == think

    @pytest.mark.parametrize(
        ("field", "value"),
        [("n", 2), ("logprobs", True)],
    )
    def test_fields_that_change_the_answer_shape_are_refused(self, field, value):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"model": "m", "messages": [], field: value})
        assert exc.value.param == field

    def test_n_of_one_is_accepted(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [], "n": 1})
        assert "n" not in call.payload

    def test_tuning_hints_are_ignored(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "user": "u", "logit_bias": {"1": 2},
            "parallel_tool_calls": False, "tool_choice": "auto", "metadata": {},
        })
        assert set(call.payload) == {"model", "messages", "stream"}


# ── request: completions ─────────────────────────────────────────────────────


class TestCompletionRequest:
    def test_prompt_maps_to_api_generate(self):
        call = to_native("/v1/completions", {
            "model": "m", "prompt": "Once upon", "suffix": "end", "max_tokens": 5,
        })
        assert call.native_path == "/api/generate"
        assert call.payload == {
            "model": "m", "prompt": "Once upon", "suffix": "end", "stream": False,
            "options": {"num_predict": 5},
        }

    def test_single_item_prompt_list_is_unwrapped(self):
        call = to_native("/v1/completions", {"model": "m", "prompt": ["only one"]})
        assert call.payload["prompt"] == "only one"

    @pytest.mark.parametrize("prompt", [["a", "b"], [1, 2, 3], [[1, 2]]])
    def test_multi_or_token_prompts_are_refused(self, prompt):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/completions", {"model": "m", "prompt": prompt})
        assert exc.value.param == "prompt"

    @pytest.mark.parametrize(
        ("field", "value"),
        [("echo", True), ("best_of", 3), ("n", 2), ("logprobs", 2)],
    )
    def test_fields_that_change_the_answer_shape_are_refused(self, field, value):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/completions", {"model": "m", "prompt": "x", field: value})
        assert exc.value.param == field


# ── request: embeddings ──────────────────────────────────────────────────────


class TestEmbeddingRequest:
    def test_input_maps_to_api_embed_and_never_streams(self):
        call = to_native("/v1/embeddings", {
            "model": "nomic-embed-text", "input": ["a", "b"], "dimensions": 256,
        })
        assert call.native_path == "/api/embed"
        assert call.stream is False
        assert call.payload == {
            "model": "nomic-embed-text", "input": ["a", "b"], "dimensions": 256,
        }

    @pytest.mark.parametrize("value", [[1, 2, 3], [[1, 2], [3]]])
    def test_token_array_input_is_refused(self, value):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/embeddings", {"model": "m", "input": value})
        assert exc.value.param == "input"

    def test_unknown_encoding_format_is_refused(self):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/embeddings", {"model": "m", "input": "a", "encoding_format": "int8"})
        assert exc.value.param == "encoding_format"

    def test_unknown_path_is_refused(self):
        with pytest.raises(TranslationError):
            to_native("/v1/messages", {"model": "m"})


# ── answer: non-streaming ────────────────────────────────────────────────────


_NATIVE_COUNTS = {"prompt_eval_count": 11, "eval_count": 7}


class TestNonStreamingAnswer:
    def test_chat_answer_shape(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": []})
        out = from_native(call, {
            "model": "qwen3:14b", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "hello", "thinking": "hmm"},
            **_NATIVE_COUNTS,
        }, created=1700000000, response_id="chatcmpl-abc")
        assert out == {
            "id": "chatcmpl-abc",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "qwen3:14b",
            "system_fingerprint": "fp_ollama",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "hello", "reasoning": "hmm"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }

    def test_chat_tool_calls_get_ids_and_string_arguments(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": []})
        out = from_native(call, {
            "model": "m", "done": True, "done_reason": "stop",
            "message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": "get_weather", "arguments": {"city": "Paris"}}},
            ]},
        }, created=1, response_id="chatcmpl-x")
        choice = out["choices"][0]
        assert choice["finish_reason"] == "tool_calls"
        (tool_call,) = choice["message"]["tool_calls"]
        assert tool_call["id"].startswith("call_")
        assert tool_call["type"] == "function"
        assert tool_call["function"] == {"name": "get_weather", "arguments": '{"city": "Paris"}'}

    def test_length_cut_maps_to_length(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": []})
        out = from_native(call, {
            "model": "m", "done": True, "done_reason": "length",
            "message": {"role": "assistant", "content": "trunc"},
        }, created=1, response_id="chatcmpl-x")
        assert out["choices"][0]["finish_reason"] == "length"
        assert out["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def test_completion_answer_shape(self):
        call = to_native("/v1/completions", {"model": "m", "prompt": "x"})
        out = from_native(call, {
            "model": "m", "response": " there", "done": True, "done_reason": "stop",
            **_NATIVE_COUNTS,
        }, created=5, response_id="cmpl-1")
        assert out == {
            "id": "cmpl-1", "object": "text_completion", "created": 5, "model": "m",
            "system_fingerprint": "fp_ollama",
            "choices": [{"text": " there", "index": 0, "logprobs": None, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
        }

    def test_embedding_answer_shape(self):
        call = to_native("/v1/embeddings", {"model": "e", "input": ["a", "b"]})
        out = from_native(call, {
            "model": "e", "embeddings": [[0.5, 1.0], [0.25, 2.0]], "prompt_eval_count": 4,
        }, created=1, response_id="unused")
        assert out == {
            "object": "list",
            "data": [
                {"object": "embedding", "embedding": [0.5, 1.0], "index": 0},
                {"object": "embedding", "embedding": [0.25, 2.0], "index": 1},
            ],
            "model": "e",
            "usage": {"prompt_tokens": 4, "total_tokens": 4},
        }

    def test_embedding_base64_packs_little_endian_float32(self):
        call = to_native("/v1/embeddings", {
            "model": "e", "input": "a", "encoding_format": "base64",
        })
        out = from_native(call, {"model": "e", "embeddings": [[0.5, -1.0]]},
                          created=1, response_id="unused")
        packed = base64.b64decode(out["data"][0]["embedding"])
        assert struct.unpack("<2f", packed) == (0.5, -1.0)


# ── answer: streaming ────────────────────────────────────────────────────────


def _ndjson(*objs: dict) -> bytes:
    return b"".join(json.dumps(o).encode() + b"\n" for o in objs)


class TestStreamingAnswer:
    def _chat_call(self, include_usage: bool = False):
        body = {"model": "m", "messages": [], "stream": True}
        if include_usage:
            body["stream_options"] = {"include_usage": True}
        return to_native("/v1/chat/completions", body)

    def test_chat_stream_emits_chunks_finish_and_done(self):
        tr = StreamTranslator(self._chat_call(), created=9, response_id="chatcmpl-s")
        raw = tr.feed(_ndjson(
            {"model": "m", "message": {"role": "assistant", "content": "Hel"}, "done": False},
            {"model": "m", "message": {"role": "assistant", "content": "lo"}, "done": False},
            {"model": "m", "message": {"role": "assistant", "content": ""}, "done": True,
             "done_reason": "stop", **_NATIVE_COUNTS},
        )) + tr.finish()
        events = _sse_events(raw)
        assert events[-1] == "[DONE]"
        chunks = _json_events(raw)
        assert all(c["object"] == "chat.completion.chunk" for c in chunks)
        assert all(c["id"] == "chatcmpl-s" and c["created"] == 9 for c in chunks)
        assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Hel"}
        assert chunks[1]["choices"][0]["delta"] == {"content": "lo"}
        assert chunks[-1]["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}
        assert all("usage" not in c for c in chunks)

    def test_include_usage_adds_a_usage_chunk_before_done(self):
        tr = StreamTranslator(self._chat_call(include_usage=True), created=1, response_id="c")
        raw = tr.feed(_ndjson(
            {"model": "m", "message": {"content": "x"}, "done": False},
            {"model": "m", "message": {"content": ""}, "done": True,
             "done_reason": "stop", **_NATIVE_COUNTS},
        )) + tr.finish()
        chunks = _json_events(raw)
        assert chunks[-1]["choices"] == []
        assert chunks[-1]["usage"] == {
            "prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18,
        }

    def test_a_line_split_across_chunks_is_reassembled(self):
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c")
        line = _ndjson({"model": "m", "message": {"content": "whole"}, "done": False})
        out = tr.feed(line[:10])
        assert out == b""  # nothing emitted for half a line
        out += tr.feed(line[10:])
        assert _json_events(out)[0]["choices"][0]["delta"]["content"] == "whole"

    def test_each_native_line_reaches_the_line_hook(self):
        seen: list[bytes] = []
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c", on_line=seen.append)
        tr.feed(_ndjson({"message": {"content": "a"}, "done": False}))
        tr.feed(b'{"done": true, "eval_count": 3}')  # final line without a newline
        tr.finish()
        assert [json.loads(s) for s in seen] == [
            {"message": {"content": "a"}, "done": False},
            {"done": True, "eval_count": 3},
        ]

    def test_thinking_and_tool_calls_stream_as_deltas(self):
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c")
        raw = tr.feed(_ndjson(
            {"message": {"content": "", "thinking": "let me see"}, "done": False},
            {"message": {"content": "", "tool_calls": [
                {"function": {"name": "f", "arguments": {"a": 1}}},
            ]}, "done": False},
            {"message": {"content": ""}, "done": True, "done_reason": "stop"},
        )) + tr.finish()
        chunks = _json_events(raw)
        assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "reasoning": "let me see"}
        tool_delta = chunks[1]["choices"][0]["delta"]["tool_calls"][0]
        assert tool_delta["index"] == 0
        assert tool_delta["id"].startswith("call_")
        assert tool_delta["function"] == {"name": "f", "arguments": '{"a": 1}'}
        assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"

    def test_upstream_error_line_becomes_an_error_event(self):
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c")
        raw = tr.feed(_ndjson({"error": "model crashed"})) + tr.finish()
        (err,) = _json_events(raw)
        assert err["error"]["message"] == "model crashed"
        assert _sse_events(raw)[-1] == "[DONE]"

    def test_a_stream_that_stops_before_its_last_line_ends_with_an_error(self):
        """A client that got half an answer and then [DONE] took it for a whole one."""
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c")
        raw = tr.feed(_ndjson({"message": {"content": "half"}, "done": False})) + tr.finish()
        assert "broke off" in _json_events(raw)[-1]["error"]["message"]
        assert tr.broke_off

    def test_control_a_whole_stream_did_not_break_off(self):
        tr = StreamTranslator(self._chat_call(), created=1, response_id="c")
        tr.feed(_ndjson({"message": {"content": "all"}, "done": True}))
        assert "error" not in _json_events(tr.finish() or b"")
        assert not tr.broke_off

    def test_completion_stream_shape(self):
        call = to_native("/v1/completions", {"model": "m", "prompt": "x", "stream": True})
        tr = StreamTranslator(call, created=1, response_id="cmpl-s")
        raw = tr.feed(_ndjson(
            {"model": "m", "response": "a", "done": False},
            {"model": "m", "response": "", "done": True, "done_reason": "length"},
        )) + tr.finish()
        chunks = _json_events(raw)
        assert chunks[0]["object"] == "text_completion"
        assert chunks[0]["choices"][0] == {
            "text": "a", "index": 0, "logprobs": None, "finish_reason": None,
        }
        assert chunks[-1]["choices"][0]["finish_reason"] == "length"

    def test_embeddings_cannot_stream(self):
        call = to_native("/v1/embeddings", {"model": "e", "input": "a"})
        with pytest.raises(ValueError):
            StreamTranslator(call, created=1, response_id="x")


# ── errors ───────────────────────────────────────────────────────────────────


class TestErrorEnvelope:
    @pytest.mark.parametrize(
        ("status", "kind"),
        [(400, "invalid_request_error"), (404, "invalid_request_error"),
         (429, "rate_limit_error"), (503, "api_error"), (500, "api_error")],
    )
    def test_envelope_type_follows_status(self, status, kind):
        assert error_envelope("boom", status) == {
            "error": {"message": "boom", "type": kind, "param": None, "code": None},
        }

    def test_code_and_param_are_carried(self):
        env = error_envelope("busy", 503, code="draining", param="model")
        assert env["error"]["code"] == "draining"
        assert env["error"]["param"] == "model"


# ── malformed and null fields (review of the first cut) ──────────────────────


class TestMalformedFields:
    """A wrongly typed field is a 400 naming it, never an uncaught 500."""

    @pytest.mark.parametrize(
        ("body", "param"),
        [
            ({"stop": 5}, "stop"),
            ({"stop": ["ok", 5]}, "stop"),
            ({"response_format": {"type": "json_schema", "json_schema": "x"}},
             "response_format"),
            ({"messages": [{"role": "tool", "tool_call_id": ["x"], "content": "r"}]},
             "messages[0].tool_call_id"),
            ({"messages": [{"role": "assistant", "tool_calls": [
                {"id": ["x"], "function": {"name": "f", "arguments": "{}"}},
            ]}]}, "messages[0].tool_calls"),
            ({"messages": [{"role": "user", "content": [{"type": "text", "text": 5}]}]},
             "messages[0].content"),
            ({"messages": [{"role": "user", "content": 7}]}, "messages[0].content"),
            ({"messages": [{"role": 3, "content": "x"}]}, "messages[0].role"),
        ],
    )
    def test_wrong_types_are_translation_errors(self, body, param):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"model": "m", "messages": [], **body})
        assert exc.value.param == param


class TestExplicitNulls:
    """OpenAI accepts JSON null for an optional field; it means 'not set'."""

    def test_null_stream_means_not_streaming(self):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [], "stream": None})
        assert call.stream is False

    def test_null_max_completion_tokens_falls_back_to_max_tokens(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "max_completion_tokens": None, "max_tokens": 7,
        })
        assert call.payload["options"]["num_predict"] == 7

    def test_null_encoding_format_means_float(self):
        call = to_native("/v1/embeddings", {"model": "e", "input": "a", "encoding_format": None})
        assert call.encoding_format == "float"


# ── fields other local servers take ──────────────────────────────────────────


class TestFieldsBeyondOpenAI:
    """Clients of llama.cpp and vLLM send more than OpenAI defines.

    Ollama takes most of it under the same name. It used to vanish without a word.
    """

    @pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions"])
    def test_sampling_fields_ollama_knows_are_passed_on(self, path):
        extra = {
            "top_k": 20, "min_p": 0.0, "typical_p": 0.7, "repeat_penalty": 1.1,
            "repeat_last_n": 64,
        }
        call = to_native(path, {"model": "m", "messages": [], "prompt": "p", **extra})
        assert call.payload["options"] == extra
        assert not set(call.ignored) & set(extra)

    def test_the_clients_own_options_still_win(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "top_k": 20, "options": {"top_k": 5},
        })
        assert call.payload["options"]["top_k"] == 5

    @pytest.mark.parametrize(
        ("body", "think"),
        [
            ({"chat_template_kwargs": {"enable_thinking": False}}, False),
            ({"chat_template_kwargs": {"enable_thinking": True}}, True),
            ({"chat_template_kwargs": {"reasoning_effort": "low"}}, "low"),
            ({"chat_template_kwargs": {"reasoning_effort": "none"}}, False),
            # off is off, whatever effort stands beside it
            ({"chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "high"}},
             False),
            # null means "not set"
            ({"chat_template_kwargs": {"enable_thinking": False}, "think": None}, False),
            # what the request says in its own field comes first
            ({"chat_template_kwargs": {"enable_thinking": True}, "think": False}, False),
            ({"chat_template_kwargs": {"enable_thinking": True}, "reasoning_effort": "none"},
             False),
        ],
    )
    def test_the_thinking_switch_is_understood(self, body, think):
        call = to_native("/v1/chat/completions", {"model": "m", "messages": [], **body})
        assert call.payload["think"] == think
        assert call.ignored == ()

    @pytest.mark.parametrize("value", [None, {}, {"enable_thinking": None}])
    def test_an_empty_template_setting_changes_nothing(self, value):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "chat_template_kwargs": value,
        })
        assert "think" not in call.payload
        assert call.ignored == ()

    def test_a_template_setting_must_be_an_object(self):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {
                "model": "m", "messages": [], "chat_template_kwargs": "x",
            })
        assert exc.value.param == "chat_template_kwargs"

    @pytest.mark.parametrize("value", ["no", 0, [False]])
    def test_the_thinking_switch_must_be_a_boolean(self, value):
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {
                "model": "m", "messages": [], "chat_template_kwargs": {"enable_thinking": value},
            })
        assert exc.value.param == "chat_template_kwargs"

    @pytest.mark.parametrize("field", ["top_k", "min_p", "temperature", "repeat_penalty", "seed"])
    @pytest.mark.parametrize("value", ["40", [1], {}, True])
    def test_a_sampling_field_must_be_a_number(self, field, value):
        """Ollama answers a 500 to these, and that counts against its health."""
        with pytest.raises(TranslationError) as exc:
            to_native("/v1/chat/completions", {"model": "m", "messages": [], field: value})
        assert exc.value.param == field

    @pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/completions"])
    @pytest.mark.parametrize("field", ["max_tokens", "max_completion_tokens"])
    @pytest.mark.parametrize("value", ["100", [1], {}, True])
    def test_the_answers_length_must_be_a_number(self, path, field, value):
        body = {"model": "m", "messages": [], "prompt": "x", field: value}
        with pytest.raises(TranslationError) as exc:
            to_native(path, body)
        assert exc.value.param == field

    def test_what_cannot_be_passed_on_is_named(self):
        call = to_native("/v1/chat/completions", {
            "model": "m", "messages": [], "logit_bias": {"1": 2}, "tool_choice": "required",
            "grammar": "root ::= x", "chat_template_kwargs": {"date": "today"},
        })
        assert call.ignored == (
            "chat_template_kwargs.date", "grammar", "logit_bias", "tool_choice",
        )

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("/v1/chat/completions", {
                "messages": [], "n": 1, "logprobs": False, "stream": True,
                "stream_options": {"include_usage": True}, "max_tokens": 1, "stop": "x",
                "temperature": 0, "top_p": 1, "seed": 1, "frequency_penalty": 0,
                "presence_penalty": 0, "tools": [], "response_format": {"type": "text"},
                "reasoning": {"effort": "low"}, "options": {}, "user": "u", "metadata": {},
                "store": False, "service_tier": "auto", "logit_bias": None,
            }),
            ("/v1/completions", {"prompt": "p", "suffix": "s", "echo": False, "best_of": 1}),
            ("/v1/embeddings", {
                "input": "x", "encoding_format": "float", "dimensions": 8, "user": "u",
            }),
        ],
    )
    def test_control_what_is_used_or_makes_no_difference_is_not_named(self, path, body):
        assert to_native(path, {"model": "m", **body}).ignored == ()

    def test_the_embedding_route_names_what_it_drops_too(self):
        assert to_native("/v1/embeddings", {
            "model": "m", "input": "x", "truncate": True,
        }).ignored == ("truncate",)
