"""Offline tests: a submitted photo ends up in each job's returns folder.

The Pi half (photo_outbox.py) and the computer half (collect_photos.py) are tested together,
with a fake connection that reads the outbox folder directly."""
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

try:  # sets fake env and imports bot
    from tests import test_photo_service as flow
except ImportError:  # run as: python -m unittest discover -s tests
    import test_photo_service as flow

import bot
import collect_photos
import photo_outbox
from pst_client import PstApiError, PstUncertainError

run = flow.run
SERVED = datetime(2026, 11, 10, 12, 56, tzinfo=flow.PACIFIC)


def waiting():
    try:
        return sorted(n for n in os.listdir(photo_outbox.OUTBOX) if n.endswith(".json"))
    except FileNotFoundError:
        return []


def details():
    return [json.loads(Path(photo_outbox.OUTBOX, n).read_text()) for n in waiting()]


class FakePi:
    """Answers the exact commands collect_photos sends."""

    def __init__(self):
        self.commands = []
        self.damage = False

    def __call__(self, command):
        self.commands.append(command)
        if command.startswith("ls "):
            return "\n".join(os.listdir(photo_outbox.OUTBOX)).encode() if os.path.isdir(photo_outbox.OUTBOX) else b""
        paths = [Path(photo_outbox.OUTBOX, n) for n in re.findall(re.escape(collect_photos.REMOTE) + r"/(\S+)", command)]
        if command.startswith("cat "):
            data = paths[0].read_bytes()
            return data[:-1] if self.damage and paths[0].suffix == ".photo" else data
        if command.startswith("rm "):
            for path in paths:
                path.unlink()
            return b""
        raise AssertionError(command)


class BotKeepsThePhoto(unittest.TestCase):
    def setUp(self):
        flow.ChatFlow.setUp(self)
        self.image = flow.jpeg("2026:11:10 12:56:31")

    def submit(self, *unselect, button="ok"):
        msg = flow.FakeMessage(caption="JANE DOE, INTAKE SPECIALIST", document=flow.FakeMedia(self.image))
        run(bot.handle_photo(flow.FakeUpdate(msg), None))
        for data in [f"t:{n}" for n in unselect] + [button]:
            run(bot.handle_photo_button(flow.FakeUpdate(query=flow.FakeQuery(data, msg)), None))
        return msg.replies[-1][0]

    def test_saved_only_for_the_jobs_he_submitted(self):
        self.assertIn("Photo saved for the returns folder: #541.", self.submit(546))
        self.assertEqual([d["jobs"] for d in details()], [["541"]])
        self.assertTrue(details()[0]["served_at"].startswith("2026-11-10T12:56:31"))
        photo = Path(photo_outbox.OUTBOX, waiting()[0].replace(".json", ".photo"))
        self.assertEqual(photo.read_bytes(), self.image, "the original photo, with its own date inside")

    def test_cancel_saves_nothing(self):
        self.submit(button="x")
        self.assertEqual(waiting(), [])

    def test_job_pst_refused_gets_no_photo_and_not_sure_does(self):
        def update(body):
            raise PstApiError("refused") if body["Job"]["JobNumber"] == 541 else PstUncertainError("quiet")
        self.pst.update_job = update
        self.submit()
        self.assertEqual([d["jobs"] for d in details()], [["546"]])

    def test_a_full_card_is_said_and_pst_is_still_updated(self):
        real = photo_outbox.save
        self.addCleanup(setattr, photo_outbox, "save", real)

        def full(*a):
            raise OSError("No space left on device")
        photo_outbox.save = full
        with self.assertLogs(bot.logger, "ERROR"):
            reply = self.submit()
        self.assertIn("Photo NOT saved", reply)
        self.assertIn("to: #541, #546", reply)

    def test_says_when_the_computer_has_not_been_collecting(self):
        photo_outbox.save(self.image, [1], SERVED)
        self.assertEqual(photo_outbox.overdue(), 0)
        self.assertEqual(photo_outbox.overdue(time.time() + 25 * 3600), 1)


class ComputerFilesThePhoto(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        photo_outbox.OUTBOX = str(self.dir / "served_photos")
        self.returns = self.dir / "returns"
        self.returns.mkdir()
        self.image = flow.jpeg("2026:11:10 12:56:31")
        self.pi = FakePi()

    def collect(self):
        return collect_photos.collect(self.pi, self.returns)

    def files(self):
        return sorted(p.relative_to(self.returns).as_posix() for p in self.returns.rglob("*") if p.is_file())

    def test_existing_and_new_folders(self):
        have = self.returns / "2026" / "2026000541"
        have.mkdir(parents=True)
        (have / "2026000541.pdf").write_bytes(b"proof")
        photo_outbox.save(self.image, [2026000541, 2026000546], SERVED)
        saved, problems = self.collect()
        self.assertEqual((len(saved), problems), (2, []))
        self.assertEqual(self.files(), [
            "2026/2026000541/2026000541-served-2026-11-10-1256.jpg",
            "2026/2026000541/2026000541.pdf",
            "2026/2026000546/2026000546-served-2026-11-10-1256.jpg"])
        self.assertEqual(saved[0].read_bytes(), self.image)
        self.assertEqual((have / "2026000541.pdf").read_bytes(), b"proof")
        self.assertEqual(os.listdir(photo_outbox.OUTBOX), [], "removed from the Pi once filed")
        self.assertEqual(self.collect(), ([], []), "nothing left to do")

    def test_year_comes_from_the_job_number(self):
        photo_outbox.save(self.image, [2026000700], datetime(2027, 1, 4, 9, 0, tzinfo=flow.PACIFIC))
        self.collect()
        self.assertEqual(self.files(), ["2026/2026000700/2026000700-served-2027-01-04-0900.jpg"])

    def test_never_overwrites(self):
        other = flow.jpeg("2026:11:10 12:56:59")
        for photo in (self.image, other, self.image):
            photo_outbox.save(photo, [2026000541], SERVED)
        self.collect()
        name = "2026/2026000541/2026000541-served-2026-11-10-1256"
        self.assertEqual(self.files(), [name + "-2.jpg", name + ".jpg"], "a different photo is kept too; a repeat is not")
        self.assertEqual((self.returns / (name + ".jpg")).read_bytes(), self.image)

    def test_incomplete_photo_stays_on_the_pi(self):
        photo_outbox.save(self.image, [2026000541], SERVED)
        self.pi.damage = True
        saved, problems = self.collect()
        self.assertEqual(saved, [])
        self.assertIn("did not arrive complete", problems[0])
        self.assertEqual((self.files(), len(waiting())), ([], 1))
        self.pi.damage = False
        self.assertEqual(len(self.collect()[0]), 1, "the next run files it")

    def test_bad_details_never_become_a_path_or_block_the_rest(self):
        photo_outbox.save(self.image, ["../../oops"], SERVED)
        photo_outbox.save(self.image, [2026000541], SERVED)
        saved, problems = self.collect()
        self.assertEqual((len(saved), len(problems)), (1, 1))

    def test_missing_returns_folder_is_a_problem_not_a_new_folder(self):
        with self.assertRaises(collect_photos.CollectError):
            collect_photos.collect(self.pi, self.dir / "gone")
        self.assertEqual(self.pi.commands, [])

    def test_file_ending_matches_the_photo(self):
        self.assertEqual(photo_outbox.photo_extension(self.image), ".jpg")
        self.assertEqual(photo_outbox.photo_extension(b"\x00\x00\x00\x24ftypheic"), ".heic")
        self.assertEqual(photo_outbox.photo_extension(b"\x89PNG\r\n"), ".png")


if __name__ == "__main__":
    unittest.main()
