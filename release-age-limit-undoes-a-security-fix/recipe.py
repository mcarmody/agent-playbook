# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Fail the build when a package is older than the version that fixed a flaw.

Use it in CI, from the directory that holds the lockfile:

    python3 recipe.py --check package-lock.json floors.json

floors.json names the first fixed version of each package. If an advisory lists
one fix per major version, list them all:

    {"left-pad": ["1.3.1"], "some-lib": ["1.8.4", "2.3.0"]}

Run it with no arguments for the demonstration. It serves a made-up package
from a local registry, so it needs `npm` but no network:

    uv run release-age-limit-undoes-a-security-fix/recipe.py

Exit 0: proved. Exit 1: a check failed. Exit 2: this npm cannot show it.
"""

import base64
import hashlib
import http.server
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
from datetime import datetime, timedelta, timezone


# --- The check: copy this part -------------------------------------------

def version_key(text):
    """Sort key in semver order: 1.0.1-rc.1 comes before 1.0.1."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?", text)
    if not m:
        raise ValueError(f"not an exact version: {text!r}")
    pre = m.group(4)
    parts = [] if pre is None else [
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split(".")]
    return tuple(int(m.group(i)) for i in (1, 2, 3)), pre is None, parts


def is_fixed(version, floors):
    have = version_key(version)
    keys = [version_key(f) for f in floors]
    same_major = [k for k in keys if k[0][0] == have[0][0]]
    if same_major:
        return have >= min(same_major)
    return have[0][0] > max(k[0][0] for k in keys)


def problems(lock, floors):
    """Every copy in the lockfile counts, nested ones too."""
    if "packages" not in lock:
        return ["lockfile has no 'packages' section (needs npm 7 or later)"]
    copies = {}
    for path, entry in lock["packages"].items():
        if "node_modules/" not in path or entry.get("link"):
            continue
        # An aliased install keeps the real name in the entry.
        name = entry.get("name") or path.split("node_modules/")[-1]
        copies.setdefault(name, []).append((path, entry.get("version", "")))
    out = []
    for name, fixed in floors.items():
        if not isinstance(fixed, list) or not fixed:
            out.append(f"{name}: list at least one fixed version")
            continue
        if name not in copies:
            # A misspelled name must not pass for ever.
            out.append(f"{name}: not in the lockfile; fix the name or drop it")
        for path, version in copies.get(name, []):
            try:
                ok = is_fixed(version, fixed)
            except ValueError as e:
                out.append(f"{path}: {e}")
                continue
            if not ok:
                out.append(f"{path}: {version} is below the fix {fixed}")
    return out


def check_files(lock_path, floors_path):
    lock = json.loads(pathlib.Path(lock_path).read_text())
    floors = json.loads(pathlib.Path(floors_path).read_text())
    found = problems(lock, floors)
    for line in found:
        print(f"FAIL {line}")
    if not found:
        print(f"ok: {len(floors)} package(s) at or above the fixed version")
    return 1 if found else 0


# --- Demonstration --------------------------------------------------------

PKG = "demo-parser"
OLD, FIX = "1.0.0", "1.0.1"  # OLD has the flaw; FIX came out yesterday


def tarball(version):
    body = json.dumps({"name": PKG, "version": version}).encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def serve():
    now = datetime.now(timezone.utc)
    times = {OLD: now - timedelta(days=30), FIX: now - timedelta(days=1)}
    balls = {v: tarball(v) for v in times}

    class Registry(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            base = f"http://127.0.0.1:{self.server.server_port}"
            path = self.path.split("?")[0]
            if path == f"/{PKG}":
                stamp = {v: t.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                         for v, t in times.items()}
                body = json.dumps({
                    "name": PKG,
                    "dist-tags": {"latest": FIX},
                    "time": {"created": stamp[OLD], "modified": stamp[FIX],
                             **stamp},
                    "versions": {v: {
                        "name": PKG, "version": v,
                        "dist": {
                            "tarball": f"{base}/{v}.tgz",
                            "integrity": "sha512-" + base64.b64encode(
                                hashlib.sha512(b).digest()).decode(),
                        }} for v, b in balls.items()},
                }).encode()
            elif path[1:-4] in balls:
                body = balls[path[1:-4]]
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Registry)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Project:
    """A throwaway project that ignores the caller's own npm settings."""

    def __init__(self, root, name, registry):
        self.dir = root / name
        self.dir.mkdir()
        (self.dir / "package.json").write_text('{"name":"t","version":"1.0.0"}')
        self.env = {k: v for k, v in os.environ.items()
                    if not k.lower().startswith("npm_config_")}
        self.flags = [f"--registry={registry}", f"--cache={root / 'cache'}-{name}",
                      f"--userconfig={root / 'none'}",
                      f"--globalconfig={root / 'none-global'}",
                      "--no-audit", "--no-fund", "--no-update-notifier",
                      "--ignore-scripts"]

    def npm(self, *args, days):
        return subprocess.run(
            ["npm", *args, f"--min-release-age={days}", *self.flags],
            cwd=self.dir, env=self.env, capture_output=True, text=True,
            timeout=60)

    def lock(self):
        return json.loads((self.dir / "package-lock.json").read_text())

    def version(self):
        p = self.dir / "node_modules" / PKG / "package.json"
        return json.loads(p.read_text())["version"] if p.exists() else None


def demo():
    if not shutil.which("npm"):
        print("CANNOT SHOW: npm is not installed")
        return 2
    failed = []

    def expect(label, ok):
        print(f"{'ok  ' if ok else 'FAIL'} {label}")
        if not ok:
            failed.append(label)

    server = serve()
    registry = f"http://127.0.0.1:{server.server_port}/"
    floors = {PKG: [FIX]}
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)

        # Older npm accepts the setting and ignores it. Probe, do not assume.
        probe = Project(root, "probe", registry)
        r = probe.npm("install", f"{PKG}@{FIX}", days=7)
        if r.returncode == 0:
            v = subprocess.run(["npm", "--version"], capture_output=True,
                               text=True).stdout.strip()
            print(f"CANNOT SHOW: npm {v} ignores min-release-age")
            return 2
        expect("limit on: the exact new version is refused", "ETARGET" in r.stderr)

        p = Project(root, "project", registry)
        r = p.npm("install", f"{PKG}@{FIX}", days=0)
        expect("limit lifted for one command: the fix is installed",
               r.returncode == 0 and p.version() == FIX)
        expect("the check accepts the fixed lockfile",
               not problems(p.lock(), floors))

        r = p.npm("install", f"{PKG}@latest", days=0)
        expect("control, limit off: @latest keeps the fix",
               r.returncode == 0 and p.version() == FIX)

        r = p.npm("install", f"{PKG}@latest", days=7)
        said = r.stdout + r.stderr
        expect("limit on: @latest puts the flawed version back, exit 0",
               r.returncode == 0 and p.version() == OLD)
        expect("npm's output names neither version",
               OLD not in said and FIX not in said)
        manifest = json.loads((p.dir / "package.json").read_text())
        expect("package.json was rewritten to match",
               OLD in manifest["dependencies"][PKG])

        r = p.npm("outdated", days=7)
        expect("limit on: npm outdated reports nothing",
               r.returncode == 0 and not r.stdout.strip())
        r = p.npm("outdated", days=0)
        expect("limit off: npm outdated reports the fix", FIX in r.stdout)

        expect("the check rejects the downgraded lockfile",
               bool(problems(p.lock(), floors)))
    server.shutdown()

    # The check itself, on the cases that a simple comparison gets wrong.
    def bad(packages, floors):
        return bool(problems({"packages": packages}, floors))

    top = f"node_modules/{PKG}"
    nested = f"node_modules/app/{top}"
    two = {PKG: ["1.8.4", "2.3.0"]}
    expect("1.10.0 is above 1.9.0",
           not bad({top: {"version": "1.10.0"}}, {PKG: ["1.9.0"]}))
    expect("a release candidate of the fix is below the fix",
           bad({top: {"version": "1.0.1-rc.1"}}, floors))
    expect("an old nested copy fails",
           bad({top: {"version": FIX}, nested: {"version": OLD}}, floors))
    expect("an old copy under an alias fails",
           bad({top: {"version": FIX},
                "node_modules/x": {"name": PKG, "version": OLD}}, floors))
    expect("2.0.0 fails when 2.x was fixed in 2.3.0",
           bad({top: {"version": "2.0.0"}}, two))
    expect("1.8.4 passes when both majors have a fix",
           not bad({top: {"version": "1.8.4"}}, two))
    expect("a name that is not in the lockfile fails",
           bad({top: {"version": FIX}}, {"demo-praser": [FIX]}))

    print(f"\n{len(failed)} failed" if failed else
          "\nPROVED: the age limit undid the fix silently, and the check caught it.")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--check":
        sys.exit(check_files(sys.argv[2], sys.argv[3]))
    if len(sys.argv) > 1:
        sys.exit("usage: recipe.py [--check package-lock.json floors.json]")
    sys.exit(demo())
