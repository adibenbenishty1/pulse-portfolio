from datetime import UTC
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from api.db.registrations import RegistrationDetails, add_registration, get_registration
from api.models import Document, Job, Registration


@pytest.mark.integration
def test_lookup_survives_transaction_and_session_close(database: Session) -> None:
    digest = "a" * 64
    with database.begin() as transaction:
        assert get_registration(database, uuid4()) is None
        for _ in range(2):
            request_id = uuid4()
            document = Document(
                original_filename="example.txt",
                storage_key=str(uuid4()),
                content_type="text/plain",
                file_size_bytes=1,
                sha256="b" * 64,
            )
            job = Job(document=document)
            add_registration(
                database, request_id=request_id, job=job, request_fingerprint=digest
            )
            database.flush()
            request = database.get(Registration, request_id)
            assert request.created_at.utcoffset() == UTC.utcoffset(None)
            expected = RegistrationDetails(request_id, document.id, job.id, digest)
            result = get_registration(database, request_id)
            assert result == expected
            assert database.get_transaction() is transaction
    database.close()
    assert result == expected
