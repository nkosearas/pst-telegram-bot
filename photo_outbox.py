"""Keep each served photo on the Pi until Nick's computer files it.

The bot runs on the Pi, but the job folders ("returns") are on Nick's computer, which is
sometimes off. So after a photo is submitted, the photo and the job numbers it went to are
saved here as two files, and collect_photos.py on the computer picks them up:

    <id>.photo   the photo, byte for byte as it was sent
    <id>.json    {"jobs": ["2026000634"], "served_at": "...", "extension": ".jpg", "sha256": "..."}

The .json is written last, so when it is there the photo is complete.
"""
import hashlib
import json
import os
import time

OUTBOX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "served_photos")
OVERDUE_SECONDS = 24 * 60 * 60


def photo_extension(image_bytes):
    """The file ending that matches the photo's real type (its sent name can be wrong)."""
    if image_bytes.startswith(b"\x89PNG"):
        return ".png"
    if image_bytes[4:8] == b"ftyp":
        return ".heic"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def save(image_bytes, job_numbers, served_at):
    """Save one photo for these jobs. Raises OSError if it can't be written."""
    digest = hashlib.sha256(image_bytes).hexdigest()
    os.makedirs(OUTBOX, mode=0o700, exist_ok=True)
    name = f"{time.time_ns()}-{digest[:12]}"
    details = {
        "jobs": [str(n) for n in job_numbers],
        "served_at": served_at.isoformat(timespec="seconds"),
        "extension": photo_extension(image_bytes),
        "sha256": digest,
    }
    _write(name + ".photo", image_bytes)
    _write(name + ".json", json.dumps(details).encode("utf-8"))


def _write(name, data):
    path = os.path.join(OUTBOX, name)
    with open(path + ".tmp", "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(path + ".tmp", path)


def overdue(now=None):
    """How many photos the computer should have picked up by now but hasn't."""
    cutoff = (now if now is not None else time.time()) - OVERDUE_SECONDS
    try:
        names = [n for n in os.listdir(OUTBOX) if n.endswith(".json")]
    except OSError:
        return 0
    return sum(1 for n in names if int(n.split("-")[0]) / 1e9 < cutoff)


def summary(job_numbers):
    """One or two lines for Dispatch's reply."""
    lines = ["Photo saved for the returns folder: " + ", ".join(f"#{n}" for n in job_numbers) + "."]
    late = overdue()
    if late:
        lines.append(f"⚠️ {late} older photo(s) are still waiting for your computer. If it has been on, "
                     "check collect_photos.log there.")
    return "\n".join(lines)
