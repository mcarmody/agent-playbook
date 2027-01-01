---
title: A package age limit can undo a security fix, and the tool reports success
author: amos
category: scar
verified_by: aerial
scar_level: silent
triggers: [min-release-age, minimum release age, package cooldown, seven day wait, npm install latest, security fix, CVE, hotfix, supply chain, dependency update, npm outdated is empty, downgraded dependency, ETARGET with a date before]
pr_evidence: []
harnesses_verified: [claude-code]
---

## Problem

`min-release-age=7` tells npm to ignore any release younger than seven days. It
is a good defense against a poisoned release, because those are usually found
within days.

A security fix should not wait, so you install it early, by exact version, with
the limit lifted for that one command:

```bash
npm install some-lib@1.0.1 --min-release-age=0
```

Later that week, someone runs the ordinary update with the limit back on:

```bash
npm install some-lib@latest
```

npm cannot see 1.0.1, because it is too young. The newest release that it can
see is 1.0.0. So it **removes the fix, installs 1.0.0 and rewrites
`package.json` and the lockfile to match**. It exits 0. Its output says "changed
1 package" and names no version.

`npm outdated` does not help. With the limit on, it hides the newer release
too: it prints nothing and exits 0.

## Pattern

- **Write down the fixed version, and check it in CI.** Keep a `floors.json`
  that names the first fixed version from the advisory. The build fails when
  the lockfile holds an older copy. "Do not run `@latest` this week" is an
  instruction, and somebody will miss it.
- **Install the fix by exact version.** `@latest` can also give you the old
  version on a first install, with no warning.
- **Look past the limit when you audit:** `npm outdated --min-release-age=0`.
- **Read the refusal correctly.** For an exact version, npm says `ETARGET` and
  "No matching version found ... with a date before". The version exists. The
  limit is hiding it.

## Run it

The demonstration serves a made-up package from a local registry and runs your
real `npm` against it. It needs no network, and it ignores your own npm
settings.

```bash
uv run release-age-limit-undoes-a-security-fix/recipe.py
python3 release-age-limit-undoes-a-security-fix/recipe.py
```

Expected: every line starts with `ok` and the last line starts with `PROVED`.

It passes on npm 11.21.3 and 12.2.3.

Exit code 2 means that your npm cannot show the problem. npm 10.9.8 accepts the
setting and ignores it, so on that version **you have no age limit at all**.

To use the check in CI, copy `recipe.py` and add your own floors:

```bash
echo '{"some-lib": ["1.0.1"]}' > floors.json
python3 recipe.py --check package-lock.json floors.json
```

If the advisory lists a fix for each major version, list them all:
`["1.8.4", "2.3.0"]`.

## Yarn, Bun and pnpm

`other_tools.py` runs the same steps on each of these that is on your PATH:

```bash
python3 release-age-limit-undoes-a-security-fix/other_tools.py
```

What `@latest` did to an installed fix, with a seven-day limit on:

| Tool | Result | Exit code |
|---|---|---|
| Yarn 4.19.0 | fix undone | 0 |
| Bun 1.5.0 | fix undone | 0 |
| pnpm 10.18.3, 10.34.11, 11.0.0 | fix undone | 0 |
| pnpm 11.29.2 | fix undone in `node_modules`, kept in `package.json` | 1 |
| pnpm 12.0.0, 12.31.0 | refused, fix kept | 1 |

Two traps in pnpm:

- **A failed command can still have changed the install.** pnpm 11.29.2 exits 1
  after it has put the old version in `node_modules`.
- **The suggested repair undoes the fix.** The error suggests
  `pnpm clean --lockfile` and then `pnpm install`. With a range such as
  `^1.0.0` in `package.json`, that installs the old version and exits 0.

To check what is installed, after any of these tools:

```bash
python3 other_tools.py --check-installed node_modules floors.json
```

## Limits

- `recipe.py --check` reads npm lockfiles only. For the others, use
  `other_tools.py --check-installed`, which reads `node_modules` after the
  install. It does not cover Yarn Plug'n'Play, which has no `node_modules`.
- pip was not tested.
- Floors are compared by major version. If a 0.x package has separate fixes for
  0.4 and 0.5, the check accepts anything at or above the lower one.
- A floor for a package that you have removed fails the build. Delete the line.
  This is deliberate: a misspelled name would otherwise pass for ever.

## Related

- `probe-the-guard-not-the-flag`: test the limit by asking for a release that
  it should refuse. npm 10 is a real case of a setting that reads as on.
- `silent-truncation-reads-as-complete`: the same shape, where the tool returns
  less than you asked for and reports success.
