"""Tests for PipelineStorage: what is saved is what the next run loads.

No network: the blob clients are replaced by an in-memory blob.

Run from the repo root:  python -m pytest -q
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

from shared.storage import PipelineStorage

PEOPLE = {"E1": {"employee_id": "E1", "first_name": "Zoë"}}


class NoCredential:
    """Accepted by the SDK's constructors; nothing here ever signs in."""

    def get_token(self, *scopes, **kwargs):
        raise AssertionError("a test tried to reach Azure")


class FakeBlob:
    """One blob, with the conditional writes the snapshot relies on."""

    def __init__(self):
        self.body, self.version = None, 0

    def download_blob(self):
        if self.body is None:
            raise ResourceNotFoundError("no such blob")
        return SimpleNamespace(
            readall=lambda: self.body, properties=SimpleNamespace(etag=f"v{self.version}"),
        )

    def upload_blob(self, body, overwrite, etag=None, match_condition=None):
        if self.body is not None and not overwrite:
            raise ResourceExistsError("already there")
        if match_condition is MatchConditions.IfNotModified and etag != f"v{self.version}":
            raise ResourceModifiedError("changed since it was read")
        self.body, self.version = body.encode("utf-8"), self.version + 1


@pytest.fixture
def storage():
    made = PipelineStorage("stexample", NoCredential(), "hr-feed", "jml-state", "jml-events")
    made._snapshot = FakeBlob()
    return made


def test_before_the_first_export_there_is_no_snapshot(storage):
    assert storage.load_snapshot() == (None, None, None)


def test_a_saved_snapshot_loads_with_the_time_its_export_was_written(storage):
    storage.save_snapshot(PEOPLE, "day1.csv", None, "2026-11-15T12:00:00+00:00")

    assert storage.load_snapshot() == (PEOPLE, "v1", "2026-11-15T12:00:00+00:00")


def test_a_snapshot_from_before_times_were_recorded_still_loads(storage):
    storage._snapshot.upload_blob('{"source": "day1.csv", "employees": {}}', overwrite=False)

    assert storage.load_snapshot() == ({}, "v1", None)


@pytest.mark.parametrize("etag, error", [(None, ResourceExistsError), ("v1", ResourceModifiedError)])
def test_a_save_fails_if_another_run_saved_first(storage, etag, error):
    storage.save_snapshot(PEOPLE, "a.csv", None)
    storage.save_snapshot(PEOPLE, "b.csv", "v1")

    with pytest.raises(error):
        storage.save_snapshot({}, "late.csv", etag)

    assert storage.load_snapshot()[0] == PEOPLE


def test_an_export_is_read_without_its_byte_order_mark_and_its_time_is_in_utc(storage):
    written = datetime(2026, 11, 15, 7, 0, tzinfo=timezone(timedelta(hours=-5)))
    storage._feed = SimpleNamespace(download_blob=lambda name: SimpleNamespace(
        readall=lambda: b"\xef\xbb\xbfemployee_id\n", properties=SimpleNamespace(last_modified=written),
    ))

    assert storage.read_feed("day1.csv") == ("employee_id\n", "2026-11-15T12:00:00+00:00")
