# Gather

Gather is a small, independent directory for public chat groups, channels,
communities, and bots. The public site is plain HTML/CSS/JavaScript; the API is
Python/FastAPI; listing, review, and report data live in one capped SQLite
database. Profile images are never downloaded or stored by Gather.

For approved listings, a bounded preview worker reads public metadata from
supported platform pages and stores only a validated remote image URL. The
visitor's browser loads that image directly from the platform's CDN; if a
platform does not expose a valid preview image, the card uses its platform icon.
Selecting a listing opens a detail page with a larger community image or
platform icon and a separate join button. Previews are refreshed daily.
Preview availability depends on each platform's public page; a preview is
omitted when metadata is absent, generic, expired, or hosted outside the
platform's approved image domains.

Listing cards show anonymous invite-open counts for the rolling seven-day
period and default to the most-opened links. Counts increment when a visitor
clicks Join on a listing detail page; they do not represent confirmed group
memberships. Only per-listing daily aggregates are stored, without visitor IP
addresses or raw click records.

Visitors can browse popular listings or filter new ones to today, this week, or
this month on the homepage and each platform directory. Calendar period
boundaries use UTC; period results are sorted newest first. Approved listings
can also be filtered by language. An automated checker
rechecks approved invite URLs daily using the same pinned-IP, no-redirect
platform checks used by moderators. A listing is flagged for review only after
two consecutive HTTP 404/410 responses; redirects, server errors, and network
failures do not count as proof that an invite is broken. Confirmed broken
listings are hidden from public directory results but retained for review; a
later successful check restores them. Listings that remain broken for 30 days
are permanently deleted only if a recent recheck still confirms consecutive
404/410 failures, along with their reports, audit records, and invite-open
counts. When Telegram moderation is configured, the checker notifies the
moderation chat.

The interface language selector defaults to the browser's preferred language
when it is supported. English, Hindi, Spanish, Brazilian Portuguese, and
Russian are translated; other languages fall back to English. Visitors can
choose a language manually or select Automatic to follow their browser
preference again. Community submissions and reviewer notes remain in their
original language.

## Run locally

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Put the generated value in `SESSION_SECRET`. Configure a Telegram bot before
accepting live submissions:

1. Create a bot with BotFather and put its token in `TELEGRAM_BOT_TOKEN`.
2. Add the bot to a private review group and set `TELEGRAM_REVIEW_CHAT_ID` to
   that group's chat ID.
3. Set `TELEGRAM_ADMIN_IDS` to the comma-separated numeric Telegram user IDs
   allowed to review links.
4. Set `PUBLIC_BASE_URL` to the public HTTPS address when deployed.

Keep `.env` private. The Telegram bot token is a credential; it is used only to
send review messages and poll authorized review actions. No platform API keys
are needed to recognize the supported public link formats.
If group privacy is enabled in BotFather, address commands explicitly, for
example `/score@YourBotUsername <listing-id> <score>` or
`/submit@YourBotUsername`, and reply to each submission prompt; the bot does
not need Telegram administrator privileges.

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8080 --workers 1
```

Use one worker: SQLite and the Telegram long-polling bot are designed for one
app process. The site is served at `/`; API health is `/healthz`. There is no
web admin panel: moderation happens in the configured Telegram review group.

## Search and legal pages

The site publishes eleven focused, informational discovery guides under
`/guides/`. They are intentionally omitted from visible site navigation and
guide-to-guide links; search crawlers can discover them through `/sitemap.xml`,
which is referenced from `/robots.txt`. The guides cover general chat groups and Telegram,
WhatsApp, Discord, Signal, study, language-exchange, gaming, local, and
adult-community discovery. Adult-related pages are informational safety
guides: Gather does not host videos or provide direct adult video-file links.

The public `/privacy` and `/terms` pages describe the directory's data
handling, adult-access cookie, third-party links, and basic use rules. Set
`PUBLIC_BASE_URL` to the canonical public HTTPS origin in production so
sitemap, canonical URLs, and Open Graph share-card image point to the deployed
site. Homepage and platform links use a branded 1200×630 image for social
previews. Messaging apps may cache old link previews after deployment, so a
fresh message or the platform's preview debugger may be needed to refresh it.
Sitemap presence helps crawlers find pages but does not guarantee indexing or
ranking.

## What reviewers can do in Telegram

Descriptions are optional in both the public submission form and the admin
`/submit` flow; admins can reply `skip`. If provided, a description may be up
to 280 characters.

Every submitted listing stays private until reviewed. The bot message includes
the submitted title, optional description, selected platform/category/language,
public URL, and review controls. Authorized admins can:

- Run a constrained reachability check. It requests only an allowlisted
  platform domain, resolves and connects only to public IP addresses, preserves
  the platform hostname for TLS verification, follows no redirects, reads at
  most 8 KiB of response headers, and has a short timeout. It does not read
  response bodies, fetch arbitrary URLs, download files, or decide whether a
  community's content is safe.
- Mark review checks for link access, title/description, category/language,
  adult labeling, and obvious spam/scams.
- Select a quick score or set any score from 0–100 with
  `/score <listing-id> <score>`. Add a short public note with
  `/note <listing-id> <note>`.
- Add a listing with `/submit` by replying to each guided prompt. The bot uses
  the same platform-link and submission validation as the website, skips only
  the public per-IP rate limit for configured admins, and creates a pending
  listing that remains private until approved. Use `/cancel` to discard a
  draft; drafts expire after 15 minutes.
- Approve or reject a suggestion, mark an approved listing admin-verified
  after all checks are complete, or respond to a public report.
- Check the local database quota with `/storage`.

“Admin-verified” and the score are editorial labels, not a security
certification, safety guarantee, or endorsement by a chat platform. Public
listings show completed review checks and the current score.

## Supported links

Links must use HTTPS and an exact supported public platform host. The server
normalizes and validates the URL structure before storing it. Current formats:

- Telegram: `t.me` / `telegram.me` public usernames, `+` invites,
  `joinchat` invites, and public `s/` pages.
- WhatsApp: `chat.whatsapp.com` invites, `whatsapp.com/channel` pages, and
  `wa.me` links.
- Discord: `discord.gg` invites and `discord.com/invite` links.
- Signal: `signal.group` and `signal.me` invite links.

Platform formats change over time; unsupported or expired links can still be
reported for a manual decision. A successful format or HTTP check is not proof
of the content or identity behind a link.

## Categories and adult listings

The directory supports Technology, Education, Entertainment, Gaming, News,
Business, Jobs & careers, Money & finance, Health & wellness, Hobbies,
Lifestyle, Travel, Local communities, Language learning, Family & parenting,
Peer support, Bots & tools, Adult (18+), and Other. Admins can correct a
category in Telegram.

Adult listings are clearly labeled and remain hidden until a visitor confirms
they are 18 or older in the age prompt. After confirmation, adult
listings appear alongside other results in Everything; the Adult (18+) category
can still be used to filter them. Choosing to continue without adult listings
keeps them hidden. The confirmation is a signed, HTTP-only cookie that expires
after 30 days. Every adult listing still goes through the same human review. No
explicit thumbnails or profile images are collected.

## Storage and server limits

`DATABASE_MAX_BYTES` defaults to 500 MiB and cannot be configured above that
limit. SQLite applies a page cap, the app reserves space for WAL files, and
submission/report writes fail explicitly near the cap instead of deleting
listings. Audit records are bounded to 5,000 rows and 30 days; resolved reports
are also pruned after 30 days. Invite-open counts are daily aggregates, pruned
outside the rolling seven-day window; no visitor IPs, raw click logs, or images
are stored.

The 500 MiB SQLite limit is for the database, not all server storage. Keep
backups, logs, the virtual environment, and deployment files inside the
remaining disk budget; keep backups off-server when possible. The app bounds
request bodies, search page sizes, per-IP submission/report requests, link
check time, and link check response bytes for a small server.

## Ads

Adsterra's Social Bar loads on directory, platform, and listing detail pages.
The Popunder script is injected only after a visitor clicks Join and is limited
to once per four hours per browser using `localStorage`.

The supplied Adsterra native banner appears once at a random break after the
fourth through eighth listing on the homepage and platform directories; it
never replaces a listing and has a Sponsored label. The Smartlink is a
separate, clearly labeled offer beside Join on non-adult community detail
pages and at the end of non-adult guide pages. It opens only after a visitor
clicks it; the community's Join link always opens its real invite. The
Smartlink is not shown for adult communities or on adult-safety guides.

Ad providers may use cookies or similar technologies under their own privacy
policies. Check ad-category and consent requirements for the regions where the
site is available; the directory age prompt is not an advertising-consent tool.

## Tests

```bash
pytest -q
```
# link-radar
