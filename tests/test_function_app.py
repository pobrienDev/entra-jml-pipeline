"""Tests for the trigger wrappers in function_app.py: what the parser reads
and queues for an upload, and that a processor failure reaches the queue.

No Azure: storage and Microsoft Graph are replaced by in-memory fakes, and
the functions are called directly with hand-built trigger payloads.

Run from the repo root:  python -m pytest -q
"""

import json

import azure.functions as func
import pytest
from test_onboard import CONFIG, GROUPS, FakeDirectory

import function_app
from shared.events import EventFailed, UnsupportedEvent

ACCOUNT = "stexample"
FEED = "https://stexample.blob.core.windows.net/hr-feed/"
HEADER = "employee_id,first_name,last_name,department,title,manager_id,start_date,status\n"
DAY_ONE = HEADER + (
    "E1,Grace,Hopper,Engineering,Engineering Manager,,,\n"
    "E2,Ada,Byron,Engineering,Software Engineer,E1,,\n"
)


class FakeStorage:
    """In-memory stand-in for shared.storage.PipelineStorage."""

    account = ACCOUNT
    feed_container = "hr-feed"

    def __init__(self, blobs=None, snapshot=None):
        self.blobs = dict(blobs or {})
        self.snapshot = snapshot
        self.sent = []          # (event, delay_seconds)
        self.saved = []         # (employees, source, etag)
        self.fail_send_after = None
        self.modified = {}      # blob name -> when it was written
        self.applied = None     # when the applied export was written

    def read_feed(self, blob_name):
        return self.blobs[blob_name], self.modified.get(blob_name, "2026-11-15T12:00:00+00:00")

    def load_snapshot(self):
        if self.snapshot is None:
            return None, None, None
        return self.snapshot, "etag-1", self.applied

    def save_snapshot(self, employees, source, etag, source_modified=None):
        self.saved.append((employees, source, etag))
        self.snapshot = employees
        self.applied = source_modified

    def send(self, event, delay_seconds=0):
        if self.fail_send_after is not None and len(self.sent) >= self.fail_send_after:
            raise RuntimeError("queue unavailable")
        self.sent.append((event, delay_seconds))


class FakeAudit:
    """In-memory stand-in for shared.audit.AuditLog."""

    def __init__(self):
        self.rows = []

    def write(self, actions, source="", event_type="", dry_run=False, attempt=1):
        for action in actions:
            self.rows.append({**action, "source": source, "event_type": event_type,
                              "dry_run": dry_run, "attempt": attempt})


@pytest.fixture
def wired(monkeypatch):
    """The Function app with fakes in place of storage, Graph and settings."""
    storage, directory = FakeStorage({"day1.csv": DAY_ONE}), FakeDirectory()
    monkeypatch.setattr(function_app, "_state", {
        "storage": storage, "graph": directory, "config": CONFIG,
        "groups": (float("inf"), GROUPS), "audit": FakeAudit(),
    })
    monkeypatch.delenv("JML_DRY_RUN", raising=False)
    monkeypatch.delenv("JML_MAX_LEAVE_PERCENT", raising=False)
    return storage, directory


def audit_rows():
    return function_app._state["audit"].rows


parser = function_app.parser.build().get_user_function()
processor = function_app.processor.build().get_user_function()


def upload(url):
    return func.EventGridEvent(
        id="1", data={"url": url, "api": "PutBlob"}, topic="t",
        subject="/blobServices/default/containers/hr-feed/blobs/" + url.rpartition("/")[2],
        event_type="Microsoft.Storage.BlobCreated", event_time=None, data_version="1",
    )


class FakeQueueMessage:
    """The two things the processor reads from a queue message."""

    def __init__(self, body, dequeue_count):
        self._body = body
        self.dequeue_count = dequeue_count

    def get_body(self):
        return self._body


def message(event, dequeue_count=1):
    return FakeQueueMessage(json.dumps(event).encode(), dequeue_count)


# --- parser ---------------------------------------------------------------------

def test_an_upload_queues_joins_now_and_manager_messages_for_later(wired):
    storage, _ = wired

    parser(upload(FEED + "day1.csv"))

    assert [(e["type"], e["employee"]["employee_id"], delay) for e, delay in storage.sent] == [
        ("join", "E1", 0), ("join", "E2", 0), ("manager", "E2", function_app.MANAGER_DELAY_SECONDS),
    ]
    assert all(e["source"] == "day1.csv" for e, _ in storage.sent)
    assert function_app.MANAGER_DELAY_SECONDS > 0


def test_the_snapshot_is_saved_after_the_messages_with_the_etag_it_was_loaded_with(wired):
    storage, _ = wired

    parser(upload(FEED + "day1.csv"))

    ((employees, source, etag),) = storage.saved
    assert set(employees) == {"E1", "E2"} and source == "day1.csv"
    assert etag is None            # there was no snapshot before the first export


def test_uploading_the_same_file_again_queues_nothing(wired):
    storage, _ = wired
    parser(upload(FEED + "day1.csv"))
    sent = len(storage.sent)

    parser(upload(FEED + "day1.csv"))

    assert len(storage.sent) == sent
    assert storage.saved[-1][2] == "etag-1"     # written against the snapshot it read


def test_a_failure_while_queueing_leaves_the_snapshot_alone_so_a_redelivery_starts_over(wired):
    storage, _ = wired
    storage.fail_send_after = 1

    with pytest.raises(RuntimeError):
        parser(upload(FEED + "day1.csv"))

    assert storage.saved == [] and storage.snapshot is None


def test_a_file_that_is_not_an_hr_export_is_reported_not_retried(wired, caplog):
    storage, _ = wired
    storage.blobs["notes.csv"] = "name,team\nAda,Engineering\n"

    parser(upload(FEED + "notes.csv"))        # returns normally: no redelivery

    assert storage.sent == [] and storage.saved == []
    assert "rejected" in caplog.text


@pytest.mark.parametrize("url", [
    "https://elsewhere.blob.core.windows.net/hr-feed/day1.csv",     # another storage account
    "https://stexample.blob.core.windows.net/jml-state/day1.csv",   # another container
    "https://stexample.blob.core.windows.net/hr-feed/readme.txt",   # not a CSV
    "https://stexample.blob.core.windows.net.evil.example/hr-feed/day1.csv",
    "",
])
def test_the_parser_only_reads_csvs_from_its_own_feed_container(wired, url):
    storage, _ = wired

    parser(upload(url))

    assert storage.sent == [] and storage.saved == []


def test_a_csv_in_a_folder_inside_the_feed_container_is_read(wired):
    storage, _ = wired
    storage.blobs["2026/day 1.csv"] = DAY_ONE

    parser(upload(FEED + "2026/day%201.csv"))

    assert len(storage.sent) == 3


# --- processor ------------------------------------------------------------------

def test_a_join_message_creates_the_account(wired):
    _, directory = wired
    storage = FakeStorage({"day1.csv": DAY_ONE})
    function_app._state["storage"] = storage
    parser(upload(FEED + "day1.csv"))

    for event, _ in storage.sent:
        processor(message(event))

    assert directory.groups_of("E2") == ["all-staff", "dept-eng"]
    assert directory.managers == {directory.user("E2")["id"]: directory.user("E1")["id"]}


def test_a_failed_event_raises_so_the_queue_retries_and_then_poisons_it(wired):
    _, directory = wired
    directory.fail_group = "g-eng"
    join = {"type": "join", "employee": {
        "employee_id": "E2", "first_name": "Ada", "last_name": "Byron",
        "department": "Engineering", "title": "", "manager_id": "", "start_date": "", "status": "active",
    }}

    with pytest.raises(EventFailed):
        processor(message(join, dequeue_count=3))


def test_a_message_of_an_unknown_type_is_refused_rather_than_silently_dropped(wired):
    with pytest.raises(UnsupportedEvent):
        processor(message({"type": "promote", "employee": {"employee_id": "E2"}}))


# --- the audit log -----------------------------------------------------------------

JOIN_ADA = {"type": "join", "source": "day1.csv", "employee": {
    "employee_id": "E2", "first_name": "Ada", "last_name": "Byron",
    "department": "Engineering", "title": "", "manager_id": "", "start_date": "", "status": "active",
}}


def test_every_action_is_written_to_the_audit_log_with_its_export_and_attempt(wired):
    processor(message(JOIN_ADA, dequeue_count=2))

    assert [(r["action"], r["result"]) for r in audit_rows()] == [
        ("create_user", "done"), ("add_to_group", "done"), ("add_to_group", "done"),
    ]
    assert {(r["source"], r["event_type"], r["attempt"], r["dry_run"]) for r in audit_rows()} == {
        ("day1.csv", "join", 2, False),
    }


def test_a_dry_run_is_audited_as_what_would_have_happened(wired, monkeypatch):
    monkeypatch.setenv("JML_DRY_RUN", "true")

    processor(message(JOIN_ADA))

    assert {(r["result"], r["dry_run"]) for r in audit_rows()} == {("would", True)}


def test_a_failed_event_still_audits_what_did_happen_before_it_failed(wired):
    _, directory = wired
    directory.fail_group = "g-eng"

    with pytest.raises(EventFailed):
        processor(message(JOIN_ADA))

    assert [(r["action"], r["result"]) for r in audit_rows()] == [
        ("create_user", "done"), ("add_to_group", "done"), ("add_to_group", "failed"),
    ]


def test_the_final_failed_attempt_is_marked_for_the_alert_and_audited(wired, caplog):
    _, directory = wired
    directory.fail_group = "g-eng"

    with pytest.raises(EventFailed):
        processor(message(JOIN_ADA, dequeue_count=function_app.MAX_ATTEMPTS))

    assert "poison: join E2 moved to the poison queue after 5 attempts" in caplog.text
    assert audit_rows()[-1]["action"] == "poison_message"


def test_an_earlier_failed_attempt_is_not_marked_as_poison(wired, caplog):
    _, directory = wired
    directory.fail_group = "g-eng"

    with pytest.raises(EventFailed):
        processor(message(JOIN_ADA, dequeue_count=function_app.MAX_ATTEMPTS - 1))

    assert "poison:" not in caplog.text
    assert "poison_message" not in {r["action"] for r in audit_rows()}


def test_max_attempts_matches_the_queue_setting_in_host_json():
    from pathlib import Path

    host = json.loads((Path(function_app.__file__).parent / "host.json").read_text())

    assert host["extensions"]["queues"]["maxDequeueCount"] == function_app.MAX_ATTEMPTS


# --- the mass-change brake -----------------------------------------------------------

def roster(count):
    return HEADER + "".join(f"E{n},Ada,Byron,Engineering,Engineer,,,\n" for n in range(1, count + 1))


def test_an_export_that_drops_half_the_company_is_halted_not_processed(wired, caplog):
    storage, _ = wired
    storage.blobs.update({"full.csv": roster(20), "half.csv": roster(10)})
    parser(upload(FEED + "full.csv"))
    sent, snapshot = len(storage.sent), dict(storage.snapshot)

    parser(upload(FEED + "half.csv"))

    assert len(storage.sent) == sent                 # nothing queued
    assert storage.snapshot == snapshot              # snapshot untouched: fix and re-upload
    assert "brake: half.csv not processed: 10 of 20 people would be offboarded" in caplog.text
    assert [(r["action"], r["result"]) for r in audit_rows()][-1] == ("mass_change_brake", "failed")


def test_after_the_brake_the_corrected_file_processes_normally(wired):
    storage, _ = wired
    storage.blobs.update({"full.csv": roster(20), "half.csv": roster(10), "fixed.csv": roster(19)})
    parser(upload(FEED + "full.csv"))
    parser(upload(FEED + "half.csv"))
    sent = len(storage.sent)

    parser(upload(FEED + "fixed.csv"))

    assert [(e["type"], e["employee"]["employee_id"]) for e, _ in storage.sent[sent:]] == [("leave", "E20")]


def test_the_brake_limit_comes_from_configuration(wired, monkeypatch):
    storage, _ = wired
    storage.blobs.update({"full.csv": roster(20), "half.csv": roster(10)})
    parser(upload(FEED + "full.csv"))
    sent = len(storage.sent)
    monkeypatch.setenv("JML_MAX_LEAVE_PERCENT", "60")

    parser(upload(FEED + "half.csv"))

    assert len(storage.sent) == sent + 10


def test_a_dry_run_does_not_use_the_changes_up(wired, monkeypatch):
    storage, directory = wired
    monkeypatch.setenv("JML_DRY_RUN", "true")

    parser(upload(FEED + "day1.csv"))
    for event, _ in list(storage.sent):
        processor(message(event))

    assert storage.saved == [] and directory.writes == []      # nothing remembered, nothing changed

    # Dry run switched off, same file uploaded again: the same events, now for real.
    monkeypatch.setenv("JML_DRY_RUN", "false")
    before = len(storage.sent)
    parser(upload(FEED + "day1.csv"))

    assert [e["type"] for e, _ in storage.sent[before:]] == ["join", "join", "manager"]
    assert len(storage.saved) == 1


def test_rejected_rows_and_an_unreadable_file_are_audited(wired):
    storage, _ = wired
    storage.blobs["typo.csv"] = DAY_ONE.replace("E2,Ada", "E2,")
    storage.blobs["notes.csv"] = "name,team\nAda,Engineering\n"

    parser(upload(FEED + "typo.csv"))
    parser(upload(FEED + "notes.csv"))

    assert [(r["action"], r["target"]) for r in audit_rows()] == [
        ("reject_row", "typo.csv"), ("read_export", "notes.csv"),
    ]


def test_the_dry_run_setting_stops_the_processor_writing(wired, monkeypatch):
    _, directory = wired
    monkeypatch.setenv("JML_DRY_RUN", "true")
    join = {"type": "join", "employee": {
        "employee_id": "E2", "first_name": "Ada", "last_name": "Byron",
        "department": "Engineering", "title": "", "manager_id": "", "start_date": "", "status": "active",
    }}

    processor(message(join))

    assert directory.writes == []


# --- a failure anywhere still reaches the alert --------------------------------------

class BrokenAudit:
    def write(self, *args, **kwargs):
        raise RuntimeError("audit table unavailable")


def test_an_audit_failure_on_the_last_attempt_is_still_marked_for_the_alert(wired, caplog):
    _, directory = wired
    function_app._state["audit"] = BrokenAudit()

    with pytest.raises(RuntimeError, match="audit table unavailable"):
        processor(message(JOIN_ADA, dequeue_count=function_app.MAX_ATTEMPTS))

    assert "poison: join E2 moved to the poison queue after 5 attempts" in caplog.text
    assert directory.user("E2")        # the change itself was made; only its record failed


def test_a_message_that_is_not_json_is_marked_on_its_last_attempt(wired, caplog):
    with pytest.raises(ValueError):
        processor(FakeQueueMessage(b"not json", function_app.MAX_ATTEMPTS))

    assert "poison:" in caplog.text


@pytest.mark.parametrize("body", [b"[1]", b'"text"', b"null"])
def test_a_message_that_is_json_but_not_an_object_is_marked_on_its_last_attempt(wired, caplog, body):
    with pytest.raises(ValueError, match="not a JSON object"):
        processor(FakeQueueMessage(body, function_app.MAX_ATTEMPTS))

    assert "poison:" in caplog.text


def test_a_parser_failure_is_logged_for_the_alert_and_still_raised(wired, caplog):
    storage, _ = wired
    storage.fail_send_after = 0

    with pytest.raises(RuntimeError):
        parser(upload(FEED + "day1.csv"))

    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("feed:")]
    assert "day1.csv could not be processed" in line and "queue unavailable" in line


def test_a_file_that_is_not_an_hr_export_raises_the_alert(wired, caplog):
    storage, _ = wired
    storage.blobs["notes.csv"] = "name,team\nAda,Engineering\n"

    parser(upload(FEED + "notes.csv"))

    assert "feed: notes.csv rejected" in caplog.text


# --- exports arriving out of order ----------------------------------------------------

def test_an_export_older_than_the_one_applied_is_ignored(wired, caplog):
    storage, _ = wired
    storage.blobs.update({"day2.csv": DAY_ONE, "day3.csv": DAY_ONE + "E3,Alan,Turing,Sales,,,,\n"})
    storage.modified.update({"day2.csv": "2026-11-16T09:00:00+00:00", "day3.csv": "2026-11-17T09:00:00+00:00"})
    parser(upload(FEED + "day3.csv"))
    sent, snapshot = len(storage.sent), dict(storage.snapshot)

    parser(upload(FEED + "day2.csv"))      # its delivery was delayed past day 3's

    assert len(storage.sent) == sent       # in particular, no leave for E3
    assert storage.snapshot == snapshot
    assert "feed: day2.csv ignored" in caplog.text
    assert audit_rows()[-1]["action"] == "ignore_stale_export"


def test_a_stale_export_that_had_failed_part_way_says_what_to_check(wired, caplog):
    storage, _ = wired
    storage.blobs.update({"a.csv": DAY_ONE + "E9,Wrong,Person,Sales,,,,\n", "b.csv": DAY_ONE})
    storage.modified.update({"a.csv": "2026-11-16T09:00:00+00:00", "b.csv": "2026-11-16T09:20:00+00:00"})
    storage.fail_send_after = 3
    with pytest.raises(RuntimeError):
        parser(upload(FEED + "a.csv"))      # E9's join is queued, then it fails
    storage.fail_send_after = None
    parser(upload(FEED + "b.csv"))

    parser(upload(FEED + "a.csv"))          # Event Grid's redelivery

    assert "E9" in {e["employee"]["employee_id"] for e, _ in storage.sent} and "E9" not in storage.snapshot
    assert "check the audit table for changes it had already queued" in caplog.text
    assert "already queued" in audit_rows()[-1]["detail"]


def test_the_applied_export_delivered_again_is_not_treated_as_stale(wired):
    storage, _ = wired
    parser(upload(FEED + "day1.csv"))
    saved = len(storage.saved)

    parser(upload(FEED + "day1.csv"))

    assert len(storage.saved) == saved + 1 and storage.applied == "2026-11-15T12:00:00+00:00"


def test_a_snapshot_saved_before_ages_were_recorded_accepts_any_export(wired):
    storage, _ = wired
    storage.snapshot, storage.applied = {}, None
    storage.modified["day1.csv"] = "2020-01-01T00:00:00+00:00"

    parser(upload(FEED + "day1.csv"))

    assert len(storage.sent) == 3


# --- the group lookup -------------------------------------------------------------------

def test_a_lookup_with_a_group_missing_is_not_cached(wired, monkeypatch):
    answers = [({"all-staff": "g-all"}, ["dept-eng"]), (dict(GROUPS), [])]
    calls = []
    monkeypatch.setattr(function_app, "resolve_groups", lambda *a: (calls.append(1), answers[len(calls) - 1])[1])
    function_app._state.pop("groups")

    assert "dept-eng" not in function_app._group_ids()
    assert "dept-eng" in function_app._group_ids()      # looked up again, and now found
    function_app._group_ids()

    assert len(calls) == 2                               # the complete answer is cached


# --- the dry-run setting changing while messages wait -----------------------------------

def test_messages_are_stamped_with_the_mode_they_were_queued_in(wired, monkeypatch):
    storage, _ = wired
    parser(upload(FEED + "day1.csv"))
    assert {e["dry_run"] for e, _ in storage.sent} == {False}

    storage.sent.clear()
    storage.snapshot = None
    monkeypatch.setenv("JML_DRY_RUN", "true")
    parser(upload(FEED + "day1.csv"))
    assert {e["dry_run"] for e, _ in storage.sent} == {True}


def test_a_real_change_is_neither_carried_out_nor_discarded_once_dry_run_is_on(wired, monkeypatch):
    _, directory = wired
    monkeypatch.setenv("JML_DRY_RUN", "true")

    with pytest.raises(function_app.ModeChanged):
        processor(message({**JOIN_ADA, "dry_run": False}))

    assert directory.writes == []        # raising keeps the message; the queue retries it


def test_a_previewed_change_stays_a_preview_after_dry_run_is_switched_off(wired):
    _, directory = wired

    processor(message({**JOIN_ADA, "dry_run": True}))

    assert directory.writes == []
    assert {(r["result"], r["dry_run"]) for r in audit_rows()} == {("would", True)}


# --- a column that disappears ------------------------------------------------------------

def test_a_renamed_column_is_processed_but_raises_the_alert(wired, caplog):
    storage, _ = wired
    parser(upload(FEED + "day1.csv"))
    sent = len(storage.sent)
    storage.blobs["day2.csv"] = DAY_ONE.replace("title", "job_title")

    parser(upload(FEED + "day2.csv"))

    assert len(storage.sent) == sent and storage.snapshot["E1"]["title"] == "Engineering Manager"
    assert "feed: day2.csv processed, but it has no column title" in caplog.text
    assert (audit_rows()[-1]["action"], audit_rows()[-1]["result"]) == ("missing_column", "manual")


def test_a_column_the_feed_never_had_raises_nothing(wired, caplog):
    storage, _ = wired
    slim = "employee_id,first_name,last_name,department\nE1,Grace,Hopper,Engineering\n"
    storage.blobs.update({"day1.csv": slim, "day2.csv": slim})

    parser(upload(FEED + "day1.csv"))
    parser(upload(FEED + "day2.csv"))

    assert "feed:" not in caplog.text


# --- a rehire who leaves again -------------------------------------------------------------

def test_a_rehires_second_leave_still_revokes_sessions_when_the_first_try_failed(wired):
    _, directory = wired
    leave = {"type": "leave", "employee": JOIN_ADA["employee"]}
    processor(message(JOIN_ADA))
    processor(message(leave))
    directory.user("E2")["accountEnabled"] = True       # a person approved the rehire
    directory.fail_on = {"revoke_sessions"}
    with pytest.raises(EventFailed, match="revoke_sessions"):
        processor(message(leave, dequeue_count=1))
    directory.fail_on = set()
    before = len(directory.writes)

    processor(message(leave, dequeue_count=2))

    assert "revoke_sessions" in [w[0] for w in directory.writes[before:]]
    assert directory.user("E2")["accountEnabled"] is False
