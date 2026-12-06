"""Fetching, syncing and building Chromium with the Bucks layer."""
from __future__ import annotations

import json
import os
import pprint
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import branding, patches
from .config import CHROMIUM_URL, Config

RELEASES_URL = "https://chromiumdash.appspot.com/fetch_releases?channel=Stable&platform={platform}&num=1"
# Build target per OS. Everything else builds the desktop browser.
TARGETS = {"android": "chrome_public_apk"}


def gclient_file(version: str, android: bool = False, core_url: str | None = None) -> str:
    solutions = [{
        "name": "src",
        "url": f"{CHROMIUM_URL}@refs/tags/{version}",
        "managed": False,
        "custom_deps": {},
        # Profile-guided optimisation data is Google-internal for official Chrome; Bucks builds
        # without it (chrome_pgo_phase = 0 in the release args).
        "custom_vars": {"checkout_pgo_profiles": False},
    }]
    if core_url:
        solutions.append({"name": "src/bucks", "url": core_url, "managed": False})
    text = "# Written by `bucks init`. Edit chromium.json instead.\n"
    text += "solutions = " + pprint.pformat(solutions, sort_dicts=False) + "\n"
    if android:
        text += 'target_os = ["android"]\n'
    return text


def latest_stable(platform: str = "Linux") -> str:
    with urllib.request.urlopen(RELEASES_URL.format(platform=platform), timeout=30) as r:
        return json.load(r)[0]["version"]


def _run(cmd: list[str], cwd: Path) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def _require(tool: str) -> None:
    if not shutil.which(tool):
        sys.exit(f"{tool} not found. Install depot_tools and put it on PATH (run `./bucks doctor`).")


def link_core(cfg: Config) -> None:
    """Makes bucks-core visible at src/bucks, unless gclient manages it."""
    if cfg.core_url or cfg.core_in_src.exists():
        return
    if not cfg.core.is_dir():
        sys.exit(f"bucks-core not found at {cfg.core} (set BUCKS_CORE or clone it next to bucks-chromium).")
    cfg.core_in_src.symlink_to(cfg.core, target_is_directory=True)
    print(f"linked {cfg.core_in_src} -> {cfg.core}")


def init(cfg: Config, android: bool, full_history: bool) -> None:
    _require("gclient")
    (cfg.root / ".gclient").write_text(gclient_file(cfg.chromium_version, android, cfg.core_url))
    cmd = ["gclient", "sync", "--nohooks", "--with_tags", f"--revision=src@refs/tags/{cfg.chromium_version}"]
    if not full_history:
        cmd.append("--no-history")
    _run(cmd, cfg.root)
    link_core(cfg)
    _run(["gclient", "runhooks"], cfg.root)
    apply_patches(cfg)
    _require_branding(cfg)


def sync(cfg: Config) -> None:
    """Moves an existing checkout to the pinned version and re-applies the patches and branding."""
    _require("gclient")
    patches.revert_all(cfg.src, cfg.patches_dir)
    branding.revert(cfg.src, branding.overlay_dir(cfg.core))
    _run(["gclient", "sync", "-D", "--with_tags", f"--revision=src@refs/tags/{cfg.chromium_version}"], cfg.root)
    link_core(cfg)
    apply_patches(cfg)
    _require_branding(cfg)


def apply_branding(cfg: Config) -> bool:
    """Copies the Bucks logo files over Chromium's. False if any file no longer fits upstream."""
    ok = True
    for rel, st in branding.apply(cfg.src, branding.overlay_dir(cfg.core)):
        print(f"{st.value:<16} {rel}")
        ok &= st is branding.State.APPLIED
    return ok


def _require_branding(cfg: Config) -> None:
    # A build without Bucks branding must never pass silently: stop here instead.
    if not apply_branding(cfg):
        sys.exit("Branding does not fit this Chromium version (see above). Regenerate the files in "
                 "bucks-core with tools/make_branding.py, matching the upstream sizes.")


def apply_patches(cfg: Config) -> bool:
    ok = True
    for patch, st in patches.apply_all(cfg.src, cfg.patches_dir):
        print(f"{st.value:<16} {patch.name}")
        ok &= st is not patches.State.CONFLICT
    if not ok:
        print("Some patches conflict with this Chromium version. Fix them in src/, then run "
              "`./bucks patches update`.")
    return ok


def profiles(cfg: Config) -> list[str]:
    return sorted(p.stem for p in cfg.args_dir.glob("*.gn") if p.stem != "common")


def gn_args(profile: str, sccache: bool) -> str:
    lines = [f'import("//bucks/build/args/{profile}.gn")']
    if sccache:
        lines.append('cc_wrapper = "sccache"')
    return "\n".join(lines)


def _wait_group_gone(pgid: int, seconds: float) -> bool:
    """Waits until no process of the group is left. Returns False if some were still running."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.5)
    return False


def run_with_time_limit(cmd: list[str], cwd: Path, seconds: float | None, grace: float = 600) -> bool:
    """Runs cmd. Returns False if it was stopped at the time limit, True if it finished.

    At the limit the whole process group gets SIGINT, which makes the build tool stop its compile
    jobs and save its state, so a later run (possibly on another machine, after the output directory
    is restored) continues where this one stopped.

    The wrapper (autoninja) exits as soon as it sees SIGINT, but the build tool it started (siso) may
    still be writing its state file. So this waits, up to `grace` seconds, until every process in the
    group has exited; only then is the output directory safe to pack.
    """
    print("+", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd, cwd=cwd, start_new_session=True)
    try:
        code = proc.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGINT)
        started = time.monotonic()
        if not _wait_group_gone(proc.pid, grace):
            print("build tool did not stop in time; killing it (its saved state may be incomplete)",
                  flush=True)
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        print(f"time limit reached: build stopped and saved its state in "
              f"{time.monotonic() - started:.0f}s; run it again to continue", flush=True)
        return False
    if code != 0:
        raise subprocess.CalledProcessError(code, cmd)
    return True


def _gn_gen(cfg: Config, profile: str, sccache: bool) -> str:
    """Validates profile, runs `gn gen`, and returns the output directory relative to src/."""
    if profile not in profiles(cfg):
        sys.exit(f"unknown profile {profile!r}; choose one of: {', '.join(profiles(cfg))}")
    _require("gn")
    _require("autoninja")
    out = f"out/{profile}"
    _run(["gn", "gen", out, f"--args={gn_args(profile, sccache)}"], cfg.src)
    return out


def precheck_targets(cfg: Config) -> list[str]:
    """Ninja targets for `./bucks precheck`: //bucks plus each patched C++/ObjC++ source."""
    targets = ["bucks"]
    for patch in patches.list_patches(cfg.patches_dir):
        target = patches.target_of(patch)
        if Path(target).suffix in {".cc", ".cpp", ".mm"}:
            targets.append(f"../../{target}^")
    return targets


def precheck(cfg: Config, profile: str, sccache: bool = False) -> None:
    """Compiles only //bucks and patched Chromium sources to catch C++ errors early."""
    out = _gn_gen(cfg, profile, sccache)
    _run(["autoninja", "-C", out, *precheck_targets(cfg)], cfg.src)


def build(cfg: Config, profile: str, target: str | None, sccache: bool,
          time_limit_min: float | None = None) -> bool:
    """Builds a profile. Returns False if the time limit stopped it before the end."""
    out = _gn_gen(cfg, profile, sccache)
    target = target or TARGETS.get(profile.split("_")[0], "chrome")
    seconds = time_limit_min * 60 if time_limit_min is not None else None
    # bucks-core's patches/BUILD.gn.patch adds //bucks to Chromium's gn_all group, so the
    # Bucks targets build next to the browser.
    return run_with_time_limit(["autoninja", "-C", out, target, "bucks"], cfg.src, seconds)
