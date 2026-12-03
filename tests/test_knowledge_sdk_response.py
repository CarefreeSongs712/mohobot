"""Validate embedding responses before the real SDK can coerce JSON types."""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import openai

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mohobot.knowledge.providers import EmbeddingProvider


def _response(data):
    return {
        "object": "list", "model": "synthetic-model", "data": data,
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }


def _entry(index, vector=None):
    return {"object": "embedding", "index": index,
            "embedding": [1.0, 0.0] if vector is None else vector}


def _provider(handler):
    provider = EmbeddingProvider.__new__(EmbeddingProvider)
    provider.model = "synthetic-model"
    provider.base_url = "https://embedding.invalid/v1"
    provider._client = openai.AsyncOpenAI(
        api_key="synthetic-not-a-secret", base_url=provider.base_url,
        max_retries=0, http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(handler), trust_env=False,
        ),
    )
    return provider


def _json_response(payload):
    # Explicit serialization also permits fault injection of non-standard NaN/Inf.
    return httpx.Response(200, content=json.dumps(payload),
                          headers={"content-type": "application/json"})


async def _assert_rejected(payload, count=2):
    provider = _provider(lambda _: _json_response(payload))
    try:
        try:
            await provider.embed(["synthetic"] * count)
        except RuntimeError:
            pass
        else:
            raise AssertionError(f"malformed raw embedding response accepted: {payload!r}")
    finally:
        await provider.close()
    assert provider._client.is_closed()


async def test_sdk_unordered_response_is_restored_without_type_coercion():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return _json_response(_response([_entry(1, [0, 1]), _entry(0, [1, 0])]))

    provider = _provider(handler)
    try:
        assert await provider.embed(["first", "second"]) == [[1.0, 0.0], [0.0, 1.0]]
        assert requests == [{"model": "synthetic-model", "input": ["first", "second"],
                             "encoding_format": "float"}]
    finally:
        await provider.close()


async def test_sdk_rejects_non_permutation_and_noninteger_raw_indices():
    for indices in ([0, 0], [0, 8], [-1, 0], [0, True], [False, 1],
                    [0, 1.0], [0, "1"], [0, None], [0, 2**80]):
        await _assert_rejected(_response([_entry(i) for i in indices]))
    missing = _entry(1)
    del missing["index"]
    await _assert_rejected(_response([_entry(0), missing]))


async def test_sdk_rejects_raw_boolean_string_and_malformed_vectors():
    for vector in ([True, 0.0], [1.0, False], ["1", 0], [0, "0"],
                   [None, 0], [], [[1.0, 0.0]], [1.0, [0.0]],
                   [float("nan"), 0], [float("inf"), 0], [-float("inf"), 0],
                   [1e100, 0], 7, "AACAPwAAAAA=", {"0": 1, "1": 0}):
        await _assert_rejected(_response([_entry(0), _entry(1, vector)]))
    for second in ({"index": 1}, {"index": 1, "embedding": None}):
        await _assert_rejected(_response([_entry(0), second]))


async def test_sdk_rejects_invalid_top_level_data_and_entry_shapes():
    for payload in (None, [], "not an object", {}, {"data": None}, {"data": {}},
                    {"data": "invalid"}, {"data": []},
                    _response([_entry(0)]), _response([_entry(0)] * 3),
                    _response([_entry(0), None]), _response([_entry(0), []])):
        await _assert_rejected(payload)


async def test_sdk_rejects_non_json_success_response():
    for content in (b"<html>upstream failure</html>", b'{"data":', b"\xff"):
        provider = _provider(lambda _, content=content: httpx.Response(
            200, content=content, headers={"content-type": "application/json"},
        ))
        try:
            try:
                await provider.embed(["synthetic"])
            except RuntimeError:
                pass
            else:
                raise AssertionError("invalid JSON success response accepted")
        finally:
            await provider.close()


async def test_sdk_checks_indices_in_each_http_batch():
    for invalid_tail in (False, True):
        calls = []

        def handler(request):
            body = json.loads(request.content)
            calls.append(body)
            count = len(body["input"])
            indices = list(reversed(range(count)))
            if invalid_tail and len(calls) == 2:
                indices = [16]
            return _json_response(_response([_entry(i) for i in indices]))

        provider = _provider(handler)
        try:
            if invalid_tail:
                try:
                    await provider.embed(["synthetic"] * 17)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("second batch accepted a global rather than local index")
            else:
                assert len(await provider.embed(["synthetic"] * 17)) == 17
            assert [len(body["input"]) for body in calls] == [16, 1]
        finally:
            await provider.close()


async def test_sdk_rejects_dimension_change_between_http_batches():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        count = len(json.loads(request.content)["input"])
        return _json_response(_response([_entry(i, [1.0] * (calls + 1))
                                         for i in range(count)]))

    provider = _provider(handler)
    try:
        try:
            await provider.embed(["synthetic"] * 17)
        except RuntimeError:
            pass
        else:
            raise AssertionError("different HTTP batches used different dimensions")
        assert calls == 2
    finally:
        await provider.close()


async def test_sdk_preserves_http_failure_and_closes_client():
    provider = _provider(lambda _: httpx.Response(503, json={"error": {"message": "offline"}}))
    try:
        try:
            await provider.embed(["synthetic"])
        except openai.APIStatusError as exc:
            assert exc.status_code == 503
        else:
            raise AssertionError("HTTP 503 was accepted")
    finally:
        await provider.close()
    assert provider._client.is_closed()


async def test_sdk_cancellation_does_not_send_following_batch():
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    calls = 0

    async def handler(_):
        nonlocal calls
        calls += 1
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    provider = _provider(handler)
    task = asyncio.create_task(provider.embed(["synthetic"] * 17))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancelled request completed successfully")
        assert cancelled.is_set()
        assert calls == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await provider.close()


async def test_sdk_empty_input_does_not_make_a_request():
    def handler(_):
        raise AssertionError("empty embedding input made an HTTP request")

    provider = _provider(handler)
    try:
        assert await provider.embed([]) == []
    finally:
        await provider.close()
