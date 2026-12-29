"""Fingerprint validated uploads using their effective registration metadata."""

import hashlib
import json


class IdempotencyConflict(Exception):
    """The request ID was already used for different registration inputs."""

    def __init__(self, *, raced: bool = False) -> None:
        super().__init__("Request ID already used for a different upload")
        self.raced = raced


def request_fingerprint(
    content: bytes, *, original_filename: str, content_type: str
) -> str:
    inputs = [hashlib.sha256(content).hexdigest(), original_filename, content_type]
    encoded = json.dumps(inputs, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )
    return hashlib.sha256(encoded).hexdigest()


def verify_fingerprint(incoming: str, persisted: str, *, raced: bool = False) -> None:
    if incoming != persisted:
        raise IdempotencyConflict(raced=raced)
