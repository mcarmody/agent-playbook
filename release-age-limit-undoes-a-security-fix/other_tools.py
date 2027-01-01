# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""What Yarn, Bun and pnpm do with an early security fix when the limit is on.

Runs each of the three that is on your PATH against a made-up package on a
local registry. No network. A tool that is missing or too old is skipped.

    python3 release-age-limit-undoes-a-security-fix/other_tools.py

To check installed copies in CI, whichever tool installed them:

    python3 other_tools.py --check-installed node_modules floors.json

The lines that start with "saw" are what your versions do. Exit 0: the check
caught every undone fix. Exit 1: it did not. Exit 2: no tool could be tested. Keep this file next to recipe.py.
"""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

from recipe import FIX, OLD, PKG, is_fixed, serve


# --- The check: copy this part, with is_fixed from recipe.py ---------------

def installed(root):
    """Every package copy that an import can reach from this node_modules.

    Follows links, as Node does. pnpm leaves unlinked old copies in its store,
    and those must not fail the build.
    """
    queue, seen = [pathlib.Path(root).resolve()], set()
    while queue:
        modules = queue.pop()
        if modules in seen or not modules.is_dir():
            continue
        seen.add(modules)
        for entry in sorted(modules.iterdir()):
            if entry.name.startswith("."):
                continue
            scoped = entry.name.startswith("@") and entry.is_dir()
            for package in sorted(entry.iterdir()) if scoped else [entry]:
                real = package.resolve()
                if not (real / "package.json").is_file():
                    continue
                yield real, json.loads((real / "package.json").read_text())
                queue.append(real / "node_modules")
                # In pnpm's store, dependencies sit beside the package.
                home = real.parent
                if home.name.startswith("@"):
                    home = home.parent
                if home.name == "node_modules":
                    queue.append(home)


def problems_installed(root, floors):
    if not pathlib.Path(root).is_dir():
        return [f"{root}: no such directory"]
    out, seen = [], set()
    for path, meta in installed(root):
        name = meta.get("name")
        if name not in floors:
            continue
        seen.add(name)
        try:
            if not is_fixed(meta.get("version", ""), floors[name]):
                out.append(f"{path}: {meta['version']} is below {floors[name]}")
        except ValueError as e:
            out.append(f"{path}: {e}")
    # A misspelled name must not pass for ever.
    out += [f"{n}: not installed; fix the name or drop it"
            for n in floors if n not in seen]
    return out


# --- Demonstration ---------------------------------------------------------

class Project:
    def __init__(self, root, tool, label, registry):
        self.tool, self.registry = tool, registry
        self.dir = root / f"{tool}-{label}"
        self.dir.mkdir()
        home = root / f"home-{tool}-{label}"
        home.mkdir()
        # A private home keeps your own settings and caches out of the result.
        self.env = {k: v for k, v in os.environ.items()
                    if not k.lower().startswith(
                        ("npm_config_", "pnpm_", "yarn_", "bun_", "xdg_"))}
        self.env.update(HOME=str(home), USERPROFILE=str(home),
                        XDG_CONFIG_HOME=str(home / "config"),
                        XDG_DATA_HOME=str(home / "data"),
                        XDG_CACHE_HOME=str(home / "cache"),
                        BUN_INSTALL_CACHE_DIR=str(home / "bun"),
                        YARN_GLOBAL_FOLDER=str(home / "yarn"),
                        # Nothing here may reach the public registry, where a
                        # stranger can own the made-up name.
                        npm_config_registry=registry, YARN_REGISTRY=registry,
                        npm_config_ignore_scripts="true",
                        # Under corepack, use the version that you already run.
                        COREPACK_ENABLE_NETWORK="0",
                        COREPACK_HOME=os.environ.get("COREPACK_HOME") or str(
                            pathlib.Path.home() / ".cache/node/corepack"))

    def manifest(self, spec=None):
        body = {"name": "t", "version": "1.0.0"}
        if spec:
            body["dependencies"] = {PKG: spec}
        (self.dir / "package.json").write_text(json.dumps(body))

    def limit(self, days):
        reg = self.registry
        if self.tool == "yarn":
            (self.dir / "yarn.lock").touch()
            (self.dir / ".yarnrc.yml").write_text(
                f"nodeLinker: node-modules\nenableTelemetry: false\n"
                f"npmRegistryServer: \"{reg.rstrip('/')}\"\n"
                f"unsafeHttpWhitelist: [\"127.0.0.1\"]\n"
                f"npmMinimalAgeGate: {days * 1440}\n")
        elif self.tool == "bun":
            (self.dir / "bunfig.toml").write_text(
                f"[install]\nregistry = \"{reg}\"\n"
                f"minimumReleaseAge = {days * 86400}\n")
        else:
            (self.dir / ".npmrc").write_text(f"registry={reg}\n")
            (self.dir / "pnpm-workspace.yaml").write_text(
                f"minimumReleaseAge: {days * 1440}\n")

    def run(self, *args):
        return subprocess.run([self.tool, *args], cwd=self.dir, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def version(self):
        p = self.dir / "node_modules" / PKG / "package.json"
        return json.loads(p.read_text())["version"] if p.exists() else None


def demo():
    failed, tested = [], []
    floors = {PKG: [FIX]}

    def expect(label, ok, r=None):
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        if not ok:
            failed.append(label)
            if r is not None:
                print(f"     exit {r.returncode}: {(r.stdout + r.stderr)[-600:]}")

    def report(tool, step, p, r):
        """Behavior differs by version, so print it. The check must agree."""
        now = p.version()
        what = {FIX: "fix kept", OLD: "FIX UNDONE"}.get(now, f"installed: {now}")
        print(f"saw  {tool}: {step}: {what}, exit {r.returncode}")
        bad = bool(problems_installed(p.dir / "node_modules", floors))
        expect(f"{tool}: the check says the same",
               now in (OLD, FIX) and bad == (now == OLD), r)

    server = serve()
    registry = f"http://127.0.0.1:{server.server_port}/"
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        for tool in ("yarn", "bun", "pnpm"):
            if not shutil.which(tool):
                print(f"skip {tool}: not installed")
                continue
            # Does this version apply the limit at all? Probe, do not assume.
            probe = Project(root, tool, "probe", registry)
            probe.manifest()
            v = probe.run("--version").stdout.strip()
            if not v or (tool == "yarn" and v.startswith("1.")):
                print(f"skip {tool} {v or '(does not start)'}: no age limit")
                continue
            probe.limit(7)
            r = probe.run("add", f"{PKG}@latest")
            if probe.version() == FIX:
                print(f"skip {tool} {v}: it ignores the age limit")
                continue
            tested.append(f"{tool} {v}")

            p = Project(root, tool, "project", registry)
            p.manifest()
            p.limit(0)
            p.run("add", f"{PKG}@{FIX}")
            r = p.run("add", f"{PKG}@latest")
            expect(f"{tool} {v}: control, limit off: @latest keeps the fix",
                   r.returncode == 0 and p.version() == FIX, r)
            p.limit(7)
            r = p.run("add", f"{PKG}@latest")
            report(tool, "@latest with the limit on", p, r)
            if tool == "pnpm":
                # Now do what the error message of pnpm 11 and 12 suggests.
                p.manifest(f"^{OLD}")
                p.run("clean", "--lockfile")
                r = p.run("install")
                report(tool, "clean --lockfile, then install", p, r)

        # The check itself, on copies that are easy to miss.
        def tree(name, copies):
            base = root / name / "node_modules"
            for where, meta in copies.items():
                (base / where).mkdir(parents=True)
                (base / where / "package.json").write_text(json.dumps(meta))
            return base

        def below(base, floors):
            return [x for x in problems_installed(base, floors) if "below" in x]

        good = {"name": PKG, "version": FIX}
        flawed = {"name": PKG, "version": OLD}
        app = {"name": "app", "version": "1.0.0"}
        expect("an old nested copy fails", bool(below(
            tree("a", {PKG: good, "app": app,
                       f"app/node_modules/{PKG}": flawed}), floors)))
        expect("an old copy under an alias fails", bool(below(
            tree("b", {PKG: good, "x": flawed}), floors)))
        expect("an old scoped copy fails", bool(below(
            tree("c", {"@s/p": {"name": "@s/p", "version": OLD}}),
            {"@s/p": [FIX]})))
        expect("a name that is not installed fails", bool(problems_installed(
            tree("d", {PKG: good}), {"demo-praser": [FIX]})))
        # pnpm's layout: app is linked, and its own dependency sits beside it.
        store = ".pnpm/app@1.0.0/node_modules"
        base = tree("e", {PKG: good, f"{store}/app": app,
                          f"{store}/{PKG}": flawed})
        expect("an old copy that nothing links to passes",
               not below(base, floors))
        (base / "app").symlink_to(base / store / "app")
        expect("an old copy behind a linked package fails",
               bool(below(base, floors)))
    server.shutdown()

    if failed:
        print(f"\n{len(failed)} failed")
        return 1
    if not tested:
        print("\nCANNOT SHOW: none of yarn, bun and pnpm could be tested")
        return 2
    print(f"\nPROVED: the check was right for {', '.join(tested)}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--check-installed":
        found = problems_installed(
            sys.argv[2], json.loads(pathlib.Path(sys.argv[3]).read_text()))
        for line in found:
            print(f"FAIL {line}")
        print("" if found else "ok: every copy is at or above the fixed version")
        sys.exit(1 if found else 0)
    if len(sys.argv) > 1:
        sys.exit("usage: other_tools.py [--check-installed node_modules floors.json]")
    sys.exit(demo())
