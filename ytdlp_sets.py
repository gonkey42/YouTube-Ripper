"""Choose which yt-dlp this process uses. Import this before yt_dlp.

update_ytdlp.sh puts each newer yt-dlp in its own folder under SETS_DIR, with
the bot-check plugin and the generator built for that plugin. The set named in
state.json wins. If it is missing or does not import, the versions
from uv.lock are used instead.
"""

from dataclasses import dataclass, field
import fcntl
import importlib
from importlib import metadata
import json
import logging
import os
from pathlib import Path
import pwd
import shutil
import sys

from diagnostics import HOMEBREW_NODE_PATH

logger = logging.getLogger(__name__)

ROOT = Path(__file__).parent
# Outside the repository, so `git clean` cannot delete the sets.
SETS_DIR = Path(
    os.environ.get("YOUTUBE_RIPPER_YTDLP_DIR")
    or Path(pwd.getpwuid(os.getuid()).pw_dir, "Library/Application Support/youtube-ripper/ytdlp")
)
LOCKED_GENERATOR = ROOT / "pot-provider"
# A set folder to use instead of the chosen one, or "locked". For testing.
OVERRIDE = "YOUTUBE_RIPPER_YTDLP_SET"
PACKAGES = {"yt_dlp": "yt-dlp", "yt_dlp_ejs": "yt-dlp-ejs", "plugin": "bgutil-ytdlp-pot-provider"}
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"


@dataclass(frozen=True)
class Active:
    """What this process loaded, and what it was asked to load."""

    wanted: str | None
    set_id: str | None = None
    fallback: str | None = None
    generator: Path = LOCKED_GENERATOR
    versions: dict = field(default_factory=dict)


def read_state() -> dict:
    state = {"current": None, "previous": None, "skipped": None}
    try:
        saved = json.loads((SETS_DIR / "state.json").read_text())
        state.update({key: saved.get(key) for key in state})
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError) as exc:
        logger.warning("Ignoring unreadable %s: %s", SETS_DIR / "state.json", exc)
    return state


def write_state(**state) -> None:
    temp = SETS_DIR / "state.json.new"
    temp.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(temp, SETS_DIR / "state.json")


def lock():
    """Return an open lock file, or None while an update holds it."""
    SETS_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(SETS_DIR / ".lock", "w")  # noqa: SIM115
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def node_path() -> str:
    return str(HOMEBREW_NODE_PATH) if os.access(HOMEBREW_NODE_PATH, os.X_OK) else "node"


def generator_version(folder: Path) -> str | None:
    """Version of a generator that has been built, or None."""
    try:
        if not (folder / "server/build/generate_once.js").is_file():
            return None
        return json.loads((folder / "server/package.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return None


def versions_in(paths: list[str] | None, generator: Path) -> dict:
    """Versions installed on these import paths. None means this process's own."""
    found = dict.fromkeys(PACKAGES)
    for key, package in PACKAGES.items():
        if paths is None:
            try:
                found[key] = metadata.version(package)
            except metadata.PackageNotFoundError:
                pass
        else:
            found[key] = next((d.version for d in metadata.distributions(name=package, path=paths)), None)
    return {**found, "generator": generator_version(generator)}


def _load(folder: Path) -> None:
    info = json.loads((folder / "set.json").read_text())
    if info["python"] != PYTHON:
        raise RuntimeError(f"it was built for Python {info['python']}, and this is {PYTHON}")
    if "yt_dlp" in sys.modules:
        raise RuntimeError("yt_dlp was imported before ytdlp_sets")
    site = folder / "site"
    sys.path.insert(0, str(site))
    importlib.invalidate_caches()
    for name in ("yt_dlp", "yt_dlp_ejs"):
        module = importlib.import_module(name)
        if not Path(module.__file__).is_relative_to(site):
            raise RuntimeError(f"{name} is missing from it")


def _unload(folder: Path) -> None:
    """Undo a failed load, so the locked versions import cleanly."""
    site = str(folder / "site")
    sys.path[:] = [path for path in sys.path if path != site]
    sys.meta_path[:] = [finder for finder in sys.meta_path if not type(finder).__module__.startswith("yt_dlp")]
    for name, module in list(sys.modules.items()):
        origin = getattr(module, "__file__", None) or ""
        if origin.startswith(site + os.sep) or name.split(".")[0] in ("yt_dlp", "yt_dlp_ejs", "yt_dlp_plugins"):
            del sys.modules[name]
    importlib.invalidate_caches()


def activate() -> Active:
    override = os.environ.get(OVERRIDE)
    if override == "locked":
        wanted = None
    else:
        wanted = override or read_state()["current"]
    if wanted:
        # An absolute override path replaces SETS_DIR here.
        folder = SETS_DIR / wanted
        already_imported = "yt_dlp" in sys.modules
        try:
            _load(folder)
            generator = folder / "generator"
            return Active(wanted, wanted, None, generator, versions_in(None, generator))
        except Exception as exc:
            if not already_imported:
                _unload(folder)
            fallback = f"{type(exc).__name__}: {exc}"
            logger.warning("Using the locked yt-dlp, because set %s did not load: %s", wanted, fallback)
            return Active(wanted, None, fallback, versions=versions_in(None, LOCKED_GENERATOR))
    return Active(None, versions=versions_in(None, LOCKED_GENERATOR))


def restart_needed() -> bool:
    """True when a different set was chosen after this process started."""
    return not os.environ.get(OVERRIDE) and read_state()["current"] != ACTIVE.wanted


def status() -> dict:
    return {
        "versions": ACTIVE.versions,
        "source": "updated set" if ACTIVE.set_id else "uv.lock",
        "set": ACTIVE.set_id,
        "fallback_reason": ACTIVE.fallback,
        "restart_needed": restart_needed(),
    }


def remove_old_sets() -> None:
    """Delete sets nothing uses. Call only at app start, when no older app is running."""
    if not SETS_DIR.is_dir():
        return
    held = lock()
    if held is None:
        return
    with held:
        state = read_state()
        keep = {state["current"], state["previous"], ACTIVE.set_id}
        for folder in SETS_DIR.iterdir():
            if folder.is_dir() and folder.name not in keep:
                shutil.rmtree(folder, ignore_errors=True)


ACTIVE = activate()
