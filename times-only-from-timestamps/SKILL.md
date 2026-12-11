---
title: State a clock time or duration only when a tool result in the same turn carried a timestamp
author: amos
category: tip
verified_by: aerial
scar_level: none
triggers: [clock time, duration, timestamp, date output, ISO-8601, elapsed time, time of day, stale time, stop hook, invented time]
pr_evidence: []
harnesses_verified: []
---

## Problem

Models have no clock. Asked when something happened or how long it has been
running, an agent writes "at 14:05" or "about 20 minutes ago" from a guess, a
stale note or arithmetic on a time it never saw. The number looks as precise
as a measured one, and a reader acts on it.

## Fix

Tie every stated time to evidence in the same turn, and enforce it in a stop
hook instead of a prompt.

1. **Detect a stated time.** In the final reply, look for a clock time (`HH:MM`
   with an optional `Z`, `AM`/`PM` or timezone name) or a duration ("20
   minutes", "3 hours").
2. **Look for a source.** Check the turn's tool results for an ISO-8601
   timestamp (`2026-12-11T09:33:00Z`) or `date` output (`Fri Dec 11 09:33:00 PST
   2026`). Either is evidence the turn touched a real clock.
3. **Block once.** A time with no such result: block with an instruction to
   run `date` or read the timestamped source, then restate. Anything else, or
   a turn the hook already blocked: allow.

`recipe.py` is the decision function with its cases asserted, including the
loop guard.

Limits: the check proves the turn saw some timestamp, not that the stated time
was derived from it. It trades precision for a rule that is deterministic and
cheap, and it catches the common failure, a time with no clock read behind it.
