"""Shared bounded base64 decoder and SHA-256 verifier for field report attachments."""

from __future__ import annotations

import base64
import binascii
from hashlib import sha256


def verified_attachment_bytes(content_base64: str, *, max_bytes: int) -> tuple[bytes, str]:
    """Decode strict base64 bytes within ``[1, max_bytes]`` and return ``(data, sha256)``."""
    if not isinstance(content_base64, str) or not content_base64 or max_bytes < 1:
        raise ValueError("attachment content is required")
    max_encoded_length = ((max_bytes + 2) // 3) * 4
    if len(content_base64) > max_encoded_length:
        raise ValueError("attachment content exceeds maximum allowed size")
    try:
        data = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("attachment content must be valid base64") from exc
    if not data or len(data) > max_bytes:
        raise ValueError("attachment content size is out of bounds")
    return data, sha256(data).hexdigest()


__all__ = ["verified_attachment_bytes"]
