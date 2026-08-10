# London Flat Hunt Bot

Daily scan of Rightmove for new 1-bed furnished flats in SE16 / SE8 / SE1 under
£1,500 pcm. Each new listing's description is sent to Claude Haiku for
extraction (rent, deposit, nearest station, dishwasher/shower/ground floor/
double glazing) and a 1–10 grade, then you get an emailed digest sorted by
grade. Runs on GitHub Actions, no server needed.

## How it works

1. `flat_hunt.py` resolves SE16/SE8/SE1 to Rightmove location IDs, pulls the
   newest matching listings, skips anything already seen (tracked in
   `seen_listings.json`), fetches the full description for anything new, and
   sends it to `claude-haiku-4-5-20251001` for structured extraction.
2. A GitHub Actions workflow runs it daily and emails you the result via
   Gmail SMTP.
3. `seen_listings.json` gets committed back to the repo after each run so
   dedup persists across days.

## Setup

### 1. Create the repo
Push this folder to a **private** GitHub repo (it'll contain your email in
Actions logs, so keep it private).

```bash
cd flat-hunt-bot
git init
git add .
git commit -m "Initial commit"
gh repo create flat-hunt-bot --private --source=. --push
# or create the repo on github.com and `git push` manually
```

### 2. Get an Anthropic API key
[console.anthropic.com](https://console.anthropic.com) → Settings → API Keys
→ Create Key. This is separate from your claude.ai login — it bills per
token, and with Haiku this search costs a fraction of a penny per run.

### 3. Get a Gmail App Password
Regular Gmail passwords don't work for SMTP. You need an **App Password**:
1. Turn on 2-Step Verification on your Google account if it isn't already.
2. Go to [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
3. Create one for "Mail" — copy the 16-character password.

### 4. Add GitHub secrets
In your repo: **Settings → Secrets and variables → Actions → New repository
secret**. Add:

| Secret | Value |
|---|---|
| `ANTHROPIC_API_KEY` | your Anthropic API key |
| `GMAIL_USER` | the Gmail address you'll send *from* |
| `GMAIL_APP_PASSWORD` | the 16-char app password from step 3 |
| `DIGEST_TO_EMAIL` | where the digest should land (can be the same address) |

### 5. Test locally in debug mode first
Before trusting the schedule, run it once yourself to check Rightmove's
current page structure still matches what the script expects:

```bash
pip install -r requirements.txt
export ANTHROPIC_API_KEY=sk-...   # not needed for --debug but harmless to set
python flat_hunt.py --debug
```

This resolves the three areas, fetches search results, and prints what it
found — no email sent, no state saved. If it prints 0 results for every
area, Rightmove has likely changed its page structure (see the note at the
top of `flat_hunt.py` — `search_rightmove()` and `resolve_location_identifier()`
are the two functions most likely to need a small fix).

### 6. Turn it on
Once a debug run looks right, either wait for the schedule (~07:30 London
time) or trigger it manually: repo → **Actions** tab → "Daily Flat Hunt" →
**Run workflow**.

## Notes and known limitations

- **Rightmove only.** Zoopla and OnTheMarket have stronger bot protection
  (JS-rendered pages, Cloudflare) that would need a headless browser to get
  past reliably — not worth the added fragility for a personal script. Easy
  to add later if you want.
- **Undocumented endpoints.** This reads JSON Rightmove embeds in its own
  pages for its own frontend — there's no public API. It can break without
  warning if Rightmove changes their markup. That's the trade-off for "free
  and self-hosted" vs. a paid scraping API (Scrapfly, Apify, ScrapingBee)
  that maintains this for you.
- **Feature detection (dishwasher, shower, ground floor, double glazing)**
  comes from whatever the listing description says. If an agent doesn't
  mention it, the field comes back `null` — not a false negative.
- **Cron drift around DST changeover.** The two schedule entries approximate
  07:30 London time year-round but can be off by up to an hour for a few
  days around the March/October clock change, and may double-fire once on
  the changeover week itself (harmless — the second run just finds nothing
  new).
- **Cost.** Haiku extraction on a handful of new listings a day is well
  under $0.01/day. Anthropic console shows exact usage.
