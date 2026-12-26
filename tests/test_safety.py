"""Offline tests for the December 2026 audit fixes: nothing is written for the wrong office,
the wrong photo or an old request, and the bot never says "not updated" when it can't know."""
import logging
import unittest
from datetime import datetime, timezone

try:  # sets fake env and imports bot
    from tests import test_photo_service as flow
except ImportError:  # run as: python -m unittest discover -s tests
    import test_photo_service as flow

from telegram import Update
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application

import bot
from pst_client import PstApiError, PstUncertainError

run = flow.run
CAPTION = "JANE DOE, INTAKE SPECIALIST"


class Message(flow.FakeMessage):
    """Like Telegram: every reply gets its own message number."""
    last_id = 100

    async def reply_text(self, text, reply_markup=None):
        await super().reply_text(text, reply_markup)
        Message.last_id += 1
        return type("Sent", (), {"message_id": Message.last_id, "reply_text": self.reply_text})()


class FussyQuery(flow.FakeQuery):
    """Telegram refusing screen updates: a second tap, or a tap that waited out a Wi-Fi drop."""

    async def answer(self, text=None):
        raise BadRequest("Query is too old and response timeout expired or query id is invalid")

    async def edit_message_reply_markup(self, markup=None):
        raise BadRequest("Message is not modified")


class Base(unittest.TestCase):
    def setUp(self):
        flow.ChatFlow.setUp(self)

    def photo(self, caption=CAPTION, taken="2026:11:10 12:56:31"):
        msg = Message(caption=caption, document=flow.FakeMedia(flow.jpeg(taken)))
        run(bot.handle_photo(flow.FakeUpdate(msg), None))
        return msg

    def tap(self, data, msg, message_id=None, query=flow.FakeQuery):
        shown = type("Shown", (), {"message_id": message_id, "reply_text": msg.reply_text})()
        q = query(data, shown)
        run(bot.handle_photo_button(flow.FakeUpdate(query=q), None))
        return q

    def say(self, text):
        msg = Message(text=text)
        run(bot.handle_message(flow.FakeUpdate(msg), None))
        return msg.replies[-1][0]

    def written(self):
        return sorted(a[0] for a in self.pst.added)


class RightOffice(Base):
    def test_job_at_another_office_is_not_ticked(self):
        self.pst.elsewhere = (546,)
        msg = self.photo()
        text, markup = msg.replies[-1]
        self.assertIn("Not ticked: #546 not at the Glendale office", text)
        self.assertIn("jobs in Glendale are selected", text)
        self.assertIn("⬜ #546 Beta LLC", flow.buttons(markup))
        self.tap("ok", msg, Message.last_id)
        self.assertEqual(self.written(), [541])

    def test_he_can_still_tick_it(self):
        self.pst.elsewhere = (546,)
        msg = self.photo()
        self.tap("t:546", msg, Message.last_id)
        self.tap("ok", msg, Message.last_id)
        self.assertEqual(self.written(), [541, 546])


class RightPhoto(Base):
    def test_buttons_on_an_older_photo_do_nothing(self):
        first = self.photo()
        first_id = Message.last_id
        second = self.photo(caption="PAT EXAMPLE, INTAKE SPECIALIST")
        q = self.tap("ok", first, first_id)
        self.assertEqual(self.written(), [])
        self.assertIn("older message", q.answers[-1])
        self.tap("ok", second, Message.last_id)
        self.assertEqual({a[1] for a in self.pst.added}, {"PAT EXAMPLE, INTAKE SPECIALIST"})

    def test_new_photo_drops_what_was_waiting_even_if_pst_is_down(self):
        self.photo()
        self.pst.search_jobs = lambda **k: (_ for _ in ()).throw(PstApiError("down"))
        self.assertIn("Nothing was updated", self.photo().replies[-1][0])
        self.say("yes")
        self.assertEqual(self.written(), [])

    def test_unknown_job_number_is_never_added(self):
        msg = self.photo()
        self.tap("t:999", msg, Message.last_id)
        self.assertEqual(bot.photo_pending[5]["selected"], {541, 546})


class OldTextRequest(Base):
    TEXT = "served 4 at CT Corporation, Glendale at 12:00 PM to John Doe, Intake Specialist"

    def test_yes_hours_later_writes_nothing(self):
        self.assertIn("Reply YES", self.say(self.TEXT))
        bot.pending_confirmations[5]["created"] -= 3 * 60 * 60
        self.assertIn("Nothing waiting", self.say("yes"))
        self.assertEqual(self.written(), [])

    def test_yes_in_time_still_works(self):
        self.say(self.TEXT)
        self.assertIn("Updated:", self.say("yes"))
        self.assertEqual(self.written(), [541, 543, 545, 546])


class TelegramTrouble(Base):
    def test_submit_still_saves_when_telegram_refuses_the_screen_update(self):
        msg = self.photo()
        self.tap("ok", msg, Message.last_id, query=FussyQuery)
        self.assertEqual(self.written(), [541, 546])

    def test_second_tap_on_submit_writes_once_without_an_error(self):
        msg = self.photo()
        number = Message.last_id
        self.tap("ok", msg, number)
        self.tap("ok", msg, number, query=FussyQuery)
        self.assertEqual(self.written(), [541, 546])

    def test_health_check_can_still_see_a_dropped_connection(self):
        async def dropped():
            raise TimedOut()
        with self.assertLogs(bot.logger, "WARNING") as log:
            run(bot._screen(dropped()))
        self.assertIn("TimedOut", log.output[0], "pi/servect-monitor/healthcheck.py looks for this word")

    def test_long_message_is_cut_not_refused(self):
        self.assertLess(len(bot._fit("x" * 9000)), 4096)
        self.assertEqual(bot._fit("short"), "short")


class HonestAboutPst(Base):
    def test_not_sure_is_said_and_not_reported_to_the_website(self):
        sent = []
        bot.website_sync.report_served = lambda jobs, *a: sent.extend(jobs) or {}
        real = self.pst.update_job

        def update(body):
            if body["Job"]["JobNumber"] == 541:
                raise PstUncertainError("could not reach PST (ReadTimeout)")
            real(body)
        self.pst.update_job = update
        msg = self.photo()
        self.tap("ok", msg, Message.last_id)
        self.assertIn("NOT SURE", msg.replies[-1][0])
        self.assertIn("#541. Check in WebPST", msg.replies[-1][0])
        self.assertNotIn("FAILED", msg.replies[-1][0])
        self.assertEqual(sent, [546])

    def test_saved_after_all_counts_as_updated(self):
        real_comments, saved = self.pst.get_comments, []

        def update(body):
            saved.append(body["Job"]["JobNumber"])
            raise PstUncertainError("could not reach PST (ReadTimeout)")
        self.pst.update_job = update
        self.pst.get_comments = lambda n: [{"IsAttempt": True}] if n in saved else real_comments(n)
        msg = self.photo()
        self.tap("ok", msg, Message.last_id)
        self.assertIn("to: #541, #546", msg.replies[-1][0])
        self.assertNotIn("NOT SURE", msg.replies[-1][0])


class ClientUncertain(flow.Client):
    """pst_client: which failures may still have been saved."""

    def outcome(self, answer, change=True):
        self.answers = [answer]
        with self.assertRaises(PstApiError) as caught:
            self.client.update_job({"Job": {}}) if change else self.client.get_comments(5)
        return type(caught.exception)

    def test_which_failures_are_uncertain(self):
        requests = self.mod.requests
        self.assertIs(self.outcome(requests.ReadTimeout()), PstUncertainError)
        self.assertIs(self.outcome(self.Response(502, None)), PstUncertainError)
        self.assertIs(self.outcome(self.Response(500, {"TransactionErrors": "x"})), PstUncertainError)
        self.assertIs(self.outcome(requests.ConnectTimeout()), PstApiError, "never connected")
        self.assertIs(self.outcome(self.Response(400, {"TransactionErrors": "bad"})), PstApiError, "refused")
        self.assertIs(self.outcome(requests.ReadTimeout(), change=False), PstApiError, "a lookup changes nothing")


class Startup(unittest.TestCase):
    def handled(self, **update):
        app = Application.builder().token("123:fake").build()
        built = []
        real, app_run = bot.Application, type(app).run_polling
        try:
            bot.Application = type("A", (), {"builder": staticmethod(lambda: type("B", (), {
                "token": lambda s, t: s, "build": lambda s: app})())})
            type(app).run_polling = lambda s, **k: built.append(k)
            bot.main()
        finally:
            bot.Application, type(app).run_polling = real, app_run
        self.assertEqual(built, [{"allowed_updates": ["message", "callback_query"]}])
        return any(h.check_update(Update(1, **update)) for h in app.handlers[0])

    def test_edited_messages_are_ignored(self):
        from telegram import Chat, Message as Real, User
        text = Real(1, datetime.now(timezone.utc), Chat(5, "private"), from_user=User(111, "N", False), text="yes")
        self.assertTrue(self.handled(message=text))
        self.assertFalse(self.handled(edited_message=text))

    def test_token_never_reaches_the_log(self):
        record = logging.LogRecord("x", logging.ERROR, "", 0, "The token `fake` was rejected", (), None)
        self.assertNotIn("fake", bot.HideToken("%(message)s").format(record))


if __name__ == "__main__":
    unittest.main()
