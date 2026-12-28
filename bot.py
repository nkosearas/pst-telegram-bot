import asyncio
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

import agents
from locations import load_locations
from message_parser import ParseError, parse_message
import photo_outbox
import photo_service
from pst_client import PstApiError, PstClient, PstUncertainError
import website_sync

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


class HideToken(logging.Formatter):
    """Last line of defence: error details can quote the bot token, so blank it out."""

    def format(self, record):
        text = super().format(record)
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        return text.replace(token, "<bot token>") if token else text


for _handler in logging.getLogger().handlers:
    _handler.setFormatter(HideToken("%(asctime)s %(levelname)s %(message)s"))

ALLOWED_USER_ID = int(os.environ["TELEGRAM_ALLOWED_USER_ID"])
SERVER_SERIAL_NUMBER = int(os.environ["PST_SERVER_SERIAL_NUMBER"])

pst = PstClient(
    api_username=os.environ["PST_API_USERNAME"],
    api_password=os.environ["PST_API_PASSWORD"],
    dbs_code=os.environ["PST_DBS_CODE"],
)

# chat_id -> {"created": time, "jobs": [...], "parsed": {...}}
pending_confirmations = {}

# chat_id -> photo service waiting for a name or a confirm:
# {"jobs": [...], "selected": set(job numbers), "skipped": [(job, reason)],
#  "served_at": datetime, "time_from_photo": bool, "recipient": str or None, "address": str,
#  "image": bytes}
photo_pending = {}

# A photo or text that was never submitted is forgotten after this long, so a "yes" typed
# hours later can't apply an old one to that day's job list.
PHOTO_PENDING_SECONDS = 2 * 60 * 60
PST_LOOKUPS_AT_ONCE = 4
TELEGRAM_MAX = 4000  # Telegram refuses messages over 4,096 characters
YES_WORDS = ("yes", "y", "confirm", "submit")


def _unexpired(store, chat_id):
    pending = store.get(chat_id)
    if pending is not None and time.time() - pending.get("created", 0) > PHOTO_PENDING_SECONDS:
        store.pop(chat_id, None)
        return None
    return pending


def _current_photo(chat_id):
    return _unexpired(photo_pending, chat_id)


def _fit(text):
    return text if len(text) <= TELEGRAM_MAX else text[:TELEGRAM_MAX] + "\n(cut short: too long for Telegram)"


async def _screen(call):
    """Run a Telegram call that only tidies the screen. If Telegram refuses it (a second tap,
    or a tap that waited out a Wi-Fi drop), the real work must still go on."""
    try:
        await call
    except TelegramError as exc:
        # The Pi's health check counts "TimedOut" and "NetworkError" in this log: keep the type name.
        logger.warning("Telegram refused a screen update: %s: %s", type(exc).__name__, exc)


def _is_authorized(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id == ALLOWED_USER_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        return
    await update.message.reply_text(
        "Ready.\n\n"
        "After serving at C T Corporation: send the photo you took there. I'll show the "
        "C T intake staff as buttons; tap who you served. Serving someone not on the list? "
        "Type the name and title instead (or put them in the caption), e.g. JANE DOE, INTAKE SPECIALIST.\n"
        "/names shows the list and its date.\n"
        "Send the photo as a File (paperclip > File) so its own date and time are used; "
        "a normal photo loses them and the bot uses the time you sent it instead.\n\n"
        "The old text format still works too:\n"
        "served 10 at CT Corporation, Glendale at 12:00 PM to John Doe, Intake Specialist"
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("Not authorized.")
        logger.warning("Unauthorized message from user id %s", update.effective_user.id if update.effective_user else "unknown")
        return

    text = (update.message.text or "").strip()
    chat_id = update.effective_chat.id

    photo = _current_photo(chat_id)
    if photo is not None:
        if text.lower() in ("no", "n", "cancel"):
            photo_pending.pop(chat_id, None)
            await update.message.reply_text("Cancelled. Nothing was updated.")
            return
        if photo["recipient"] is None:
            try:
                photo["recipient"] = photo_service.parse_recipient(text)
            except photo_service.NoRecipientError as exc:
                await update.message.reply_text(str(exc))
                return
            await _show_photo_summary(chat_id, update.message.reply_text)
            return
        if text.lower() in YES_WORDS:
            await _apply_photo_service(chat_id, update.message.reply_text)
            return
        # A name is already chosen and Nick types something else: a typed name always
        # overrides the picked one. (The old "served N at ..." format still goes through.)
        try:
            parse_message(text)
        except ParseError:
            if len(text.replace(",", " ").split()) < 2:
                await update.message.reply_text(
                    "A photo is waiting. Tap Submit to finish, or Cancel. "
                    "To change who was served, type the full name and title.")
                return
            try:
                photo["recipient"] = photo_service.parse_recipient(text)
            except photo_service.NoRecipientError as exc:
                await update.message.reply_text(str(exc))
                return
            await _show_photo_summary(chat_id, update.message.reply_text)
            return

    if text.lower() in YES_WORDS:
        await _confirm_and_update(chat_id, update)
        return

    if text.lower() in ("no", "n", "cancel"):
        pending_confirmations.pop(chat_id, None)
        await update.message.reply_text("Cancelled. Nothing was updated.")
        return

    try:
        parsed = parse_message(text)
    except ParseError as exc:
        await update.message.reply_text(str(exc))
        return

    locations = load_locations()
    address = locations.get(parsed["firm"].strip().lower())
    if not address or address.startswith("REPLACE_WITH"):
        await update.message.reply_text(
            f"\"{parsed['firm']}\" isn't set up in locations.json yet.\n\n"
            "Open a real job in WebPST for this location, copy the exact Party to be "
            "Served street address, and add it to locations.json as:\n"
            f'  "{parsed["firm"].strip().lower()}": "<that address>"\n\n'
            "Nothing was updated."
        )
        return

    try:
        jobs = await asyncio.to_thread(
            pst.search_jobs,
            ServerSerialNumber=SERVER_SERIAL_NUMBER,
            ServeeAddress1=address,
            ServeeCity=parsed["city"],
            SearchPurpose="UnfinishedJobs",
        )
    except PstApiError as exc:
        await update.message.reply_text(f"PST API error: {exc}")
        return
    except Exception:
        logger.exception("Unexpected error calling PST API")
        await update.message.reply_text("Unexpected error reaching PST. Nothing was updated.")
        return

    if len(jobs) != parsed["count"]:
        job_list = "\n".join(f"  #{j['JobNumber']}" for j in jobs) or "  (none)"
        await update.message.reply_text(
            f"You said {parsed['count']} job(s), but I found {len(jobs)} open, unfinished job(s) "
            f"with a Party to be Served address matching \"{address}\", {parsed['city']}:\n{job_list}\n\n"
            "Nothing was updated. Double check and resend, or handle this one in WebPST directly."
        )
        return

    pending_confirmations[chat_id] = {"created": time.time(), "jobs": jobs, "parsed": parsed}
    photo_pending.pop(chat_id, None)
    job_list = "\n".join(f"  #{j['JobNumber']} — {j.get('ServeeLastFirstMiddle', '')}" for j in jobs)
    await update.message.reply_text(
        f"Found {len(jobs)} job(s) at {parsed['firm']}, {parsed['city']}:\n{job_list}\n\n"
        f"Will add this comment to each job:\n"
        f"\"Served to {parsed['recipient']}, {parsed['title']} at {parsed['time']}.\"\n\n"
        "Reply YES to confirm or NO to cancel."
    )


async def _confirm_and_update(chat_id, update):
    pending = _unexpired(pending_confirmations, chat_id)
    pending_confirmations.pop(chat_id, None)
    if not pending:
        await update.message.reply_text("Nothing waiting to confirm.")
        return

    parsed = pending["parsed"]
    comment_text = f"Served to {parsed['recipient']}, {parsed['title']} at {parsed['time']}."
    comment_datetime = datetime.now(photo_service.PACIFIC).strftime("%m/%d/%Y %I:%M%p")

    updated, unsure, failed = [], [], []
    for job in pending["jobs"]:
        job_number = job["JobNumber"]
        try:
            await asyncio.to_thread(pst.add_comment, job_number, comment_text, comment_datetime)
            updated.append(job_number)
        except PstUncertainError:
            unsure.append(job_number)
        except PstApiError as exc:
            failed.append((job_number, str(exc)))
        except Exception as exc:
            logger.exception("Unexpected error updating job %s", job_number)
            failed.append((job_number, "unexpected error"))

    lines = []
    if updated:
        lines.append("Updated: " + ", ".join(f"#{n}" for n in updated))
    if unsure:
        lines.append(_unsure_line(unsure))
    if failed:
        lines.append("Failed: " + ", ".join(f"#{n} ({err})" for n, err in failed))
    await update.message.reply_text(_fit("\n".join(lines)) if lines else "Nothing was updated.")


def _unsure_line(numbers):
    return ("NOT SURE (PST stopped answering, it may or may not be saved): " + ", ".join(f"#{n}" for n in numbers)
            + ". Check in WebPST before sending again.")


# ---------------------------------------------------------------- photo + name

def _find_photo_jobs(address):
    """(open jobs at this agent, comments by job, numbers of the jobs in Glendale)."""
    variants = photo_service.address_variants(address)
    searches = [{"ServerSerialNumber": SERVER_SERIAL_NUMBER, "ServeeAddress1": variant,
                 "SearchPurpose": "UnfinishedJobs", **city}
                for city in ({}, {"ServeeCity": photo_service.DEFAULT_CITY}) for variant in variants]
    with ThreadPoolExecutor(PST_LOOKUPS_AT_ONCE) as pool:
        found = list(pool.map(lambda search: pst.search_jobs(**search), searches))
        jobs = photo_service.merge_jobs(*found[:len(variants)])
        numbers = [job["JobNumber"] for job in jobs]
        comments = dict(zip(numbers, pool.map(pst.get_comments, numbers)))
    nearby = {job["JobNumber"] for job in photo_service.merge_jobs(*found[len(variants):])}
    return jobs, comments, nearby


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A photo taken at the registered agent, captioned with who was served."""
    if not _is_authorized(update):
        await update.message.reply_text("Not authorized.")
        return
    chat_id = update.effective_chat.id
    message = update.message
    # A new photo replaces anything still waiting, so a later "yes" can't apply the old one.
    photo_pending.pop(chat_id, None)
    pending_confirmations.pop(chat_id, None)

    try:
        if message.document:
            file = await message.document.get_file()
        else:
            file = await message.photo[-1].get_file()
        image_bytes = bytes(await file.download_as_bytearray())
    except Exception:
        logger.exception("Could not download the photo")
        await message.reply_text("I couldn't download that photo. Try sending it again. Nothing was updated.")
        return

    sent_at = photo_service.to_pacific(message.date)
    taken_at = photo_service.photo_taken_at(image_bytes)
    served_at = taken_at or sent_at

    recipient = None
    if message.caption:
        try:
            recipient = photo_service.parse_recipient(message.caption)
        except photo_service.NoRecipientError:
            recipient = None

    address = load_locations().get(photo_service.DEFAULT_LOCATION)
    if not address:
        await message.reply_text("C T Corporation isn't set up in locations.json. Nothing was updated.")
        return

    try:
        jobs, comments, nearby = await asyncio.to_thread(_find_photo_jobs, address)
    except PstApiError as exc:
        await message.reply_text(f"PST API error: {exc}\nNothing was updated.")
        return
    except Exception:
        logger.exception("Unexpected error calling PST API")
        await message.reply_text("Unexpected error reaching PST. Nothing was updated.")
        return

    eligible, skipped = photo_service.eligible_jobs(jobs, comments, served_at)
    late = [job for job, reason in skipped if reason == photo_service.LATE_REASON]
    skipped = [(job, reason) for job, reason in skipped if reason != photo_service.LATE_REASON]
    elsewhere = [job for job in photo_service.merge_jobs(eligible, late) if job["JobNumber"] not in nearby]
    eligible = [job for job in eligible if job["JobNumber"] in nearby]
    late = [job for job in late if job["JobNumber"] in nearby]
    if not eligible and not late and not elsewhere:
        lines = [f"No open jobs at {address} are waiting for service. Nothing was updated."]
        lines += [f"  {photo_service.job_label(job)}: {reason}" for job, reason in skipped]
        await message.reply_text(_fit("\n".join(lines)))
        return

    photo_pending[chat_id] = {
        "created": time.time(),
        "jobs": photo_service.merge_jobs(eligible, late, elsewhere),
        "selected": {job["JobNumber"] for job in eligible},
        "late": [job["JobNumber"] for job in late],
        "elsewhere": [job["JobNumber"] for job in elsewhere],
        "skipped": skipped,
        "served_at": served_at,
        "time_from_photo": taken_at is not None,
        "sent_at": sent_at,
        "recipient": recipient,
        "address": address,
        "image": image_bytes,
    }
    if recipient is None:
        await _ask_who(chat_id, message.reply_text)
        return
    await _show_photo_summary(chat_id, message.reply_text)


# ---------------------------------------------------------------- who was served

def _name_keyboard(names):
    """Two names per row; callback "n:<index>" into the names shown."""
    rows, row = [], []
    for i, name in enumerate(names):
        button = InlineKeyboardButton(name.title()[:40], callback_data=f"n:{i}")
        if len(name) > 16:  # a long name would be cut off in a half-width button
            if row:
                rows.append(row)
                row = []
            rows.append([button])
            continue
        row.append(button)
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("Cancel", callback_data="x")])
    return InlineKeyboardMarkup(rows)


async def _ask_who(chat_id, reply):
    listed = agents.load()
    pending = photo_pending[chat_id]
    pending["names"] = agents.ordered(listed["names"], agents.load_usage())
    if not pending["names"]:
        await reply("Got the photo. Who did you serve? Send the name and title, e.g. JANE DOE, INTAKE SPECIALIST")
        return
    lines = ["Got the photo. Who did you serve? Tap a name.",
             "Someone else? Just type their name and title, e.g. JANE DOE, INTAKE SPECIALIST"]
    note = agents.age_note(listed["updated"])
    if note:
        lines.append("⚠️ " + note)
    _remember_message(pending, await reply("\n".join(lines), reply_markup=_name_keyboard(pending["names"])))


async def names_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        return
    listed = agents.load()
    if not listed["names"]:
        await update.message.reply_text("No C T name list on the Pi yet (ct_agents.json). Ask Claude to add it.")
        return
    lines = [f"C T Corporation authorized employees ({len(listed['names'])}), list from {listed['updated'] or 'unknown date'}:"]
    lines += ["  " + n.title() for n in sorted(listed["names"], key=str.upper)]
    note = agents.age_note(listed["updated"])
    if note:
        lines += ["", note]
    await update.message.reply_text("\n".join(lines))


def _photo_summary(pending):
    served_at = pending["served_at"]
    if pending["time_from_photo"]:
        when = f"{photo_service.friendly_time(served_at)} (from the photo)"
        gap = abs((pending["sent_at"] - served_at).total_seconds())
        if gap > 6 * 3600:
            when += "\n\u26a0\ufe0f The photo was taken a while ago. Make sure it's the right one."
    else:
        when = (f"{photo_service.friendly_time(served_at)} (when you sent it; the photo had no date. "
                "Send it as a File next time to use the photo's own time)")
    count = len(pending["selected"])
    ticked = "are all selected" if not pending.get("elsewhere") else f"in {photo_service.DEFAULT_CITY} are selected"
    first, last = photo_service.split_name(pending["recipient"])
    lines = [
        f"Served: {pending['recipient']}",
        f"Time: {when}",
        f"Served person entry: First \"{first}\", Last \"{last}\", Intake Specialist, "
        "CORPORATE - REGISTERED AGENT",
        "",
        f"Which jobs should get this? Your open {pending['address']} jobs {ticked}. "
        f"Tap a job to unselect it (tap again to put it back), then tap Submit. "
        f"{count} selected now.",
    ]
    if pending.get("late"):
        lines.append("")
        lines.append("Not ticked: " + ", ".join(f"#{n}" for n in pending["late"])
                     + " came into PST after the photo was taken. Tap to include if you did serve it.")
    if pending.get("elsewhere"):
        lines.append("")
        lines.append("Not ticked: " + ", ".join(f"#{n}" for n in pending["elsewhere"])
                     + f" not at the {photo_service.DEFAULT_CITY} office in PST. Tap to include if you did serve it here.")
    if pending["skipped"]:
        lines.append("")
        lines.append("Not included:")
        lines += [f"  {photo_service.job_label(job)}: {reason}" for job, reason in pending["skipped"]]
    return _fit("\n".join(lines))


def _photo_keyboard(pending):
    rows = []
    for job in pending["jobs"]:
        mark = "\u2705" if job["JobNumber"] in pending["selected"] else "\u2b1c"
        rows.append([InlineKeyboardButton(f"{mark} {photo_service.job_label(job)}"[:60], callback_data=f"t:{job['JobNumber']}")])
    count = len(pending["selected"])
    rows.append([
        InlineKeyboardButton(f"Submit ({count})", callback_data="ok"),
        InlineKeyboardButton("Cancel", callback_data="x"),
    ])
    return InlineKeyboardMarkup(rows)


async def _show_photo_summary(chat_id, reply):
    pending = photo_pending[chat_id]
    _remember_message(pending, await reply(_photo_summary(pending), reply_markup=_photo_keyboard(pending)))


def _remember_message(pending, sent):
    """Only the newest message's buttons count: an older one shows another photo or name."""
    pending["message_id"] = getattr(sent, "message_id", None)


def _is_old_message(pending, query):
    shown = getattr(query.message, "message_id", None)
    return None not in (shown, pending.get("message_id")) and shown != pending["message_id"]


async def handle_photo_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_authorized(update):
        await query.answer("Not authorized.")
        return
    chat_id = update.effective_chat.id
    pending = _current_photo(chat_id)
    data = query.data or ""
    if pending is not None and _is_old_message(pending, query):
        await _screen(query.answer("This is an older message. Use the buttons on the newest one."))
        await _screen(query.edit_message_reply_markup(None))
        return
    if pending is not None and pending["recipient"] is None and data.startswith("n:"):
        names = pending.get("names") or []
        index = int(data[2:]) if data[2:].isdigit() else -1
        if not 0 <= index < len(names):
            await _screen(query.answer("That list is out of date. Send the photo again."))
            return
        name = names[index]
        pending["recipient"] = agents.recipient_for(name)
        try:
            agents.record_pick(name)
        except OSError:
            logger.warning("Could not save the name pick count")
        await _screen(query.answer(name.title()))
        await _screen(query.edit_message_text(f"Served: {pending['recipient']}"))
        await _show_photo_summary(chat_id, query.message.reply_text)
        return
    if pending is None or (pending["recipient"] is None and data != "x"):
        await _screen(query.answer("This one is finished or expired. Send the photo again."))
        await _screen(query.edit_message_reply_markup(None))
        return
    if data == "x":
        photo_pending.pop(chat_id, None)
        await _screen(query.answer("Cancelled"))
        await query.edit_message_text("Cancelled. Nothing was updated.")
        return
    if data == "ok":
        await _screen(query.answer("Updating PST..."))
        await _screen(query.edit_message_reply_markup(None))
        await _apply_photo_service(chat_id, query.message.reply_text)
        return
    if data.startswith("t:"):
        number = int(data[2:]) if data[2:].isdigit() else None
        if number in pending["selected"]:
            pending["selected"].discard(number)
        elif number in {job["JobNumber"] for job in pending["jobs"]}:
            pending["selected"].add(number)
        await _screen(query.answer())
        await query.edit_message_text(_photo_summary(pending), reply_markup=_photo_keyboard(pending))
        return
    await query.answer()


def _record_service(number, recipient, when):
    """Write one job to PST. True when the served person was added too, not just the comment."""
    servees = pst.get_servees(number)
    body, added_person = photo_service.service_update_body(number, recipient, when, recipient, servees)
    try:
        pst.update_job(body)
    except PstUncertainError:
        # PST went quiet after the update was sent. None of these jobs had a service comment
        # before, so if one is there now, it was saved.
        try:
            saved = photo_service.already_served(pst.get_comments(number))
        except PstApiError:
            saved = False
        if not saved:
            raise
    return added_person


async def _apply_photo_service(chat_id, reply):
    pending = photo_pending.pop(chat_id, None)
    if not pending or not pending["selected"]:
        await reply("No jobs selected. Nothing was updated.")
        return
    when = photo_service.pst_datetime(pending["served_at"])
    updated, unsure, failed, comment_only = [], [], [], []
    for job in pending["jobs"]:
        number = job["JobNumber"]
        if number not in pending["selected"]:
            continue
        try:
            added_person = await asyncio.to_thread(_record_service, number, pending["recipient"], when)
            updated.append(number)
            if not added_person:
                comment_only.append(number)
        except PstUncertainError:
            unsure.append(number)
        except PstApiError as exc:
            failed.append((number, str(exc)))
        except Exception:
            logger.exception("Unexpected error updating job %s", number)
            failed.append((number, "unexpected error"))
    lines = []
    if updated:
        first, last = photo_service.split_name(pending["recipient"])
        lines.append(f"Added \"{pending['recipient']}\" at {when} to: " + ", ".join(f"#{n}" for n in updated))
        with_person = [n for n in updated if n not in comment_only]
        if with_person:
            lines.append(f"Served person {first} {last} (Intake Specialist, CORPORATE - REGISTERED AGENT) "
                         "added on: " + ", ".join(f"#{n}" for n in with_person))
        if comment_only:
            lines.append("Comment only (job already has a served person, or no name): " + ", ".join(f"#{n}" for n in comment_only))
        lines.append("Close the job(s) and make the proof in WebPST when you're back at your computer.")
        # Website orders: show Served on the client's tracking page. Never undoes the PST update.
        try:
            results = await asyncio.to_thread(website_sync.report_served, updated, pending["served_at"], pending["recipient"], pending.get("location") or "C T Corporation System")
            lines.append(website_sync.summary(results))
        except website_sync.WebsiteSyncError as exc:
            lines.append(f"Website tracking not updated: {exc}. Set Served in ServeCT Orders if it's a website order.")
        except Exception:
            logger.exception("Website sync failed")
            lines.append("Website tracking not updated (unexpected error). Set Served in ServeCT Orders if it's a website order.")
    if updated or unsure:
        # Never undoes the PST update. A "not sure" job was served too, so it keeps its photo.
        try:
            await asyncio.to_thread(photo_outbox.save, pending["image"], updated + unsure, pending["served_at"])
            lines.append(photo_outbox.summary(updated + unsure))
        except Exception:
            logger.exception("Could not save the photo for the returns folder")
            lines.append("Photo NOT saved for the returns folder. Add it to the job folder(s) by hand.")
    if unsure:
        lines.append(_unsure_line(unsure))
    if failed:
        lines.append("FAILED (not updated): " + ", ".join(f"#{n} ({err})" for n, err in failed))
    await reply(_fit("\n".join(lines)) if lines else "Nothing was updated.")


async def on_error(update, context):
    """Without this, an unexpected error is only logged and Nick sees silence."""
    logger.error("Unhandled error: %s", type(context.error).__name__, exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_chat and _is_authorized(update):
            await context.bot.send_message(
                update.effective_chat.id,
                "Something went wrong on my side. Before sending it again, check the job in WebPST: "
                "I can't be sure what was saved.")
    except Exception:
        pass


def main():
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    app = Application.builder().token(token).build()
    app.add_error_handler(on_error)
    # New messages only. Editing an old message used to crash the bot's reply.
    new = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("start", start, new))
    app.add_handler(CommandHandler("names", names_command, new))
    app.add_handler(MessageHandler(new & (filters.PHOTO | filters.Document.IMAGE | filters.Document.FileExtension("heic")), handle_photo))
    app.add_handler(CallbackQueryHandler(handle_photo_button))
    app.add_handler(MessageHandler(new & filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("Bot starting, polling for messages...")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
