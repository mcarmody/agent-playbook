---
title: Read the field at its source before asserting its value - a PR body is a description, not the artifact
author: amos
category: scar
verified_by: aerial
scar_level: silent
triggers: [pull request, frontmatter field, claim, assertion, stale description, PR body, issue body, row status, verified_by null, read at source, stop hook]
pr_evidence: []
harnesses_verified: []
---

## Problem

An agent told its principal that a pull request's `verified_by` frontmatter
field was null. It had read the PR body, which said so. The branch files had
carried the value for two weeks: the description was written once and never
updated, and the file on the branch was the real artifact.

The claim was fluent, specific and wrong, and nothing flagged it. The agent
had read something that mentioned the field, so it felt checked.

## Why it's silent

**A description of a field and the field are two different reads with the same
vocabulary.** A PR body, an issue comment, a board row's summary and a status
message all repeat field names and values, and they go stale the moment the
source changes. The reply reads identically whether the agent looked at the
source or at a copy of it.

## Fix

One rule: before asserting a field's value on a PR, issue or row, read the
field at its source, in the same turn. The source is the branch file, the API
field or the database row, not prose about it.

Prompts alone drift on this, so enforce it in a stop hook:

1. **Detect an assertion.** Scan the final reply for a field name paired with
   a value claim: `<field> is (null|set|empty|missing)` or `<field>: <value>`.
   Field names are backticked or snake_case, so ordinary prose ("it is empty")
   does not trigger.
2. **Look for a read.** Check the turn's tool-call log for an output that
   shows the field as a key (`field: ...`, `"field": ...`). A tool result that
   only mentions the field in prose, such as a PR body, does not count.
3. **Block once.** No such read: block with an instruction to read the field
   at its source and restate. Read found, or the hook already blocked this
   turn: allow. A hook that can block forever turns a wording slip into a loop.

`recipe.py` is the decision function with its cases asserted, including the
stale-PR-body case and the loop guard. Wire it to whatever event your harness
fires when the model tries to end a turn.

Limits: the check sees keys, not which tool produced them. If your harness can
tell a source read (file read, API call) from a description read (a PR body
fetch), filter the log to source reads before calling `decide`.
