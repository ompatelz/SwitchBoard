"""Unit tests for deterministic mock-response construction."""

import pytest

from switchboard.contracts import ChatCompletionRequest, ChatMessage
from switchboard.mock_provider import (
    MOCK_CREATED_TIMESTAMP,
    MockGenerationRequest,
    build_mock_chat_completion,
    build_mock_response,
    build_mock_stream_chunks,
)
from switchboard.routing import FAST_FIXTURE_MODEL
from switchboard.semantic_policy import STATIC_FIXTURE_MODEL


def test_same_request_produces_same_response() -> None:
    """Determinism must not depend on object identity or invocation order."""
    first_request = MockGenerationRequest(prompt="Explain ASGI", seed=7)
    second_request = MockGenerationRequest(prompt="Explain ASGI", seed=7)

    assert build_mock_response(first_request) == build_mock_response(second_request)


def test_semantically_different_request_changes_response_id() -> None:
    """A changed validated input must produce a different identity."""
    first = build_mock_response(MockGenerationRequest(prompt="Explain ASGI", seed=7))
    second = build_mock_response(MockGenerationRequest(prompt="Explain WSGI", seed=7))

    assert first.id != second.id


def test_chat_completion_fixture_is_deterministic_and_openai_shaped() -> None:
    """Equivalent validated chat requests produce one stable completion choice."""
    request = ChatCompletionRequest(
        model="mock-v1",
        messages=[ChatMessage(role="user", content="Explain ASGI in two words")],
    )

    first = build_mock_chat_completion(request)
    second = build_mock_chat_completion(request)

    assert first == second
    assert first.id == "chatcmpl-mock-8859fb36e162c6d5e84f53b1"
    assert first.object == "chat.completion"
    assert first.created == MOCK_CREATED_TIMESTAMP
    assert first.model == "mock-v1"
    assert first.choices[0].message.role == "assistant"
    assert first.choices[0].message.content == "Deterministic mock completion 8859fb36e162c6d5"
    assert first.choices[0].finish_reason == "stop"
    assert first.usage.prompt_tokens == 5
    assert first.usage.total_tokens == (first.usage.prompt_tokens + first.usage.completion_tokens)


def test_static_definition_fixture_answers_match_for_reviewed_paraphrases() -> None:
    source = ChatCompletionRequest(
        model="static-definition-fixture-v1",
        messages=[ChatMessage(role="user", content="What is a stack?")],
    )
    target = ChatCompletionRequest(
        model="static-definition-fixture-v1",
        messages=[ChatMessage(role="user", content="Define a stack?")],
    )
    first = build_mock_chat_completion(source)
    second = build_mock_chat_completion(target)
    assert first.choices[0].message.content == second.choices[0].message.content
    streamed = "".join(
        chunk.choices[0].delta.content or "" for chunk in build_mock_stream_chunks(target)
    )
    assert streamed == second.choices[0].message.content


@pytest.mark.parametrize(
    ("subject", "fast_is_correct"),
    [("stack", True), ("linked list", True), ("heap", False), ("hash table", False)],
)
def test_fast_fixture_has_stable_quality_by_subject(subject: str, fast_is_correct: bool) -> None:
    messages = [ChatMessage(role="user", content=f"Define a {subject}?")]
    request = ChatCompletionRequest(model=FAST_FIXTURE_MODEL, messages=messages)
    fast = build_mock_chat_completion(request)
    capable = build_mock_chat_completion(
        ChatCompletionRequest(model=STATIC_FIXTURE_MODEL, messages=messages)
    )
    fast_content = fast.choices[0].message.content
    assert (fast_content == capable.choices[0].message.content) is fast_is_correct
    assert not fast_content.startswith("Deterministic mock completion")
    assert fast.model == FAST_FIXTURE_MODEL
    assert fast == build_mock_chat_completion(request)

    chunks = build_mock_stream_chunks(
        ChatCompletionRequest(model=FAST_FIXTURE_MODEL, messages=messages, stream=True)
    )
    assert all(chunk.model == fast.model and chunk.id == fast.id for chunk in chunks)
    assert "".join(chunk.choices[0].delta.content or "" for chunk in chunks) == fast_content


def test_fast_fixture_uses_digest_for_unrecognized_prompts() -> None:
    request = ChatCompletionRequest(
        model=FAST_FIXTURE_MODEL,
        messages=[ChatMessage(role="user", content="Define a binary search tree?")],
    )
    first = build_mock_chat_completion(request)
    assert first == build_mock_chat_completion(request)
    assert first.choices[0].message.content.startswith("Deterministic mock completion")
