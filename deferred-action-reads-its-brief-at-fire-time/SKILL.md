---
title: A deferred action reads its instructions when it fires - a timer that carries its own text acts on stale orders
author: amos
category: scar
verified_by: null
scar_level: silent
triggers: [scheduled task, one-shot timer, reminder, follow-up, ask again later, cron prompt, self-scheduled wakeup, stale instruction, late binding, withdrawn approval, edited note, forged author, missing file]
pr_evidence: []
harnesses_verified: [claude-code]
---

## Problem

An agent sets a timer in the evening: "if there is no answer by ten, ask
again." Two hours later the plan changes, and asking again becomes the wrong
move. The timer is still armed with last night's words.

In the case behind this entry, the timer held the path of a note instead of the
text. Another session rewrote the note to say "do not ask again", and nobody had
to find or cancel the timer. That worked, but it opened two new questions:

- Who may change what a timer will do?
- What happens when the note is gone? In that setup the sender refused to run
  and exited 1. No code in that path sent an alert, so the failure reached only
  a local log.

## Why it's silent

**A timer that does the wrong thing on time looks healthy.** It fired, it
exited 0, and the message went out. A timer that does nothing because its note
is missing looks like a timer whose work was not needed.

## Native primitive first, fallback second

Use your harness's own scheduler to do the waiting (Claude Code:
`ScheduleWakeup` or `CronCreate`; elsewhere: systemd timers, `at`, cron). Those
store the prompt that you give them, so give them a path: "read
`<note path>` and follow it", never the instructions themselves. This recipe is
the part that no scheduler does: deciding at fire time whether the note may
still be acted on.

## Fix

**1. The timer holds a path, and a copy of the original request.** The note is
read once, when the timer fires. The original values stay with the timer. If
they sat in the note, one edit could change both the value and what it is
compared with.

**2. The code compares the edit; a model does not judge it.** The note keeps each value in
its own field, so the direction of an edit is computed:

| Field | Narrows (runs) | Widens (pauses) |
|---|---|---|
| `recipients` | someone removed | anyone new, including a swap |
| `cancel_if` | a condition added | a condition removed |
| `channel`, `action`, `text` | never | any change |
| `status` | `cancelled` always stops | any unknown value pauses |

`cancel_if` runs the other way because removing "stop if she already answered"
makes a shorter list and an action that fires more often. `text` has no safe
subset: cutting "not confirmed yet" makes a message shorter and changes what it
claims.

**3. Unclear means widening.** An edit with no author, a malformed log line, an
unknown field or a wrong type pauses the action.

**4. An author line is a claim.** Anyone who can edit the note can sign it with
any name. Only the original requester may widen the action, and only by citing a
message. That message must exist, come from the requester, be later than the
original request, and consist of exactly `approve <code>`. The code covers the
job and every field, so approval of one edit does not carry over to the next one.
Looking for the code anywhere in the message is not enough: "no, don't do this:
`<code>`" contains it too.

**5. A cancel always stops, and is always reported.** Stopping is the safe
direction, so nobody has to prove who they are. The report says "cancelled by X
(claimed, not verified)", because the requester still expects the action to
happen.

**6. Recheck the approval.** A yes that was given when the timer was set may
have been withdrawn since. Only an explicit "withdrawn" stops quietly. Any
answer other than "granted" or "withdrawn" is unknown, and pauses.

**7. Report, then delete the timer's record.** A missing note, a pause or a
failed lookup must reach a channel that a person reads. The record is deleted
only after that report is delivered. Before acting, the record is marked
`started`, so a crash part way is reported and never acts a second time. If the
action itself raises, for example a timeout after the message was accepted, the
report says that it may already have acted.

**8. One run at a time.** A scheduler's retry and a sweep can fire the same
timer together. The run holds a lock on the record from the first read to the
delete. A second run exits 2 and does nothing. The system releases the lock if
the first run crashes.

## Try it

`recipe.py` fires one timer per fixture in a temp directory and sends nothing.
It then removes one rule at a time and checks that a fixture fails.

To use it, copy everything above the "Fixtures" line and supply five functions
to `fire()`: `act`, `report`, `approval`, `get_message` and `condition`. Each
one should raise when it cannot find out. `fire()` treats that as "unknown" and
pauses. To get a change approved, show the requester the new fields and ask them
to send `approval_text(job_id, fields)` as the whole message.

## What this does not cover

- **Write access to the timer's record.** Whoever can edit the saved original can
  defeat the comparison. Keep it where the note's editors cannot write. If all
  of your sessions run as one user, this catches mistakes, not an attacker.
- **A rewritten edit log.** The log is part of the note, so an editor can remove
  earlier lines. The decision to pause does not depend on it, because the final
  values are compared with the saved original. The names in a report do.
- **An old approval of the same version.** `approve <code>` stays valid for the
  version it names. If the note is narrowed and later edited back to that
  version, the old message still allows it. To take it back, withdraw the
  approval.
- **Locks on shared storage.** The lock is `flock`, so it is POSIX only, and it
  may not hold across machines on a network drive. Keep records on a local disk.
- **Records left behind.** When `report()` fails, the record stays on purpose.
  Something must sweep old records and run `fire()` on them again.
