"""Offline tests for the photo + name service flow. No Telegram or PST is contacted.

Run:  python -m unittest discover -s tests -v
"""
import asyncio
import io
import json
import os
import tempfile
import sys
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# bot.py reads these at import; fake values keep the real .env out of tests.
os.environ.update({
    "TELEGRAM_ALLOWED_USER_ID": "111",
    "PST_SERVER_SERIAL_NUMBER": "4",
    "PST_API_USERNAME": "fake",
    "PST_API_PASSWORD": "fake",
    "PST_DBS_CODE": "fake",
    "TELEGRAM_BOT_TOKEN": "fake",
})

from PIL import Image  # noqa: E402

import agents  # noqa: E402
import photo_outbox  # noqa: E402
import photo_service  # noqa: E402
from photo_service import PACIFIC  # noqa: E402


def jpeg(taken=None, offset=None):
    image = Image.new("RGB", (40, 30), "white")
    exif = Image.Exif()
    if taken:
        details = exif.get_ifd(0x8769)
        details[36867] = taken
        if offset:
            details[36881] = offset
    out = io.BytesIO()
    image.save(out, "JPEG", exif=exif)
    return out.getvalue()


class PhotoTime(unittest.TestCase):
    def test_reads_time_taken(self):
        t = photo_service.photo_taken_at(jpeg("2026:11:10 12:56:31"))
        self.assertEqual((t.month, t.day, t.hour, t.minute), (11, 10, 12, 56))
        self.assertEqual(t.utcoffset().total_seconds(), -8 * 3600)  # PST in November

    def test_uses_recorded_offset(self):
        t = photo_service.photo_taken_at(jpeg("2026:11:10 15:56:00", "-05:00"))  # taken on Eastern time
        self.assertEqual((t.hour, t.minute), (12, 56))

    def test_no_metadata_gives_none(self):
        self.assertIsNone(photo_service.photo_taken_at(jpeg()))
        self.assertIsNone(photo_service.photo_taken_at(b"not an image"))

    def test_heic_from_iphone(self):
        try:
            import pillow_heif
        except ImportError:
            self.skipTest("pillow-heif not installed")
        pillow_heif.register_heif_opener()
        exif = Image.Exif()
        exif.get_ifd(0x8769)[36867] = "2026:11:10 09:05:00"
        out = io.BytesIO()
        Image.new("RGB", (40, 30), "white").save(out, "HEIF", exif=exif.tobytes())
        t = photo_service.photo_taken_at(out.getvalue())
        self.assertEqual((t.hour, t.minute), (9, 5))

    def test_message_time_to_pacific(self):
        t = photo_service.to_pacific(datetime(2026, 11, 10, 20, 56, tzinfo=timezone.utc))
        self.assertEqual((t.hour, t.minute), (12, 56))


class Recipient(unittest.TestCase):
    def test_exactly_as_typed(self):
        self.assertEqual(photo_service.parse_recipient("JANE DOE, INTAKE SPECIALIST"), "JANE DOE, INTAKE SPECIALIST")
        self.assertEqual(photo_service.parse_recipient("  Pat Example,   Intake Specialist. "), "Pat Example, Intake Specialist")
        self.assertEqual(photo_service.parse_recipient("served to Jane Doe, Intake Specialist"), "Jane Doe, Intake Specialist")
        self.assertEqual(photo_service.parse_recipient("Jane Doe"), "Jane Doe")

    def test_missing(self):
        for bad in ("", "   ", "...", None):
            with self.assertRaises(photo_service.NoRecipientError):
                photo_service.parse_recipient(bad)


class Formats(unittest.TestCase):
    def test_pst_datetime_matches_pst(self):
        self.assertEqual(photo_service.pst_datetime(datetime(2026, 11, 6, 12, 56, tzinfo=PACIFIC)), "11/6/2026 12:56 pm")
        self.assertEqual(photo_service.pst_datetime(datetime(2026, 11, 6, 9, 5, tzinfo=PACIFIC)), "11/6/2026 9:05 am")
        self.assertEqual(photo_service.pst_datetime(datetime(2026, 11, 6, 0, 1, tzinfo=PACIFIC)), "11/6/2026 12:01 am")

    def test_reads_pst_received_time(self):
        t = photo_service.parse_pst_datetime("11/7/2026  1:33 pm")
        self.assertEqual((t.day, t.hour, t.minute), (7, 13, 33))
        self.assertIsNone(photo_service.parse_pst_datetime(""))


SERVED = datetime(2026, 11, 10, 12, 56, tzinfo=PACIFIC)
JOBS = [
    {"JobNumber": 541, "ReceivedDateTime": "11/7/2026  1:33 pm", "ServeeFullNameAndAddress": "Acme Widgets, Inc., C T Corporation System, 330 N Brand Blvd"},
    {"JobNumber": 543, "ReceivedDateTime": "11/8/2026  9:00 am", "ServeeFullNameAndAddress": "Gamma Holdings, LLC, C T Corporation System"},
    {"JobNumber": 545, "ReceivedDateTime": "11/10/2026  2:10 pm", "ServeeFullNameAndAddress": "Late Order Inc., C T Corporation System"},
]
COMMENTS = {
    541: [{"CommentText": "Created by ServeCT website order #60", "IsAttempt": False}],
    543: [{"CommentText": "Sam Example, Intake Specialist", "IsAttempt": True}],
    545: [],
}


class Eligible(unittest.TestCase):
    def test_filters(self):
        eligible, skipped = photo_service.eligible_jobs(JOBS, COMMENTS, SERVED)
        self.assertEqual([j["JobNumber"] for j in eligible], [541])
        self.assertEqual({j["JobNumber"]: r for j, r in skipped}, {543: "already has a service comment", 545: "received after the photo was taken"})

    def test_both_spellings(self):
        self.assertEqual(photo_service.address_variants("C T Corporation System"), ["C T Corporation System", "CT Corporation System"])
        self.assertEqual(photo_service.address_variants("CT Corporation System"), ["CT Corporation System", "C T Corporation System"])

    def test_merge_keeps_each_job_once(self):
        merged = photo_service.merge_jobs([{"JobNumber": 7}, {"JobNumber": 3}], [{"JobNumber": 3}, {"JobNumber": 9}])
        self.assertEqual([j["JobNumber"] for j in merged], [3, 7, 9])

    def test_label(self):
        self.assertEqual(photo_service.job_label(JOBS[0]), "#541 Acme Widgets")


# ---------------------------------------------------------------- whole chat flow, fakes only

import bot  # noqa: E402


class FakePst:
    def __init__(self):
        self.added = []
        self.searches = []

    def search_jobs(self, **params):
        self.searches.append(params)
        if "ServeeCity" in params:
            return [j for j in self.all_jobs() if j["JobNumber"] not in self.elsewhere]
        return self.all_jobs()

    elsewhere = ()  # job numbers PST does not have in Glendale

    def all_jobs(self):
        return [dict(j) for j in JOBS] + [{"JobNumber": 546, "ReceivedDateTime": "11/9/2026  8:00 am", "ServeeFullNameAndAddress": "Beta LLC, C T Corporation System"}]

    def get_comments(self, number):
        return COMMENTS.get(number, [])

    def add_comment(self, number, text, when, is_attempt=True, is_status_report=True):
        self.added.append((number, text, when, is_attempt, is_status_report))

    servees = {}

    def get_servees(self, number):
        return self.servees.get(number, [{"ID": f"party-{number}", "IsPartyToBeServed": True, "PartyType": "Corporation",
                                          "LastName": "Acme Widgets", "Address1": "C T Corporation System", "ServeeStatus": ""}])

    def update_job(self, body):
        self.bodies = getattr(self, "bodies", []) + [body]
        job = body["Job"]
        comment = job["CreateComments"][0]
        self.added.append((job["JobNumber"], comment["CommentText"], comment["CommentDateTime"], comment["IsAttempt"], comment["IsStatusReport"]))


class FakeFile:
    def __init__(self, data):
        self.data = data

    async def download_as_bytearray(self):
        return bytearray(self.data)


class FakeMedia:
    def __init__(self, data):
        self.data = data

    async def get_file(self):
        return FakeFile(self.data)


class FakeMessage:
    def __init__(self, text=None, caption=None, photo=None, document=None, date=None):
        self.text, self.caption, self.document = text, caption, document
        self.photo = [photo] if photo else []
        self.date = date or datetime(2026, 11, 10, 21, 0, tzinfo=timezone.utc)  # 1:00 pm Pacific
        self.replies = []

    async def reply_text(self, text, reply_markup=None):
        self.replies.append((text, reply_markup))


class FakeQuery:
    def __init__(self, data, message):
        self.data, self.message = data, message
        self.answers, self.edits = [], []

    async def answer(self, text=None):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append((text, reply_markup))

    async def edit_message_reply_markup(self, markup=None):
        self.edits.append((None, markup))


class FakeUpdate:
    def __init__(self, message=None, query=None, user=111):
        self.message = message
        self.callback_query = query
        self.effective_user = type("U", (), {"id": user})()
        self.effective_chat = type("C", (), {"id": 5})()


def run(coro):
    return asyncio.run(coro)


def buttons(markup):
    return [b.text for row in markup.inline_keyboard for b in row]


class ChatFlow(unittest.TestCase):
    def setUp(self):
        self.pst = FakePst()
        bot.pst = self.pst
        bot.photo_pending.clear()
        bot.pending_confirmations.clear()
        # Never contact servect.net from tests.
        bot.website_sync.report_served = lambda *a, **k: {}
        # No name list unless a test makes one: the real one on the Pi must never leak into tests.
        self.dir = tempfile.mkdtemp()
        agents.AGENTS_FILE = os.path.join(self.dir, "ct_agents.json")
        agents.USAGE_FILE = os.path.join(self.dir, "ct_agents_usage.json")
        photo_outbox.OUTBOX = os.path.join(self.dir, "served_photos")

    def names(self, *names):
        with open(agents.AGENTS_FILE, "w", encoding="utf-8") as fh:
            json.dump({"updated": "2026-11-10", "names": list(names)}, fh)

    def test_pick_the_name_from_the_list(self):
        self.names("PAT EXAMPLE", "LEE SAMPLE-TESTCASE LONGNAME", "AMY TWO")
        msg = FakeMessage(document=FakeMedia(jpeg("2026:11:10 12:56:31")))  # no caption
        run(bot.handle_photo(FakeUpdate(msg), None))
        text, markup = msg.replies[-1]
        self.assertIn("Tap a name", text)
        self.assertEqual([[b.text for b in row] for row in markup.inline_keyboard],
                         [["Amy Two"], ["Lee Sample-Testcase Longname"], ["Pat Example"], ["Cancel"]],
                         "alphabetical; a long name gets its own row")
        q = FakeQuery("n:2", msg)   # third in the order shown: Pat Example
        run(bot.handle_photo_button(FakeUpdate(query=q), None))
        self.assertEqual(bot.photo_pending[5]["recipient"], "PAT EXAMPLE, INTAKE SPECIALIST")
        self.assertIn('Served person entry: First "Pat", Last "Example"', msg.replies[-1][0])
        # Next photo: the picked name now comes first.
        run(bot.handle_photo(FakeUpdate(msg), None))
        self.assertEqual(msg.replies[-1][1].inline_keyboard[0][0].text, "Pat Example")

    def test_typed_name_overrides_the_picked_one(self):
        self.names("PAT EXAMPLE")
        msg = FakeMessage(document=FakeMedia(jpeg("2026:11:10 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg), None))
        run(bot.handle_photo_button(FakeUpdate(query=FakeQuery("n:0", msg)), None))
        typed = FakeMessage(text="Robin Other, Receptionist")
        run(bot.handle_message(FakeUpdate(typed), None))
        self.assertIn("Served: Robin Other, Receptionist", typed.replies[-1][0])
        one_word = FakeMessage(text="thanks")
        run(bot.handle_message(FakeUpdate(one_word), None))
        self.assertIn("A photo is waiting", one_word.replies[-1][0])
        self.assertEqual(bot.photo_pending[5]["recipient"], "Robin Other, Receptionist")
        self.assertEqual(self.pst.added, [], "nothing is written until Submit")
        run(bot.handle_message(FakeUpdate(FakeMessage(text="submit")), None))
        self.assertEqual({a[1] for a in self.pst.added}, {"Robin Other, Receptionist"})

    def test_old_unsubmitted_photo_is_forgotten(self):
        msg = FakeMessage(caption="Jane Doe", document=FakeMedia(jpeg("2026:11:10 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg), None))
        bot.photo_pending[5]["created"] -= 3 * 60 * 60
        late_yes = FakeMessage(text="yes")
        run(bot.handle_message(FakeUpdate(late_yes), None))
        self.assertEqual(self.pst.added, [], "a yes three hours later must not apply the old photo")
        self.assertIn("Nothing waiting to confirm", late_yes.replies[-1][0])
        q = FakeQuery("ok", msg)
        run(bot.handle_photo_button(FakeUpdate(query=q), None))
        self.assertEqual(self.pst.added, [])
        self.assertIn("finished or expired", q.answers[-1])

    def test_photo_as_file_with_caption(self):
        msg = FakeMessage(caption="JANE DOE, INTAKE SPECIALIST", document=FakeMedia(jpeg("2026:11:10 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg), None))
        text, markup = msg.replies[-1]
        self.assertIn("Tue 11/10 12:56 PM (from the photo)", text)
        self.assertIn("Served: JANE DOE, INTAKE SPECIALIST", text)
        self.assertIn("Which jobs should get this? Your open C T Corporation System jobs are all selected.", text)
        self.assertIn("#543 Gamma Holdings: already has a service comment", text)
        self.assertIn("Not ticked: #545 came into PST after the photo was taken", text)
        self.assertEqual(buttons(markup), ["✅ #541 Acme Widgets", "⬜ #545 Late Order Inc.", "✅ #546 Beta LLC", "Submit (2)", "Cancel"],
                         "a job received after the photo is offered, but not ticked")
        self.assertCountEqual(self.pst.searches, [
            {"ServerSerialNumber": 4, "ServeeAddress1": name, "SearchPurpose": "UnfinishedJobs", **city}
            for name in ("C T Corporation System", "CT Corporation System") for city in ({}, {"ServeeCity": "Glendale"})
        ], "searches both ways the agent's name is typed in PST, and which of those are in Glendale")
        self.assertEqual(self.pst.added, [], "nothing written before confirming")

        # Leave #546 out, then confirm.
        q = FakeQuery("t:546", msg)
        run(bot.handle_photo_button(FakeUpdate(query=q), None))
        self.assertEqual(buttons(q.edits[-1][1])[2:4], ["⬜ #546 Beta LLC", "Submit (1)"])
        q = FakeQuery("ok", msg)
        run(bot.handle_photo_button(FakeUpdate(query=q), None))
        self.assertEqual(self.pst.added, [(541, "JANE DOE, INTAKE SPECIALIST", "11/10/2026 12:56 pm", True, True)])
        self.assertIn("to: #541", msg.replies[-1][0])
        self.assertIn("Served person Jane Doe (Intake Specialist, CORPORATE - REGISTERED AGENT) added on: #541", msg.replies[-1][0])
        job = self.pst.bodies[0]["Job"]
        self.assertEqual(job["CreateServeeDetails"][0]["FirstName"], "Jane")
        self.assertEqual(job["PartyToBeServed"]["ServeeStatus"], "Ignore")
        self.assertNotIn(5, bot.photo_pending)

    def test_compressed_photo_uses_send_time_and_asks_for_name(self):
        msg = FakeMessage(photo=FakeMedia(jpeg()))  # Telegram stripped the metadata; no caption
        run(bot.handle_photo(FakeUpdate(msg), None))
        self.assertIn("Who did you serve?", msg.replies[-1][0])
        reply = FakeMessage(text="Pat Example, Intake Specialist")
        run(bot.handle_message(FakeUpdate(reply), None))
        text, markup = reply.replies[-1]
        self.assertIn("Tue 11/10 1:00 PM (when you sent it; the photo had no date", text)
        run(bot.handle_message(FakeUpdate(FakeMessage(text="yes")), None))
        self.assertEqual(sorted(a[0] for a in self.pst.added), [541, 546])
        self.assertTrue(all(a[2] == "11/10/2026 1:00 pm" for a in self.pst.added))

    def test_cancel_writes_nothing(self):
        msg = FakeMessage(caption="Jane Doe", document=FakeMedia(jpeg("2026:11:10 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg), None))
        q = FakeQuery("x", msg)
        run(bot.handle_photo_button(FakeUpdate(query=q), None))
        self.assertEqual(self.pst.added, [])
        self.assertIn("Cancelled", q.edits[-1][0])

    def test_old_photo_warns(self):
        msg = FakeMessage(caption="Jane Doe", document=FakeMedia(jpeg("2026:11:09 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg), None))
        self.assertIn("taken a while ago", msg.replies[-1][0])

    def test_stranger_is_refused(self):
        msg = FakeMessage(caption="Jane Doe", document=FakeMedia(jpeg("2026:11:10 12:56:31")))
        run(bot.handle_photo(FakeUpdate(msg, user=999), None))
        self.assertEqual(self.pst.searches, [])
        self.assertEqual(msg.replies[-1][0], "Not authorized.")

    def test_old_text_format_still_works(self):
        msg = FakeMessage(text="served 2 at CT Corporation, Glendale at 12:00 PM to John Doe, Intake Specialist")
        run(bot.handle_message(FakeUpdate(msg), None))
        self.assertIn("You said 2 job(s), but I found 4", msg.replies[-1][0])
        self.assertEqual(self.pst.added, [])


if __name__ == "__main__":
    unittest.main()


class ServedPerson(unittest.TestCase):
    """The servee entry copies the one Nick made by hand with + ADD ANOTHER in WebPST."""

    def test_split_name(self):
        self.assertEqual(photo_service.split_name("PAT Q EXAMPLE, INTAKE SPECIALIST"), ("Pat", "Q Example"))
        self.assertEqual(photo_service.split_name("jane o'neil-smith"), ("Jane", "O'Neil-Smith"))
        self.assertEqual(photo_service.split_name("Jo McTest, Intake"), ("Jo", "McTest"), "mixed case kept as typed")
        self.assertEqual(photo_service.split_name("Prince"), ("Prince", ""))
        self.assertEqual(photo_service.split_name(""), ("", ""))

    def test_entry_matches_webpst(self):
        servees = [{"ID": "abc", "IsPartyToBeServed": True, "PartyType": "Corporation", "FirstName": "",
                    "LastName": "ACME WIDGETS, INC.", "AddressType": "Other", "Address1": "C T Corporation System",
                    "Address2": "330 N Brand Blvd", "City": "Glendale", "State": "CA", "Zip": "91203",
                    "County": "Los Angeles", "Relationship": "", "ServeeStatus": ""}]
        body, added = photo_service.service_update_body(2026000999, "PAT EXAMPLE, INTAKE SPECIALIST",
                                                        "11/12/2026 12:54 pm", "PAT EXAMPLE, INTAKE SPECIALIST", servees)
        self.assertTrue(added)
        job = body["Job"]
        self.assertEqual(job["CreateComments"][0]["CommentText"], "PAT EXAMPLE, INTAKE SPECIALIST")
        self.assertEqual(job["CreateServeeDetails"], [{
            "IsActualService": True, "IsRepresentativeToBeServed": False, "PartyType": "NaturalPerson",
            "FirstName": "Pat", "LastName": "Example", "Relationship": "Intake Specialist", "ServeeStatus": "Served",
            "ServiceDetails": {"ServedDateTime": "11/12/2026 12:54 pm", "TypeServiceSerialNumber": 9},
            "AddressType": "Work", "Address1": "C T Corporation System", "Address2": "330 N Brand Blvd",
            "City": "Glendale", "State": "CA", "Zip": "91203", "County": "Los Angeles",
        }])
        party = job["PartyToBeServed"]
        self.assertEqual(party["ID"], "abc")
        self.assertEqual(party["ServeeStatus"], "Ignore")
        self.assertEqual(party["LastName"], "ACME WIDGETS, INC.", "existing party fields are sent back unchanged")
        self.assertEqual(party["Address2"], "330 N Brand Blvd")
        self.assertEqual(party["PartyType"], "Corporation")

    def test_no_second_served_person(self):
        servees = [{"ID": "abc", "IsPartyToBeServed": True, "ServeeStatus": "Ignore"},
                   {"ID": "def", "IsActualService": True, "FirstName": "Someone"}]
        body, added = photo_service.service_update_body(1, "PAT EXAMPLE", "11/12/2026 12:54 pm", "PAT EXAMPLE", servees)
        self.assertFalse(added)
        self.assertNotIn("CreateServeeDetails", body["Job"])
        self.assertNotIn("PartyToBeServed", body["Job"])
        self.assertIn("CreateComments", body["Job"], "the comment is still added")

    def test_party_already_ignored_left_alone(self):
        servees = [{"ID": "abc", "IsPartyToBeServed": True, "ServeeStatus": "Ignore"}]
        body, added = photo_service.service_update_body(1, "PAT EXAMPLE", "11/12/2026 12:54 pm", "PAT EXAMPLE", servees)
        self.assertTrue(added)
        self.assertNotIn("PartyToBeServed", body["Job"])


class NoTokenInLogs(unittest.TestCase):
    def test_request_urls_not_logged(self):
        import logging
        self.assertGreaterEqual(logging.getLogger("httpx").getEffectiveLevel(), logging.WARNING)
        self.assertGreaterEqual(logging.getLogger("httpcore").getEffectiveLevel(), logging.WARNING)


class CommentBoxes(unittest.TestCase):
    def test_all_seven_boxes_checked(self):
        from pst_client import PstClient
        body = PstClient.comment_body(2026000542, "JANE DOE, INTAKE SPECIALIST", "11/10/2026 12:56 pm")
        comment = body["Job"]["CreateComments"][0]
        self.assertEqual(body["Job"]["JobNumber"], 2026000542)
        self.assertEqual(comment["CommentText"], "JANE DOE, INTAKE SPECIALIST")
        self.assertEqual(comment["CommentDateTime"], "11/10/2026 12:56 pm")
        for box in ("IsAffidavit", "IsFieldSheet", "IsStatusReport", "IsInvoice", "IsDiligence", "IsAttempt", "IsReviewed"):
            self.assertIs(comment[box], True, box)


class Client(unittest.TestCase):
    """pst_client: sign in again after a 401, and turn network trouble into PstApiError."""

    def setUp(self):
        import pst_client
        self.mod = pst_client
        self.calls = []
        self.answers = []
        self._post, self._request = pst_client.requests.post, pst_client.requests.request

        class Response:
            def __init__(self, status, body):
                self.status_code, self._body, self.ok, self.text = status, body, status < 400, ""

            def json(self):
                if self._body is None:
                    raise ValueError("not json")
                return self._body

        self.Response = Response

        def post(url, **kw):
            self.calls.append(("token", kw.get("timeout")))
            return Response(200, {"access_token": "t%d" % len(self.calls)})

        def request(method, url, **kw):
            self.calls.append((method, kw["headers"]["Authorization"], kw.get("timeout")))
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        pst_client.requests.post = post
        pst_client.requests.request = request
        self.client = pst_client.PstClient("u", "p", "d")

    def tearDown(self):
        self.mod.requests.post, self.mod.requests.request = self._post, self._request

    def test_signs_in_again_after_401(self):
        self.answers = [self.Response(401, {}), self.Response(200, {"Jobs": [{"JobNumber": 1}]})]
        self.assertEqual(self.client.search_jobs(), [{"JobNumber": 1}])
        self.assertEqual([c[0] for c in self.calls], ["token", "GET", "token", "GET"])
        self.assertNotEqual(self.calls[1][1], self.calls[3][1], "the retry uses the new sign-in")
        self.assertTrue(all(c[-1] == 30 for c in self.calls), "every call has a time limit")

    def test_network_trouble_is_a_pst_error(self):
        self.answers = [self.mod.requests.ConnectionError("down")]
        with self.assertRaises(self.mod.PstApiError) as caught:
            self.client.get_comments(5)
        self.assertIn("could not reach PST", str(caught.exception))

    def test_refusal_and_junk_answers(self):
        self.answers = [self.Response(200, {"IsSuccess": False, "TransactionErrors": ["bad field"]}), self.Response(502, None)]
        with self.assertRaises(self.mod.PstApiError):
            self.client.update_job({"Job": {}})
        with self.assertRaises(self.mod.PstApiError) as caught:
            self.client.get_servees(5)
        self.assertIn("HTTP 502", str(caught.exception))
