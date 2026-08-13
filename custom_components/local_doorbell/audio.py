from __future__ import annotations

import base64
import binascii

MAX_AUDIO_CHUNK_BYTES = 64_000
PCM_FRAME_BYTES = 640


def decode_audio_chunk(value: str) -> bytes:
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("audio must be valid base64") from exc
    if not raw:
        raise ValueError("audio chunk is empty")
    if len(raw) > MAX_AUDIO_CHUNK_BYTES:
        raise ValueError("audio chunk exceeds the 64000-byte limit")
    if len(raw) % PCM_FRAME_BYTES:
        raise ValueError("audio must contain whole 640-byte PCM frames")
    return raw
