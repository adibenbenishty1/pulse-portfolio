import re

import pytest

from api.services.idempotency import (
    IdempotencyConflict,
    request_fingerprint,
    verify_fingerprint,
)


def test_stable_fingerprint() -> None:
    kwargs = {"original_filename": 'report "שלום".txt', "content_type": "text/plain"}
    digest = request_fingerprint(b"data", **kwargs)
    assert re.fullmatch("[0-9a-f]{64}", digest)
    assert digest == request_fingerprint(b"data", **kwargs)
    verify_fingerprint(digest, digest)


@pytest.mark.parametrize(
    ("content", "filename", "media_type"),
    [
        (b"changed", "ab", "c/d"),
        (b"data", "a", "c/d"),
        (b"data", "ab", "x/d"),
        (b"data", "a", "bc/d"),
    ],
)
def test_changed_inputs_conflict(
    content: bytes, filename: str, media_type: str
) -> None:
    persisted = request_fingerprint(b"data", original_filename="ab", content_type="c/d")
    incoming = request_fingerprint(
        content, original_filename=filename, content_type=media_type
    )
    with pytest.raises(IdempotencyConflict):
        verify_fingerprint(incoming, persisted)
