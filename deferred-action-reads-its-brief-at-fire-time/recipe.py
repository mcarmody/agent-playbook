# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Run a scheduled action from a note that is read when the timer fires.

    uv run deferred-action-reads-its-brief-at-fire-time/recipe.py
    python3 deferred-action-reads-its-brief-at-fire-time/recipe.py

Copy everything above the "Fixtures" line. The rest proves it: each fixture
fires one timer in a temp directory, then each ablation removes one rule and
must make at least one fixture fail. Nothing is really sent.
"""

import fcntl  # POSIX only; on Windows use msvcrt.locking
import hashlib
import json
import os
import pathlib
import sys
import tempfile

# Every field a note may carry. Any other field, or a wrong type, pauses.
LISTS = ("recipients", "cancel_if")
TEXTS = ("status", "channel", "action", "text")


class Pause(Exception):
    """The runner cannot show that the action is still allowed."""


def check_fields(fields):
    if not isinstance(fields, dict) or set(fields) != set(LISTS + TEXTS):
        raise Pause("note fields are missing or unknown")
    for k in TEXTS:
        if not isinstance(fields[k], str):
            raise Pause(f"{k} is not text")
    for k in LISTS:
        v = fields[k]
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise Pause(f"{k} is not a list of text")
        if len(set(v)) != len(v):
            raise Pause(f"{k} repeats a value")
    return fields


def change_code(job_id, fields):
    """Short code for one exact version of one job. An approval must quote it."""
    blob = json.dumps([job_id, fields], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def approval_text(job_id, fields):
    """The whole message that the requester must send. Nothing else counts."""
    return f"approve {change_code(job_id, fields)}"


def widened(old, new):
    """Names of the fields that let the action do more than was asked."""
    out = []
    if not set(new["recipients"]) <= set(old["recipients"]):
        out.append("recipients")            # a swap lands here too
    if not set(new["cancel_if"]) >= set(old["cancel_if"]):
        out.append("cancel_if")             # inverted: losing a guard widens
    for k in ("channel", "action", "text"):
        if new[k] != old[k]:
            out.append(k)                   # no useful subset: any edit widens
    return out


def last_editor(edits):
    """The latest editor's name, which is only a claim. Bad log -> Pause."""
    if not isinstance(edits, list) or not edits:
        raise Pause("the note changed and its edit log is empty")
    for e in edits:
        if not isinstance(e, dict) or not all(
                isinstance(e.get(k), str) and e[k].strip() for k in ("by", "at", "why")):
            raise Pause("an edit log line has no author, time or reason")
    return edits[-1]["by"]


def requester_asked(timer, fields, edits, get_message):
    """True only if a real, later message from the requester asks for this version."""
    msg_id = edits[-1].get("cites")
    if not isinstance(msg_id, str) or not msg_id.strip():
        return False
    msg = get_message(msg_id)
    return bool(msg
                and msg["author"] == timer["requester"]
                and msg["at"] > timer["requested_at"]
                and msg["text"].strip() == approval_text(timer["id"], fields))


def decide(timer, note_path, approval, get_message, condition):
    """-> (outcome, detail, fields to act on or None). Raises Pause."""
    try:
        note = json.loads(pathlib.Path(note_path).read_text())
        fields, edits = note["fields"], note["edits"]
    except FileNotFoundError:
        raise Pause("the note is missing")
    except (OSError, ValueError, KeyError, TypeError):
        raise Pause("the note is unreadable")

    if isinstance(fields, dict) and fields.get("status") == "cancelled":
        try:
            who, why = last_editor(edits), edits[-1]["why"]
        except Pause:
            who, why = "unknown", "no reason given"
        return "cancelled", f"cancelled by {who} (claimed, not verified): {why}", None

    check_fields(fields)
    if fields["status"] != "armed":
        raise Pause(f"unknown status {fields['status']!r}")

    state = approval(timer["id"])
    if state == "withdrawn":
        return "withdrawn", "the approval was withdrawn after the timer was set", None
    if state != "granted":
        raise Pause(f"the approval state is unknown: {state!r}")

    detail = "as first asked"
    original = timer["fields"]              # saved with the timer, never in the note
    if fields != original or edits:
        who = last_editor(edits)
        detail = f"last edit by {who} (claimed, not verified)"
        wide = widened(original, fields)
        if wide:
            if not requester_asked(timer, fields, edits, get_message):
                raise Pause(f"edit by {who} (claimed, not verified) widens: {', '.join(wide)}")
            detail = f"widened by the requester in message {edits[-1]['cites']}"

    for name in fields["cancel_if"]:
        if condition(name):
            return "not needed", f"cancel condition met: {name}", None
    return "ran", detail, fields


def fire(timer_path, act, report, approval, get_message, condition):
    """Run one due timer.

    -> 0 ran or stopped on purpose, 1 paused (a person must look),
       2 another run holds this timer and will report on it.

    report(text) must reach a channel that a person reads, and must raise if it
    could not deliver. The timer record is deleted only after report() returns.
    """
    timer_path = pathlib.Path(timer_path)
    job, record, began = timer_path.name, None, False
    try:
        try:
            record = open(timer_path, "r+")
        except FileNotFoundError:
            report(f"{job}: paused: the timer record is missing; another run may have finished it")
            return 1
        try:
            # Held until this run ends. The system drops it if the run crashes.
            fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 2
        if not timer_path.exists():
            return 2                        # finished between our open and our lock
        try:
            try:
                timer = json.loads(record.read())
            except ValueError:
                raise Pause("the timer record is damaged; it may already have acted")
            job = timer["id"]
            if timer.get("started"):
                raise Pause("an earlier run stopped part way; it may already have acted")
            outcome, detail, fields = decide(
                timer, timer["note"], approval, get_message, condition)
            if fields is not None:
                record.seek(0)
                json.dump({**timer, "started": True}, record)
                record.truncate()
                record.flush()
                os.fsync(record.fileno())
                began = True
                act(fields)                 # the checked copy, not a second read
        except Pause as e:
            outcome, detail = "paused", str(e)
        except Exception as e:              # a failed lookup is "unknown", not "yes"
            outcome, detail = "paused", f"a check failed before acting: {type(e).__name__}: {e}"
            if began:
                detail = (f"the action began and then failed: {type(e).__name__}: {e}. "
                          "It may already have acted; look before sending again")
        report(f"{job}: {outcome}: {detail}")
        timer_path.unlink(missing_ok=True)
        return 1 if outcome == "paused" else 0
    finally:
        if record:
            record.close()


# ---------------------------------------------------------------- Fixtures

ASKED = {"status": "armed", "recipients": ["ann", "bo"], "channel": "team",
         "action": "remind", "text": "Not confirmed yet. Please reply.",
         "cancel_if": ["already answered"]}
_ABSENT = object()


def trial(change=None, edits=None, note=_ABSENT, messages=None, approval="granted",
          true_conditions=(), report_fails=False, act_fails=False, timer_extra=None,
          overlap=None):
    """Fire one timer. -> (exit code or exception name, acts, reports, record kept)"""
    acts, reports, inner = [], [], []
    fields = {**ASKED, **(change or {})}
    if edits is None:
        edits = [{"by": "cy", "at": "5", "why": "plans changed"}] if change else []

    def report(text):
        if report_fails:
            raise ConnectionError("alert channel down")
        reports.append(text)

    def act(f):
        assert json.loads(t.read_text()).get("started"), "acted before marking the record"
        acts.append(f)
        second_run("act")
        if act_fails:
            raise ConnectionError("send failed")

    def get_message(i):
        if messages == "down":
            raise TimeoutError("history read timed out")
        return (messages or {}).get(i)

    def condition(name):
        if name not in ("already answered", "after noon"):
            raise KeyError(name)
        return name in true_conditions

    with tempfile.TemporaryDirectory() as d:
        n, t = pathlib.Path(d, "note.json"), pathlib.Path(d, "job-7.timer")
        if note is _ABSENT:
            n.write_text(json.dumps({"fields": fields, "edits": edits}))
        elif note is not None:
            n.write_text(note)
        t.write_text(json.dumps(indent=4, obj={"id": "job-7", "note": str(n), "requester": "ann",
                                 "requested_at": 3, "fields": ASKED, **(timer_extra or {})}))

        def second_run(where):
            if overlap == where and not inner:
                inner.append(None)
                inner[0] = fire(t, act, report, get_approval, get_message, condition)

        def get_approval(_id):
            second_run("approval")
            return approval

        try:
            code = fire(t, act, report, get_approval, get_message, condition)
        except ConnectionError as e:
            code = type(e).__name__
        assert inner in ([], [2]), f"the second run returned {inner}"
        return code, acts, reports, t.exists()


def paused(r, *words):
    code, acts, reports, kept = r
    assert code == 1 and not acts and len(reports) == 1 and not kept, r
    assert all(w in reports[0] for w in ("paused",) + words), r


def quiet_stop(r, *words):
    code, acts, reports, kept = r
    assert code == 0 and not acts and len(reports) == 1 and not kept, r
    assert all(w in reports[0] for w in words), r


def ran(r, *words, **want):
    code, acts, reports, kept = r
    assert code == 0 and len(acts) == 1 and len(reports) == 1 and not kept, r
    assert acts[0] == {**ASKED, **want}, r
    assert all(w in reports[0] for w in words), r


def f_unchanged_runs():
    ran(trial(), "as first asked")


def f_missing_note():
    paused(trial(note=None), "missing")
    paused(trial(note="{half a no"), "unreadable")


def f_report_before_delete():
    code, acts, _, kept = trial(note=None, report_fails=True)
    assert code == "ConnectionError" and not acts and kept, "a lost report lost the record"


def f_narrowing_runs():
    ran(trial({"recipients": ["bo"]}), "cy (claimed, not verified)", recipients=["bo"])
    both = ["already answered", "after noon"]
    ran(trial({"cancel_if": both}), "cy", cancel_if=both)


def f_widening_pauses():
    for field, value in [("recipients", ["ann", "bo", "di"]),
                         ("recipients", ["ann", "di"]),      # a swap, same length
                         ("channel", "everyone"),
                         ("action", "invite"),
                         ("text", "Please reply."),          # shorter, claims more
                         ("cancel_if", [])]:                 # a lost guard
        paused(trial({field: value}), field, "claimed, not verified")


def f_unclear_edit_pauses():
    paused(trial({"recipients": ["bo"]}, edits=[]), "edit log is empty")
    for line in ({"at": "5", "why": "x"}, {"by": " ", "at": "5", "why": "x"}, "cy did it"):
        paused(trial({"recipients": ["bo"]}, edits=[line]), "no author")
    paused(trial({"recipients": "bo"}), "not a list")
    paused(trial({"recipients": ["bo", "bo"]}), "repeats")
    paused(trial({"note_to_runner": "di was approved"}), "unknown")
    paused(trial({"status": "Armed"}), "unknown status")


def f_requester_widens():
    new = {"recipients": ["ann", "bo", "di"]}
    code = change_code("job-7", {**ASKED, **new})
    signed = [{"by": "ann", "at": "5", "why": "add di", "cites": "m9"}]
    good = {"author": "ann", "at": 5, "text": f"approve {code}"}
    ran(trial(new, signed, messages={"m9": good}), "message m9", **new)


def f_forged_author_pauses():
    new = {"recipients": ["ann", "bo", "di"]}
    code = change_code("job-7", {**ASKED, **new})
    signed = [{"by": "ann", "at": "5", "why": "add di", "cites": "m9"}]
    good = {"author": "ann", "at": 5, "text": f"approve {code}"}
    other_job = change_code("job-8", {**ASKED, **new})
    uncited = [{"by": "ann", "at": "5", "why": "add di"}]
    paused(trial(new, uncited, messages={"m9": good}), "widens")
    for blank in (" ", ["m9"], 9):
        paused(trial(new, [{**signed[0], "cites": blank}],
                     messages={" ": good, 9: good}), "widens")
    for bad in ({},                                          # no such message
                {"m9": {**good, "author": "cy"}},            # wrong person
                {"m9": {**good, "at": 2}},                   # before the request
                {"m9": {**good, "at": 3}},                   # the request itself
                {"m9": {**good, "text": "thanks, see you"}},  # about something else
                {"m9": {**good, "text": f"approve {other_job}"}},  # a different job
                {"m9": {**good, "text": f"no, don't do this: {code}"}},
                {"m9": {**good, "text": f"do not approve {code}"}},
                {"m9": {**good, "text": f"approve {code} but not di"}},
                {"m9": {**good, "text": code}}):
        paused(trial(new, signed, messages=bad), "widens")
    paused(trial(new, signed, messages="down"), "TimeoutError")
    # Approval of one version does not carry over to the next edit.
    paused(trial({"recipients": ["ann", "bo", "di", "ed"]}, signed,
                 messages={"m9": good}), "widens")


def f_baseline_tampering_pauses():
    # The editor adds di and also writes a matching "original" into the note.
    new = {**ASKED, "recipients": ["ann", "bo", "di"]}
    log = [{"by": "cy", "at": "5", "why": "x"}]
    paused(trial(note=json.dumps({"fields": new, "edits": log, "original": new})), "recipients")


def f_cancel():
    forged = [{"by": "ann", "at": "5", "why": "not needed"}]
    quiet_stop(trial({"status": "cancelled"}, forged),
               "cancelled by ann (claimed, not verified)", "not needed")
    quiet_stop(trial({"status": "cancelled"}, []), "cancelled by unknown")
    # Cancelling wins even when the same edit also widens.
    quiet_stop(trial({"status": "cancelled", "recipients": ["di"]}), "cancelled by cy")


def f_withdrawn_approval():
    quiet_stop(trial(approval="withdrawn"), "withdrawn")
    for unclear in (None, "", "unknown", "error", "granted ", True):
        paused(trial(approval=unclear), "approval state is unknown")


def f_cancel_condition():
    quiet_stop(trial(true_conditions=["already answered"]), "not needed")
    paused(trial({"cancel_if": ["already answered", "moon is full"]}), "KeyError")


def f_overlapping_runs():
    # A retry and a sweep fire the same timer. The second starts inside the first.
    ran(trial(overlap="approval"), "as first asked")
    ran(trial(overlap="act"), "as first asked")
    with tempfile.TemporaryDirectory() as d:
        said = []
        assert fire(pathlib.Path(d, "gone.timer"), None, said.append, None, None, None) == 1
        assert "record is missing" in said[0], said


def f_damaged_record():
    with tempfile.TemporaryDirectory() as d:
        t, said = pathlib.Path(d, "job-7.timer"), []
        t.write_text('{"id": "job-7", "sta')
        assert fire(t, None, said.append, None, None, None) == 1
        assert "may already have acted" in said[0] and not t.exists(), said


def f_never_acts_twice():
    paused(trial(timer_extra={"started": True}), "may already have acted")
    code, acts, reports, _ = trial(act_fails=True)
    assert code == 1 and len(acts) == 1 and "send failed" in reports[0], reports
    assert "may already have acted" in reports[0], reports
    _, acts, reports, _ = trial(messages="down", true_conditions=(),
                                change={"cancel_if": ["already answered", "moon is full"]})
    assert not acts and "before acting" in reports[0], reports
    code, acts, _, kept = trial(report_fails=True)
    assert len(acts) == 1 and kept, "record must survive a lost report"


FIXTURES = [f for n, f in sorted(globals().items()) if n.startswith("f_")]

# (rule removed, source text, replacement)
ABLATIONS = [
    ("missing note pauses", 'raise Pause("the note is missing")',
     'return "ran", "", timer["fields"]'),
    ("report before delete", '        report(f"{job}: {outcome}: {detail}")\n        timer_path.unlink(missing_ok=True)',
     '        timer_path.unlink(missing_ok=True)\n        report(f"{job}: {outcome}: {detail}")'),
    ("recipients are a subset", 'set(new["recipients"]) <= set(old["recipients"])',
     'len(new["recipients"]) <= len(old["recipients"])'),
    ("conditions compare inverted", 'set(new["cancel_if"]) >= set(old["cancel_if"])',
     'set(new["cancel_if"]) <= set(old["cancel_if"])'),
    ("text edits widen", 'for k in ("channel", "action", "text"):', 'for k in ("channel", "action"):'),
    ("channel edits widen", 'for k in ("channel", "action", "text"):', 'for k in ("action", "text"):'),
    ("action edits widen", 'for k in ("channel", "action", "text"):', 'for k in ("channel", "text"):'),
    ("empty log pauses", 'if not isinstance(edits, list) or not edits:', 'if not edits:\n        return "?"\n    if False:'),
    ("log lines need an author", 'for k in ("by", "at", "why")):', 'for k in ("at", "why")):'),
    ("strict types", 'if not isinstance(v, list) or', 'if False or'),
    ("no repeats", 'if len(set(v)) != len(v):', 'if False:'),
    ("unknown fields pause", 'or set(fields) != set(LISTS + TEXTS)', ''),
    ("unknown status pauses", 'if fields["status"] != "armed":', 'if False:'),
    ("cited author checked", 'and msg["author"] == timer["requester"]', ''),
    ("cited time checked", 'and msg["at"] > timer["requested_at"]', ''),
    ("time is strictly later", 'msg["at"] > timer', 'msg["at"] >= timer'),
    ("message asks for this change", 'and msg["text"].strip() == approval_text(timer["id"], fields)', ''),
    ("the code alone is not a yes", 'msg["text"].strip() == approval_text(timer["id"], fields)',
     'change_code(timer["id"], fields) in msg["text"].split()'),
    ("a yes inside a sentence is not a yes", 'msg["text"].strip() == approval_text(timer["id"], fields)',
     'approval_text(timer["id"], fields) in msg["text"]'),
    ("code is bound to the job", 'json.dumps([job_id, fields]', 'json.dumps([fields]'),
    ("requester exception exists", 'if not requester_asked(timer, fields, edits, get_message):', 'if True:'),
    ("baseline is not in the note", 'original = timer["fields"] ', 'original = note.get("original", timer["fields"]) '),
    ("cancel always stops", '.get("status") == "cancelled":', '.get("status") == "never":'),
    ("cancel author is a claim", 'f"cancelled by {who} (claimed, not verified)', 'f"cancelled by {who}'),
    ("withdrawal stops quietly", 'if state == "withdrawn":', 'if False:'),
    ("unknown approval pauses", 'if state != "granted":', 'if False:'),
    ("damaged record may have acted", 'the timer record is damaged; it may already have acted', 'damaged'),
    ("no old bytes left after the marker", 'record.truncate()', 'pass'),
    ("one run at a time", 'fcntl.flock(record, fcntl.LOCK_EX | fcntl.LOCK_NB)', 'pass'),
    ("a late failure says it may have acted", '            if began:', '            if False:'),
    ("blank citation is no citation", 'if not isinstance(msg_id, str) or not msg_id.strip():', 'if not msg_id:'),
    ("conditions rechecked", 'if condition(name):', 'if False:'),
    ("started marker written first", 'json.dump({**timer, "started": True}, record)', 'pass'),
    ("started marker read", 'if timer.get("started"):', 'if False:'),
]


def failures(namespace):
    bad = []
    for f in namespace["FIXTURES"]:
        try:
            f()
        except Exception as e:
            bad.append(f"{f.__name__}: {type(e).__name__}: {e}")
    return bad


def main() -> int:
    bad = failures(globals())
    for f in FIXTURES:
        print("FAIL" if any(b.startswith(f.__name__ + ":") for b in bad) else "ok  ", f.__name__[2:])
    for b in bad:
        print(b)
    runner, mark, tests = pathlib.Path(__file__).read_text().partition("# " + "-" * 64 + " Fixtures")
    for name, old, new in ABLATIONS:
        assert runner.count(old) == 1, f"ablation {name!r} matches {runner.count(old)} places"
        ns = {"__name__": "ablated", "__file__": __file__}
        exec(compile(runner.replace(old, new) + mark + tests, "ablated", "exec"), ns)
        caught = failures(ns)
        if not caught:
            bad.append(name)
        print("caught  " if caught else "SURVIVED", name)
    print(f"{len(FIXTURES)} fixtures, {len(ABLATIONS)} ablations, {len(bad)} problems")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
