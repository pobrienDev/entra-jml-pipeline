"""The two halves of the pipeline, without the Azure plumbing.

plan_feed is what the parser function does with an HR export: turn it into
events. handle_event is what the processor function does with one event.
function_app.py wraps them in triggers; everything worth testing is here.
"""

from collections import namedtuple

from shared.diff import compute_changes
from shared.hr_feed import absent_columns, parse_hr_export
from shared.mover import move
from shared.offboard import offboard
from shared.onboard import FAILED, SKIPPED, WOULD, assign_manager, find_account, onboard, record

FeedPlan = namedtuple("FeedPlan", "events manager_events snapshot errors carried")


class EventFailed(Exception):
    """An event could not be completed. Raising it makes the queue retry
    the message and, after the last attempt, move it to the poison queue.
    Every step checks before it acts, so a retry repeats nothing."""


class UnsupportedEvent(Exception):
    """An event type the processor has no handler for."""


def brake_reason(plan, previous, max_leave_percent):
    """Why this export must not be processed, or None if it may be.

    The mass-change brake. A truncated or wrong file looks, to a diff,
    exactly like most of the company resigning. So if one export would
    offboard more than max_leave_percent of the people the pipeline knows,
    nothing in it is processed and a person decides. One leaver is always
    allowed, however small the company.
    """
    known = len(previous or {})
    if not known:
        return None
    allowed = max(1, known * max_leave_percent // 100)

    leavers = sum(1 for event in plan.events if event["type"] == "leave")
    if leavers > allowed:
        return (
            f"{leavers} of {known} people would be offboarded; the limit is "
            f"{max_leave_percent}% ({allowed})"
        )
    # The same goes for a column that arrives blank: a move that empties a
    # title or a manager removes access just as a leave does, and a whole
    # column of them is a broken export, not a reorganisation.
    cleared = sum(
        1 for event in plan.events
        if event["type"] == "move"
        and any(not (event["employee"].get(field) or "") for field in event["changed"])
    )
    if cleared > allowed:
        return (
            f"{cleared} of {known} people would have a title or manager cleared; "
            f"the limit is {max_leave_percent}% ({allowed})"
        )
    return None


def plan_feed(text, config, previous):
    """Turn an HR export into events.

    Returns a FeedPlan:
      events          join / move / leave, one per person who changed
      manager_events  one per joiner who has a manager, to be sent with a
                      delay so the manager's account exists first
      snapshot        what to remember for the next export
      errors          rejected rows
      carried         columns this export lacks but earlier ones filled in,
                      whose last known values were kept
    Raises FeedError if the file isn't an HR export at all.
    """
    employees, errors = parse_hr_export(text, config)
    # A column the export doesn't have is carried over from the last export,
    # so its absence is never read as everyone's title or manager being
    # cleared.
    absent = absent_columns(text)
    # Keeping old values is safe but must not be quiet: a renamed column
    # looks the same as a missing one, and until someone notices, no change
    # to it is acted on. A column that never held anything isn't worth it.
    carried = [column for column in absent
               if any(before.get(column) for before in (previous or {}).values())]
    if absent and previous:
        for employee in employees:
            before = previous.get(employee["employee_id"])
            if before:
                for column in absent:
                    employee[column] = before.get(column, "")
    rejected = {error.employee_id for error in errors if error.employee_id}
    events, snapshot = compute_changes(previous, employees, rejected)
    manager_events = [
        {"type": "manager", "employee": event["employee"]}
        for event in events
        if event["type"] == "join" and event["employee"].get("manager_id")
    ]
    return FeedPlan(events, manager_events, snapshot, errors, carried)


def handle_event(client, event, config, group_ids, dry_run=False, retry=False):
    """Carry out one event. Returns the action records. retry says an earlier
    attempt at the same event failed (see offboard).

    Raises EventFailed if any step failed, with the records attached as
    .actions, and UnsupportedEvent for a type with no handler.
    """
    kind = event.get("type")
    employee = event.get("employee") or {}

    if kind == "join":
        _, actions = onboard(client, employee, config, group_ids, dry_run)
    elif kind == "manager":
        actions = _set_manager(client, employee, dry_run)
    elif kind == "move":
        actions = move(client, employee, config, group_ids, dry_run)
    elif kind == "leave":
        actions = offboard(client, employee, config, group_ids, dry_run, retry=retry)
    else:
        raise UnsupportedEvent(f"unknown event type {kind!r}")

    failed = [a for a in actions if a["result"] == FAILED]
    if failed:
        error = EventFailed("; ".join(
            f"{a['action']} {a['target']}: {a['detail']}" for a in failed
        ))
        error.actions = actions
        raise error
    return actions


def _set_manager(client, employee, dry_run):
    account = find_account(client, employee["employee_id"])
    if account is None:
        if dry_run:   # the join was a dry run too, so there is no account
            return [record(employee, "set_manager", employee.get("manager_id", ""), WOULD)]
        return [record(employee, "set_manager", employee.get("manager_id", ""), FAILED,
                       "the employee's own account does not exist yet")]
    if account.get("accountEnabled") is False:
        # The joiner left this account alone (see onboard); so does this.
        return [record(employee, "set_manager", employee.get("manager_id", ""), SKIPPED,
                       "the account is disabled")]
    manager = find_account(client, employee["manager_id"]) if employee.get("manager_id") else None
    return assign_manager(
        client, employee, account["id"], manager["id"] if manager else None, dry_run,
        # In a dry run the manager's join was a dry run too, so a missing
        # manager account is expected rather than an error.
        manager_pending=dry_run,
    )
