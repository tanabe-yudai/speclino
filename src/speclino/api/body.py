"""リクエストの body の読み取り。"""

from __future__ import annotations

from fastapi import Request

from speclino.api.errors import api_error

MAX_BODY_BYTES = 512 * 1024


async def read_limited(request: Request) -> bytes:
    """ストリームを読みながら、上限を超えたところで 413 にして打ち切る。"""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise api_error(413, "payload_too_large", "本文が大きすぎる（512KB まで）")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise api_error(413, "payload_too_large", "本文が大きすぎる（512KB まで）")
        chunks.append(chunk)
    return b"".join(chunks)
