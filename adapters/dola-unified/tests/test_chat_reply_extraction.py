from __future__ import annotations

import json

from protocol import dola_pure_api as dola


def _block(block_id: str, text: str, *, finished: bool = False) -> dict:
    return {
        "block_id": block_id,
        "content": {"text_block": {"text": text}},
        "is_finish": finished,
    }


def test_final_reply_prefers_complete_stream_text_over_short_brief():
    full = "BASIC-OK-123456"
    events = [
        {
            "event": "STREAM_MSG_NOTIFY",
            "data": {"content": {"content_block": [_block("answer-1", "BASIC-")]}},
        },
        {
            "event": "STREAM_CHUNK",
            "data": {"patch_op": [{"patch_value": {"content_block": [_block("answer-1", "OK-123456")]}}]},
        },
        {
            "event": "SSE_REPLY_END",
            "data": {"end_type": 1, "msg_finish_attr": {"brief": "BASIC-OK-123"}},
        },
    ]

    result = dola.submit_result_from_events(events)

    assert result.final_reply_text == full
    assert result.reply_texts == [full]


def test_parse_sse_streams_notify_and_chunk_text():
    notify = {
        "content": {"content_block": [_block("answer-1", "START-")]},
    }
    chunk = {
        "patch_op": [{"patch_value": {"content_block": [_block("answer-1", "END")]}}],
    }
    lines = [
        f"event: STREAM_MSG_NOTIFY\ndata: {json.dumps(notify)}\n\n",
        f"event: STREAM_CHUNK\ndata: {json.dumps(chunk)}\n\n",
        "event: SSE_REPLY_END\ndata: {\"end_type\":3}\n\n",
    ]

    class Response:
        def iter_lines(self, decode_unicode=False):
            for line in lines:
                for part in line.splitlines():
                    yield part.encode()
                yield b""

    deltas: list[str] = []
    _, error, _, events = dola.parse_sse(Response(), timeout_sec=5, on_delta=deltas.append)

    assert not error
    assert deltas == ["START-", "END"]
    assert len(events) == 3
