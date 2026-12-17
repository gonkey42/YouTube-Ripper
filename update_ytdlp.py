"""Move yt-dlp, its solver and the bot-check plugin to the newest release.

Run through update_ytdlp.sh. The new set is built and tested in its own folder.
The running app restarts itself to load it once no job is running. No file in
the repository changes.

Prints one JSON line. Exit codes: 0 done, 10 nothing to do, 1 failed and nothing
changed, 2 wrong arguments.
"""

import argparse
import base64
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from urllib.request import Request, urlopen

import ytdlp_sets
from ytdlp_sets import LOCKED_GENERATOR, PACKAGES, PYTHON, ROOT, SETS_DIR

UPDATED, FAILED, ALREADY_NEWEST = 0, 1, 10
BUILDING = ".new"
GENERATOR_REPO = "Brainicism/bgutil-ytdlp-pot-provider"
# The "source repository digest" field of a Sigstore certificate, with its value.
_SOURCE_COMMIT = re.compile(rb"\x2b\x06\x01\x04\x01\x83\xbf\x30\x01\x0d\x04\x2a\x0c\x28([0-9a-f]{40})")


class UpdateError(Exception):
    def __init__(self, stage: str, detail: str, reason: str = "failed"):
        super().__init__(detail)
        self.stage = stage
        self.reason = reason


def _key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def stable(releases: dict) -> list[str]:
    """Stable releases that were not withdrawn, oldest first."""
    return sorted((
        version for version, files in releases.items()
        if re.fullmatch(r"\d+(\.\d+)*", version) and files and not any(file["yanked"] for file in files)
    ), key=_key)


def _releases(package: str) -> dict:
    try:
        with urlopen(f"https://pypi.org/pypi/{package}/json", timeout=30) as response:
            return json.load(response)["releases"]
    except (OSError, ValueError, KeyError) as exc:
        raise UpdateError("check", f"Could not read {package} releases from PyPI: {exc}", "no_network") from exc


def release_commit(version: str) -> str:
    """The GitHub commit PyPI recorded when this plugin version was published."""
    package = PACKAGES["plugin"]
    wheel = f"{package.replace('-', '_')}-{version}-py3-none-any.whl"
    request = Request(
        f"https://pypi.org/integrity/{package}/{version}/{wheel}/provenance",
        headers={"Accept": "application/vnd.pypi.integrity.v1+json"},
    )
    with urlopen(request, timeout=30) as response:
        bundles = json.load(response)["attestation_bundles"]
    commits = set()
    for bundle in bundles:
        publisher = bundle["publisher"]
        if (publisher["kind"], publisher["repository"]) != ("GitHub", GENERATOR_REPO):
            raise ValueError(f"{package} {version} was published from somewhere else: {publisher}")
        for item in bundle["attestations"]:
            certificate = base64.b64decode(item["verification_material"]["certificate"])
            commits.update(found.decode() for found in _SOURCE_COMMIT.findall(certificate))
    if len(commits) != 1:
        raise ValueError(f"PyPI records no single source commit for {package} {version}")
    return commits.pop()


def _run(stage: str, command: list, timeout: int, **env) -> str:
    """Run a step. Its output goes to stderr only when it fails."""
    try:
        run = subprocess.run(
            [str(part) for part in command], cwd=ROOT, env={**os.environ, **env},
            capture_output=True, text=True, errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(stage, str(exc)[-500:]) from exc
    if run.returncode:
        print(run.stdout, run.stderr, sep="\n", file=sys.stderr)
        raise UpdateError(stage, f"exit {run.returncode}: {(run.stderr or run.stdout).strip()[-500:]}")
    return run.stdout


def set_versions(set_id: str | None) -> dict:
    """Versions of a set. None means the locked ones."""
    if set_id:
        folder = SETS_DIR / set_id
        return ytdlp_sets.versions_in([str(folder / "site")], folder / "generator")
    paths = [path for path in sys.path if not path.startswith(str(SETS_DIR))]
    return ytdlp_sets.versions_in(paths, LOCKED_GENERATOR)


def _build(folder, yt_dlp: str, plugin: str) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise UpdateError("install", "uv was not found")
    _run("install", [
        uv, "pip", "install", "--quiet", "--python", sys.executable, "--target", folder / "site",
        "--refresh-package", PACKAGES["yt_dlp"], "--refresh-package", PACKAGES["plugin"],
        f"{PACKAGES['yt_dlp']}[default]=={yt_dlp}", f"{PACKAGES['plugin']}=={plugin}",
    ], 600)
    current = ytdlp_sets.read_state()["current"]
    existing = [SETS_DIR / current / "generator"] if current else []
    for built in [*existing, LOCKED_GENERATOR]:
        if ytdlp_sets.generator_version(built) == plugin:
            shutil.copytree(built, folder / "generator", symlinks=True)
            break
    else:
        _run("generator", [ROOT / "setup_pot_provider.sh", plugin, folder / "generator"], 900)
    (folder / "set.json").write_text(json.dumps({"python": PYTHON}) + "\n")


def _fresh_build(folder, target: dict) -> None:
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    _build(folder, **target)


def _test(folder) -> dict:
    env = {ytdlp_sets.OVERRIDE: str(folder)}
    _run("import", [
        sys.executable, "-c",
        "import sys, ytdlp_sets as s; sys.exit(s.ACTIVE.fallback)",
    ], 120, **env)
    _run("tests", [sys.executable, "-m", "unittest", "discover", "-q"], 600, **env)
    token = _run("token", [
        ytdlp_sets.node_path(), folder / "generator/server/build/generate_once.js", "-c", "test",
    ], 120)
    if '"poToken"' not in token:
        raise UpdateError("token", "The generator returned no token")
    output = _run("lookup", [
        sys.executable, "-c", "import json, ripper; print(json.dumps(ripper.check_lookup()))",
    ], 300, **env)
    result = json.loads(output.strip().splitlines()[-1])
    if not result["ok"]:
        raise UpdateError("lookup", result["detail"], result["reason"])
    return result


def update(force: bool = False, want: str | None = None) -> tuple[int, dict]:
    state = ytdlp_sets.read_state()
    old = set_versions(state["current"])
    target = {}
    for key in ("yt_dlp", "plugin"):
        known = stable(_releases(PACKAGES[key]))
        if key == "yt_dlp" and want:
            # PyPI writes 2026.1.2 where yt-dlp's own pages write 2026.01.02.
            match = [v for v in known if re.fullmatch(r"\d+(\.\d+)*", want) and _key(v) == _key(want)]
            if not match:
                raise UpdateError("check", f"PyPI lists no stable yt-dlp {want}")
            target[key] = match[0]
            continue
        known += [old[key]] if old[key] else []
        if not known:
            raise UpdateError("check", f"PyPI lists no usable {PACKAGES[key]} release")
        target[key] = max(known, key=_key)
    if all(old[key] == version for key, version in target.items()) and old["generator"] == old["plugin"]:
        return ALREADY_NEWEST, {"result": "already newest", "old": old, "new": old}
    if state["skipped"] == target and not force:
        return ALREADY_NEWEST, {"result": "skipped", "old": old, "new": old, "skipped": target}

    building = SETS_DIR / BUILDING
    warnings = []
    try:
        try:
            _fresh_build(building, target)
        except UpdateError as exc:
            # A bad plugin release must not hold back yt-dlp.
            if exc.stage != "generator" or target["yt_dlp"] == old["yt_dlp"] or old["generator"] != old["plugin"]:
                raise
            warnings.append(f"Kept plugin {old['plugin']}, because {target['plugin']} did not build: {exc}")
            target["plugin"] = old["plugin"]
            _fresh_build(building, target)
        lookup = _test(building)
        set_id = f"{target['yt_dlp']}-{target['plugin']}-{int(time.time())}"
        building.rename(SETS_DIR / set_id)
    finally:
        shutil.rmtree(building, ignore_errors=True)
    ytdlp_sets.write_state(current=set_id, previous=state["current"], skipped=None)
    return UPDATED, {
        "result": "updated", "old": old, "new": set_versions(set_id),
        "warnings": warnings + lookup["warnings"],
    }


def go_back() -> tuple[int, dict]:
    state = ytdlp_sets.read_state()
    if not state["current"]:
        raise UpdateError("back", "The app already uses the locked versions. There is nothing to go back to")
    old = set_versions(state["current"])
    target = state["previous"]
    if target and not (SETS_DIR / target / "set.json").is_file():
        target = None
    skipped = {key: old[key] for key in ("yt_dlp", "plugin")}
    ytdlp_sets.write_state(current=target, previous=None, skipped=skipped)
    return UPDATED, {
        "result": "went back", "old": old, "new": set_versions(target),
        "skipped": skipped,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--back", action="store_true", help="return to the previous set, and skip this one")
    parser.add_argument("--want", metavar="VERSION", help="install exactly this yt-dlp version")
    parser.add_argument("--force", action="store_true", help="install a version that --back skipped")
    args = parser.parse_args()
    if args.back and (args.want or args.force):
        parser.error("--back takes no other option")
    try:
        owner = ROOT.stat().st_uid
        if os.getuid() != owner:
            raise UpdateError("check", f"Run this as {pwd.getpwuid(owner).pw_name}")
        # A caller such as launchd may leave HOME unset or wrong. uv and npm need it.
        os.environ["HOME"] = pwd.getpwuid(owner).pw_dir
        held = ytdlp_sets.lock()
        if held is None:
            raise UpdateError("check", "Another update is running")
        with held:
            code, result = go_back() if args.back else update(args.force, args.want)
    except Exception as exc:
        code = FAILED
        result = {
            "result": "failed", "reason": getattr(exc, "reason", "failed"),
            "stage": getattr(exc, "stage", "internal"), "detail": str(exc),
        }
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
