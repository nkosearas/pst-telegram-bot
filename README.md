# PST Telegram Bot

Text a Telegram bot from your phone after serving papers, and it updates the matching
job(s) in WebPST (via the PST Customer API) with a comment — after you confirm.

This is a live-environment integration (real PST data, real billing per job touched),
so v1 is deliberately conservative:
- It matches jobs to your own Server Serial Number that are still open
  ("UnfinishedJobs"), using the **Party to be Served street address** (not the firm
  name) — see "Locations" below for why.
- If the number of matched jobs doesn't equal the count you texted, it updates nothing
  and shows you what it found instead, so you can double check.
- It always asks for a YES/NO confirmation before writing anything to PST.
- It only adds a Comment to each job (visible to your office in WebPST) — it does not
  change the job's formal "done"/served status. Once you trust the matching, that can
  be added as a next step.

## Photo + name (C T Corporation)

After serving at C T Corporation, send the bot **the photo you took at the office**
with the **name and title of the person served as the caption**:

```
JANE DOE, INTAKE SPECIALIST
```

- **Time of service** = when the photo was taken (from the photo's metadata).
  Telegram strips that metadata from normal photos, so send it **as a File**
  (paperclip → File → pick the photo). If you send a normal photo, the bot uses the
  time you sent it and says so. iPhone HEIC files work.
- **Jobs**: after the name, the bot asks which jobs get it and lists your open
  (unfinished) C T Corporation System jobs by job number, **all selected**. Tap a job
  to unselect it (tap again to put it back), then tap **Submit**. **Cancel** (or `no`)
  writes nothing.
- **How it knows a job is at C T Corporation**: it asks PST for your unfinished jobs
  whose **Party to be Served address line 1** is "C T Corporation System" (PST
  matches the start of the line), and also tries "CT Corporation System" in case a
  job was typed without the space. It leaves out jobs that already have a service
  comment (served before, not closed yet) and jobs PST received after the photo was
  taken, and lists those separately as "Not included" or "Not ticked".
- **Glendale only**: C T Corporation offices in other states have the same name in PST,
  so a job whose Party to be Served city isn't Glendale is shown but **not ticked**.
- **Only the newest message's buttons work.** A new photo replaces one that wasn't
  submitted, and anything not submitted within two hours is forgotten.
- **"NOT SURE"** in the reply means PST stopped answering after the update was sent. The
  bot looks for the saved comment first; if it still can't tell, check the job in WebPST.
- **What it writes** is the comment exactly as you'd type it in WebPST: the
  name and title as the comment text, the service time as the comment time, marked
  with all seven comment boxes checked. It also adds the person served and sets the Party
  to be Served to Ignore, like a hand-made entry in WebPST. It doesn't close the job;
  close it and make the proof of service in WebPST later.
- No caption? The bot shows the C T intake staff as buttons (`ct_agents.json`, kept only
  on the Pi because it holds real names). You can always type a name instead.
- Website orders: the bot then tells servect.net, and the client's tracking page shows
  Served (`website_sync.py`).

- The photo itself is then filed in each job's folder on the computer: see below.

Tests: `python -m unittest discover -s tests -v` (offline; fakes for Telegram and PST).

## The photo goes in the job's folder

After Submit, the photo is added to the folder of every job that was updated, on Nick's
Windows computer:

```
Desktop\returns\2026\2026000634\2026000634-served-2026-12-28-1229.jpg
```

- A missing job (or year) folder is made. Files already there are never changed. The year
  is the first four digits of the job number; the date in the name is the time of service.
- The photo is the original file as sent, so a photo sent as a File keeps its own date
  inside. A HEIC photo stays HEIC.
- **How it gets there:** the bot saves the photo and its job numbers on the Pi in
  `served_photos/` (`photo_outbox.py`). Every 10 minutes the computer collects what is
  waiting over SSH (`collect_photos.py`), checks each copy, and removes it from the Pi.
- **Computer off?** Photos wait on the Pi. If one has waited more than a day, the bot
  says so in its next reply.
- Jobs PST refused get no photo. "NOT SURE" jobs do. The older text format has no photo.

Setting up the computer (once): it needs this repo with its `.venv`, and `ssh pi` working
with a key (`Host pi` in `~/.ssh/config`), using the ssh that comes with Git for Windows. Then:

```
powershell -ExecutionPolicy Bypass -File deploy\install-photo-pickup.ps1
```

That makes the Windows scheduled task "ServeCT served photos". What it filed, and any
problem, is in `collect_photos.log` in this folder. To run it by hand:
`python collect_photos.py`.

## Text format (older, still works)

```
served <count> at <firm>, <city> at <time> to <recipient name>, <recipient title>
```

Example:

```
served 10 at CT Corporation, Glendale at 12:00 PM to John Doe, Intake Specialist
```

Reply `yes` to confirm the update, or `no` to cancel.

## Locations

Places like CT Corporation are registered agents — the *defendant name on each job
differs*, but you always physically serve papers at the same office address. So
matching by firm name doesn't work; the bot instead looks up the location name you
type (e.g. "CT Corporation") in `locations.json` to get the real street address, then
searches PST jobs by that address (`ServeeAddress1`) instead.

`locations.json` looks like:

```json
{
  "ct corporation": "C T Corporation System"
}
```

To add a location:
1. Open a real, existing job in WebPST for that address.
2. Copy the exact **Party to be Served** street address as PST has it stored.
3. Add an entry to `locations.json`: the lowercase name you'll type in messages, mapped
   to that address.

If you text a location name that isn't in `locations.json` yet, the bot will tell you
instead of guessing.

## Setup

1. **Install Python 3.10+** if you don't have it.
2. Install dependencies:
   ```
   pip install -r requirements.txt
   ```
3. **Create a Telegram bot:**
   - Message [@BotFather](https://t.me/BotFather) on Telegram, send `/newbot`, follow
     the prompts. It gives you a bot token — save it.
4. **Get your Telegram numeric user ID:**
   - Message [@userinfobot](https://t.me/userinfobot) — it replies with your ID.
   - This restricts the bot so only you can use it.
5. **Find your PST Server Serial Number:**
   - In WebPST, look up your own Server/Entity record — the serial number is shown
     there. (If you can't find it, DBS support can confirm it.)
6. Copy `.env.example` to `.env` and fill in all values:
   - `TELEGRAM_BOT_TOKEN` — from BotFather
   - `TELEGRAM_ALLOWED_USER_ID` — from userinfobot
   - `PST_API_USERNAME` / `PST_API_PASSWORD` / `PST_DBS_CODE` — from DBS
   - `PST_SERVER_SERIAL_NUMBER` — your own server record's serial number
7. Run it:
   ```
   python bot.py
   ```
   Leave this running (in a terminal window, or set up as a scheduled task) while
   you're out serving papers — the bot only works while this process is running on
   this machine.
8. Open your bot in Telegram and send `/start`, then try a real message.

## Deploying on a Raspberry Pi (recommended for real use)

Running this on your PC only works while your PC happens to be on. A Raspberry Pi
left running at home/office is a better fit — it stays reachable, and `systemd` can
keep the bot alive automatically (restarting it on crash or reboot).

1. SSH into the Pi, then clone the repo:
   ```
   git clone https://github.com/nkosearas/pst-telegram-bot.git
   cd pst-telegram-bot
   ```
2. Create a virtual environment and install dependencies (Raspberry Pi OS blocks
   installing packages system-wide by default, so a venv is required):
   ```
   python3 -m venv venv
   source venv/bin/activate
   pip install -r requirements.txt
   ```
3. Create `.env` on the Pi (copy `.env.example`, fill in real values), then run
   `chmod 600 .env` so only your account can read it. It is git-ignored: never commit it.
4. Install the systemd service:
   ```
   sudo cp deploy/pst-telegram-bot.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now pst-telegram-bot
   ```
   The service file assumes the repo lives at `/home/nkosearas/pst-telegram-bot` and runs
   as user `nkosearas` — edit `deploy/pst-telegram-bot.service` first if your username or path
   differs, then re-copy it and run `sudo systemctl daemon-reload`.
5. Check it's running / view logs:
   ```
   sudo systemctl status pst-telegram-bot
   journalctl -u pst-telegram-bot -f
   ```
6. After pulling code updates (`git pull`), restart the service:
   ```
   sudo systemctl restart pst-telegram-bot
   ```

## Cost note

Per DBS's pricing, each job is billed once per month it's touched by the API
(currently $20/mo covers your first 200 jobs, then $0.10/job after that) — repeated
comments/updates to the same job in the same month don't add extra cost.

## Known limitations / ideas for later

- Only handles "served" messages — no support yet for attempts, non-serves, or
  address corrections.
- Firm/city matching is a simple text search against PST fields — unusual spacing or
  abbreviations in `firm`/`city` could cause a mismatch (the bot will tell you if the
  count doesn't line up rather than guessing).
- Jobs aren't closed for you; close them in WebPST.
- Jobs for National Registered Agents, Inc. are served at the same Glendale office but
  have a different name in PST, so the photo flow doesn't list them.
- A photo waiting for Submit is kept in memory only: after a restart, send it again.
- If the Pi or its internet is down, messages wait at Telegram and are handled when it's
  back.
