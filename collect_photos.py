"""Runs on Nick's computer: file the served photos waiting on the Pi into the job folders.

    returns/<year>/<job number>/<job number>-served-2026-12-28-1229.jpg

Folders that don't exist yet are made. Nothing already in a folder is ever changed or
overwritten. A photo is removed from the Pi only after every copy is saved and checked, so
an interrupted run just finishes next time. Standard library only.

Windows runs this every 10 minutes (deploy/install-photo-pickup.ps1).
By hand:  python collect_photos.py [--returns FOLDER] [--host pi]
"""
import argparse
import hashlib
import json
import logging
import logging.handlers
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REMOTE = "pst-telegram-bot/served_photos"  # from the Pi user's home folder; see photo_outbox.py
WAITING = re.compile(r"\d{10,25}-[0-9a-f]{12}\.json")
JOB = re.compile(r"\d{4,12}")
EXTENSIONS = (".jpg", ".png", ".heic", ".webp")
SSH_SECONDS = 180
# A scheduled task finds Windows' own ssh first, and that one refuses ~/.ssh/config unless its
# Windows permissions are exactly right. Git's ssh, the one used by hand, doesn't mind.
GIT_SSH = Path(r"C:\Program Files\Git\usr\bin\ssh.exe")

logger = logging.getLogger("collect_photos")


class CollectError(Exception):
    pass


def ssh_runner(host):
    """A function that runs one command on the Pi and returns its output as bytes."""
    ssh = str(GIT_SSH) if GIT_SSH.exists() else "ssh"

    def run(command):
        try:
            done = subprocess.run(
                [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=SSH_SECONDS,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CollectError(f"could not reach the Pi ({type(exc).__name__})") from exc
        if done.returncode:
            detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
            raise CollectError(f"the Pi command failed: {detail[-1] if detail else done.returncode}")
        return done.stdout
    return run


def job_folder(returns, job, served_at):
    """returns/2026/2026000634. The year comes from the job number, like the folders made by hand."""
    year = job[:4] if re.fullmatch(r"20\d{8}", job) else f"{served_at:%Y}"
    return returns / year / job


def file_photo(returns, job, served_at, extension, photo):
    """Save the photo in the job's folder. Returns its path, or None if it was already there."""
    folder = job_folder(returns, job, served_at)
    folder.mkdir(parents=True, exist_ok=True)
    stem, count = f"{job}-served-{served_at:%Y-%m-%d-%H%M}", 1
    while True:
        path = folder / f"{stem}{'' if count == 1 else f'-{count}'}{extension}"
        if not path.exists():
            break
        if path.read_bytes() == photo:
            return None
        count += 1
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(photo)
    if partial.read_bytes() != photo:
        raise CollectError(f"{path.name} was not saved correctly")
    partial.rename(path)
    return path


def read_details(raw):
    """The checked contents of one .json from the Pi."""
    try:
        details = json.loads(raw)
        jobs = details["jobs"]
        served_at = datetime.fromisoformat(details["served_at"])
        extension, digest = details["extension"], details["sha256"]
    except (ValueError, KeyError, TypeError) as exc:
        raise CollectError("its details can't be read") from exc
    if not jobs or not all(isinstance(j, str) and JOB.fullmatch(j) for j in jobs) or extension not in EXTENSIONS:
        raise CollectError("its details are not valid")
    return jobs, served_at, extension, digest


def collect(run, returns):
    """File everything that is waiting. Returns (files saved, problems)."""
    if not returns.is_dir():
        raise CollectError(f"the returns folder is missing: {returns}")
    listing = run(f"ls {REMOTE} 2>/dev/null || true").decode("utf-8", "replace")
    saved, problems = [], []
    for name in sorted(n for n in listing.split() if WAITING.fullmatch(n)):
        item = f"{REMOTE}/{name[:-len('.json')]}"
        try:
            jobs, served_at, extension, digest = read_details(run(f"cat {item}.json"))
            photo = run(f"cat {item}.photo")
            if hashlib.sha256(photo).hexdigest() != digest:
                raise CollectError("the photo did not arrive complete")
            for job in jobs:
                path = file_photo(returns, job, served_at, extension, photo)
                if path:
                    saved.append(path)
            run(f"rm {item}.json {item}.photo")
        except (CollectError, OSError) as exc:
            # One bad photo must not hold up the others; it stays on the Pi for the next run.
            problems.append(f"{name}: {exc}")
    return saved, problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--returns", type=Path, default=Path.home() / "Desktop" / "returns")
    parser.add_argument("--host", default="pi", help="the Pi's name in ~/.ssh/config")
    args = parser.parse_args(argv)
    handler = logging.handlers.RotatingFileHandler(
        HERE / "collect_photos.log", maxBytes=200_000, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(message)s")
    try:
        saved, problems = collect(ssh_runner(args.host), args.returns)
    except CollectError as exc:
        saved, problems = [], [str(exc)]
    except Exception:
        logger.exception("Unexpected error")
        return 1
    for path in saved:
        logger.info("Saved %s", path)
    for problem in problems:
        logger.error("Not filed, will try again: %s", problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
