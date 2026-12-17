import html
import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed

from curl_cffi import requests as curl_requests
from telebot import types

from discoger import scrap


# ponytail: Cloudflare flips which curl_cffi profile it challenges (chrome 403
# on /sell/list, then firefox 403 everywhere, then safari from the server IP
# in 2026-10). A Cloudflare 403 block moves to the next profile.
PROFILES = ["chrome", "safari"]


def new_session(profile):
    return curl_requests.Session(impersonate=profile)


NEW_SELL_TEXT = (
    "%s"
    "**New release for:**\n"
    "%s - %s\n"
    "Price: %s\n"
    "Recommended price: %s\n"
    "Media: %s\n"
    "Sleeve: %s\n"
    "Shipping from: %s\n"
    "%s"
)


DISCOGS_URL = "https://www.discogs.com"
# a listing this far under the suggested price for its condition is flagged
DEAL_RATIO = 0.8
PAUSE_DAYS = 7
# listings detailed in one grouped alert, the rest is a link to the sell page
MAX_GROUPED = 5
# albums per page of the monthly report: at MAX_GROUPED pressings each, a page
# stays under Telegram's 4096 characters
EDITIONS_PAGE = 5
# Telegram refuses longer photo captions
CAPTION_LIMIT = 1024


def alert_buttons(release_id, url):
    markup = types.InlineKeyboardMarkup()
    markup.row(types.InlineKeyboardButton("Open on Discogs", url=url))
    markup.row(
        types.InlineKeyboardButton("Pause %s days" % PAUSE_DAYS, callback_data="pause:%s" % release_id),
        types.InlineKeyboardButton("Unfollow", callback_data="unfollow:%s" % release_id),
    )
    return markup


def editions_page(report, page, followed=()):
    """(text, buttons) of one page of a monthly report of new pressings. Each
    pressing has a checkbox, ticked when its release id is in followed: a link
    that sends "/start f<release id>" to the bot, as buttons only go under a message."""
    albums = report["albums"]
    if not albums:
        return report["title"] + "\n\nNothing new for the releases you follow", None
    pages = -(-len(albums) // EDITIONS_PAGE)
    page = min(max(page, 0), pages - 1)
    blocks = [report["title"]]
    for album in albums[page * EDITIONS_PAGE:(page + 1) * EDITIONS_PAGE]:
        lines = ["<b>%s</b>" % html.escape("%s - %s" % (album["artist"], album["title"]))]
        for version in album["versions"]:
            lines.append('<a href="https://t.me/%s?start=f%s">%s</a> · <a href="%s/release/%s">%s</a>' % (
                report["bot"], version["id"], "☑ Following" if version["id"] in followed else "☐ Follow",
                DISCOGS_URL, version["id"], html.escape(version["label"])))
        if album["more"]:
            lines.append('<a href="%s/master/%s">…and %s more</a>' % (DISCOGS_URL, album["master_id"], album["more"]))
        blocks.append("\n".join(lines))
    blocks.append("Tap Follow to get the alerts of a pressing")
    if pages == 1:
        return "\n\n".join(blocks), None

    nav = [("%s/%s" % (page + 1, pages), page)]
    if page > 0:
        nav.insert(0, ("‹ Prev", page - 1))
    if page < pages - 1:
        nav.append(("Next ›", page + 1))
    markup = types.InlineKeyboardMarkup()
    markup.row(*[types.InlineKeyboardButton(label, callback_data="editions:%s:%s" % (report["month"], target))
                 for label, target in nav])
    return "\n\n".join(blocks), markup


def format_price(ref):
    return "%s %s" % (round(ref["value"], 2), ref["currency"]) if ref and ref.get("value") else "Unknown"


def deal_percent(sale, ref):
    """How far under the suggested price the listing is, in %, or None when
    it is not a deal (or cannot be compared)."""
    try:
        currency, value = sale["price"].split(" ", 1)
        value = float(value)
    except (ValueError, KeyError):
        return None
    # API suggestions come in the token owner's currency: compare like with like
    if not ref or not ref.get("value") or ref.get("currency") != currency:
        return None
    if value > ref["value"] * DEAL_RATIO:
        return None
    return round((1 - value / ref["value"]) * 100)


def deal_line(sale, ref):
    percent = deal_percent(sale, ref)
    return "🔥 Good deal: %d%% under the suggested price\n" % percent if percent is not None else ""


def short_condition(text):
    """"Very Good Plus (VG+)" -> "VG+"."""
    match = re.search(r"\(([^)]+)\)", text or "")
    return match.group(1) if match else text


MARKET_TEXT = (
    "**New listing for:**\n"
    "%s - %s\n"
    "%s for sale, from %s %s\n"
    "(details unavailable: Discogs website blocked, they will follow)\n"
    "%s"
)


class Checker:
    """Runs the sale checks over the user databases.

    notify(chat_id, text, **kwargs) must return True when sent, False when
    the user blocked the bot, None when the send failed (same contract as
    utils.send_msg).
    """

    def __init__(self, d, dbs, notify, disable_unofficial=True, admin_chat_id=None,
                 discogs_url=DISCOGS_URL, pause=2.5, workers=1, cooldown=3600,
                 rate_cooldown=600, bot_username=None):
        self.d = d
        self.dbs = dbs
        self.notify = notify
        self.disable_unofficial = disable_unofficial
        self.admin_chat_id = admin_chat_id
        self.bot_username = bot_username
        self.discogs_url = discogs_url
        # ponytail: per-worker pacing before each request (stats call and scrape). Discogs allows 25
        # unauthenticated requests/min (moving 60s window); 2.5s + request
        # time stays under it. 1s got 429s after ~10 requests. 0 in tests
        self.pause = pause
        # ponytail: pool threads live for the bot's lifetime, so the per-thread
        # sessions below stay long-lived too (renewed only after CF failures)
        self.pool = ThreadPoolExecutor(max_workers=workers)
        # 403s on two releases in a row pause every scrape for `cooldown`
        # seconds: hammering a blocked IP only extends the block. A 429 is about
        # pace, not a block, so it pauses for the shorter `rate_cooldown`
        self.cooldown = cooldown
        self.rate_cooldown = rate_cooldown
        self.blocked_until = 0
        self._local = threading.local()
        self._session_epoch = 0
        # for /status and /stats: lost on restart, which is fine for both
        self.last_checked = {}
        self.history = deque()  # (time, stats, alerts sent), last 24h
        self.alerts_sent = 0

    def _get_session(self):
        """One long-lived session per pool thread, recreated when the epoch bumps."""
        if getattr(self._local, "epoch", -1) != self._session_epoch:
            self._local.http = new_session(PROFILES[self._session_epoch % len(PROFILES)])
            self._local.epoch = self._session_epoch
        return self._local.http

    def renew_sessions(self):
        self._session_epoch += 1

    def process_releases(self, chat_id, release_list):
        """Check all releases sequentially, notify on new listings.

        Returns (updates: dict {release_id: {field: value}}, bot_blocked: bool, stats: dict).
        bot_blocked is True if a send attempt revealed the user blocked the bot;
        in that case the caller should delete the user's DB.
        """
        updates = {}
        bot_blocked = False
        stats = {"checked": 0, "errors": 0, "cf_errors": 0}
        # True when the previous scrape got a 403: a lone 403 is one page
        # (the next release passes seconds later), two in a row is the site
        last_403 = [False]

        def check_one(item):
            """API stats always (even while blocked), website scrape when allowed.
            sales is None when the scrape did not run or failed."""
            time.sleep(self.pause)
            type_sell = item.get("type") or "release"
            market = scrap.get_stats(self.d, item["release_id"], type_sell)
            # masters are always scraped: their API count is not trusted to skip
            if type_sell == "release" and market and market["num_for_sale"] == 0:
                return market, [], None
            # the single worker starts the next item before the main thread can
            # react: re-check here so nothing is scraped after a block
            if self.blocked():
                return market, None, None
            # pace the scrape too: one pause per item let the stats call + scrape
            # reach ~30 requests/min, and the site answered 429 after ~2 min
            time.sleep(self.pause)
            try:
                sales = scrap.check_sales(
                    self._get_session(), self.discogs_url, self.disable_unofficial,
                    item["release_id"], type_sell,
                )
            except Exception as e:
                # block from the worker, before it picks up the next item
                if getattr(e, "cloudflare", False) and not self.blocked():
                    if e.rate_limited or last_403[0]:
                        self.block(e.rate_limited, "release %s: %s" % (item["release_id"], e))
                    else:
                        last_403[0] = True
                        logging.warning(
                            "Cloudflare 403 on release %s only (%s), API fallback until next cycle"
                            % (item["release_id"], e)
                        )
                return market, None, e
            last_403[0] = False
            return market, sales, None

        # ponytail: scraping runs in the pool, notifications and DB decisions
        # stay in this thread (as_completed loop is sequential)
        futures = {self.pool.submit(check_one, item): item for item in release_list}
        for future in as_completed(futures):
            if bot_blocked:
                continue
            item = futures[future]
            market, sales, error = future.result()
            if error:
                stats["errors"] += 1
                if getattr(error, "cloudflare", False):
                    # already logged by the worker (lone 403 or block)
                    stats["cf_errors"] += 1
                else:
                    logging.error("Error checking release %s: %s" % (item["release_id"], error))
            if sales is not None or error:
                stats["checked"] += 1

            update = {}
            if sales is not None:
                sent = self._notify_sales(chat_id, item, sales, update)
                if market and sent is not False:
                    update["market"] = market
            else:
                sent = self._notify_market(chat_id, item, market, update)
            if sent is False:
                bot_blocked = True
                for f in futures:
                    f.cancel()
            elif update:
                updates[item["release_id"]] = update

        return updates, bot_blocked, stats

    def _notify_sales(self, chat_id, item, sales, update):
        """Alert the listings newer than last_sell: the usual detailed message
        for one, a single grouped message for several. last_sell only moves
        once the alert is sent, so a failed send is retried.
        Returns False if the user blocked the bot."""
        last = item.get("last_sell") or {}
        # paused items are not checked, so a paused_until still set has expired
        resumed = bool(item.get("paused_until"))
        if resumed:
            update["paused_until"] = 0
        if last.get("id") and not resumed:
            new = [sale for sale in sales if int(sale["id"]) > int(last["id"])]
        else:
            # first check of this release, or back from a pause: only the
            # newest, not a 25-alert flood
            new = sales[:1]
        if not sales:
            logging.info("Nothing available for %s - %s" % (item["artist"], item["title"]))
            return True
        if not new:
            logging.info("No new item for %s - %s" % (item["artist"], item["title"]))
            return True
        # a master id is not a release id: no suggestion for masters
        suggestions = {} if item.get("type") == "master" else scrap.get_price_suggestions(self.d, item["release_id"])
        if len(new) == 1:
            sale = new[0]
            logging.info("New item %s for %s - %s" % (sale["id"], item["artist"], item["title"]))
            ref = suggestions.get(sale["media_condition"])
            text = NEW_SELL_TEXT % (
                deal_line(sale, ref),
                item["artist"],
                item["title"],
                sale["price"],
                format_price(ref or suggestions.get("Mint (M)")),
                sale["media_condition"],
                sale["sleeve_condition"],
                sale["shipping_from"],
                sale["url"],
            )
            url = sale["url"]
        else:
            logging.info("%s new items for %s - %s" % (len(new), item["artist"], item["title"]))
            text = self._grouped_text(item, new, suggestions)
            url = self._sell_url(item)
        sent = self._send_alert(chat_id, item, text, url)
        if not sent:
            return sent
        update["last_sell"] = new[0]
        return True

    def _grouped_text(self, item, new, suggestions):
        """One message for several new listings, newest first."""
        lines = ["**%s new listings for:**" % len(new), "%s - %s" % (item["artist"], item["title"])]
        for sale in new[:MAX_GROUPED]:
            ref = suggestions.get(sale["media_condition"])
            percent = deal_percent(sale, ref)
            lines.append("")
            lines.append("• %s%s%s · %s / %s · %s" % (
                sale["price"],
                " (suggested %s)" % format_price(ref) if ref else "",
                " 🔥 -%d%%" % percent if percent is not None else "",
                short_condition(sale["media_condition"]),
                short_condition(sale["sleeve_condition"]),
                sale["shipping_from"],
            ))
            lines.append(sale["url"])
        if len(new) > MAX_GROUPED:
            lines.append("")
            lines.append("…and %s more: %s" % (len(new) - MAX_GROUPED, self._sell_url(item)))
        return "\n".join(lines)

    def _notify_market(self, chat_id, item, market, update):
        """Website unavailable: alert from the API numbers when a listing was
        added or the lowest price dropped. last_sell is left alone, so the
        detailed alert follows once scraping works again."""
        if not market or market["lowest_price"] is None:
            return True
        known = item.get("market")
        if not known:
            # first numbers for this release (or upgrade): baseline, no alert
            update["market"] = market
            return True
        more = market["num_for_sale"] > known["num_for_sale"]
        # ponytail: converted prices move with exchange rates, 2% keeps rate
        # noise from looking like a new cheaper listing
        cheaper = (
            market["lowest_price"] is not None
            and known.get("lowest_price") is not None
            and market["lowest_price"] < known["lowest_price"] * 0.98
        )
        if not (more or cheaper):
            update["market"] = market
            return True
        logging.info("New item (API) for %s - %s" % (item["artist"], item["title"]))
        text = MARKET_TEXT % (
            item["artist"],
            item["title"],
            market["num_for_sale"],
            market["lowest_price"],
            market["currency"],
            self._sell_url(item),
        )
        sent = self._send_alert(chat_id, item, text, self._sell_url(item))
        if sent:
            update["market"] = market
        return sent

    def _send_alert(self, chat_id, item, text, url):
        # a caption too long for Telegram goes out as a plain message
        photo = item.get("image") if len(text) <= CAPTION_LIMIT else None
        sent = self.notify(chat_id, text, photo=photo or None,
                           disable_web_page_preview=not photo,
                           reply_markup=alert_buttons(item["release_id"], url))
        if sent:
            self.alerts_sent += 1
        return sent

    def _sell_url(self, item):
        if (item.get("type") or "release") == "master":
            return "%s/sell/list?sort=listed%%2Cdesc&master_id=%s&format=Vinyl" % (self.discogs_url, item["release_id"])
        return "%s/sell/release/%s?sort=listed%%2Cdesc" % (self.discogs_url, item["release_id"])

    def blocked(self):
        return time.time() < self.blocked_until

    def block(self, rate_limited, detail):
        cooldown = self.rate_cooldown if rate_limited else self.cooldown
        self.blocked_until = time.time() + cooldown
        # a 429 is about pace, not fingerprint: keep the profile that passed
        if not rate_limited:
            self.renew_sessions()
        logging.error(
            "%s on %s, pausing all checks for %s min (profile: %s)"
            % ("Rate limited (429)" if rate_limited else "Cloudflare block (403)", detail,
               cooldown // 60, PROFILES[self._session_epoch % len(PROFILES)])
        )

    def check_user(self, chat_id):
        # ponytail: runs during a block too: the API numbers keep flowing,
        # only the website scrape is skipped
        if self.blocked():
            logging.info("Website paused after a block, API-only check for user %s" % chat_id)
        else:
            logging.info("Check user list %s" % chat_id)

        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            release_list = list(db.get("release_list") or [])
            stored_chat_id = db.get("chat_id") or chat_id

        if not release_list:
            return {"checked": 0, "errors": 0, "cf_errors": 0}

        image_updates = {}
        for item in release_list:
            if not item.get("image"):
                image = scrap.fetch_image(self.d, item["release_id"])
                if image:
                    item["image"] = image
                    image_updates[item["release_id"]] = image
                    logging.info("Fetched missing image for release %s" % item["release_id"])

        if image_updates:
            with self.dbs.lock(chat_id):
                db = self.dbs.open(chat_id)
                for i, item in enumerate(db["release_list"]):
                    if item["release_id"] in image_updates:
                        db["release_list"][i]["image"] = image_updates[item["release_id"]]
                db.save()

        now = time.time()
        active = [item for item in release_list if (item.get("paused_until") or 0) <= now]
        alerts_before = self.alerts_sent
        updates, bot_blocked, stats = self.process_releases(stored_chat_id, active)
        self.last_checked[str(chat_id)] = time.time()
        self._record(stats, self.alerts_sent - alerts_before)

        if bot_blocked:
            self.dbs.delete(chat_id)
            logging.info("User %s blocked the bot, removed from database" % chat_id)
        elif updates:
            with self.dbs.lock(chat_id):
                db = self.dbs.open(chat_id)
                for i, item in enumerate(db["release_list"]):
                    if item["release_id"] in updates:
                        db["release_list"][i].update(updates[item["release_id"]])
                db.save()

        return stats

    def editions_cycle(self):
        """Monthly report of new vinyl pressings, for the users who did not get
        this month's yet."""
        month = time.strftime("%Y-%m")
        for chat_id in self.dbs.chat_ids():
            try:
                self.report_editions(chat_id, month)
            except Exception:
                logging.exception("New pressings report failed for user %s" % chat_id)

    def report_editions(self, chat_id, month):
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            release_list = list(db.get("release_list") or [])
            stored_chat_id = db.get("chat_id") or chat_id
            if not db.get("editions_enabled") or not release_list \
                    or (db.get("editions_report") or {}).get("month") == month:
                return

        updates, masters, failed = {}, {}, 0
        for item in release_list:
            master_id = item["release_id"] if item.get("type") == "master" else item.get("master_id")
            if master_id is None:
                time.sleep(self.pause)
                master_id = scrap.get_master_id(self.d, item["release_id"])
                if master_id is None:
                    failed += 1
                    continue
                updates[item["release_id"]] = {"master_id": master_id}
            if master_id:
                # several pressings of the same album are reported once
                masters.setdefault(str(master_id), []).append(item)

        followed = {str(item["release_id"]) for item in release_list if item.get("type") != "master"}
        albums = []
        for master_id, items in masters.items():
            time.sleep(self.pause)
            versions = scrap.get_vinyl_versions(self.d, master_id)
            if versions is None:
                failed += 1
                continue
            # Discogs ids only go up: anything above the last one seen was added since
            last = max(item.get("last_version") or 0 for item in items)
            new = [v for v in versions if v["id"] > last and self._is_new_pressing(v, followed)]
            newest = max([last] + [v["id"] for v in versions])
            if new:
                albums.append(self._editions_album(items[0], master_id, new, newest))
            for item in items:
                updates.setdefault(item["release_id"], {})["last_version"] = newest

        if failed and not masters or masters and failed >= len(masters):
            logging.error("New pressings report for user %s: Discogs API unavailable, retry tomorrow" % chat_id)
            return

        report = {"month": month, "title": "📀 New vinyl pressings, %s" % month, "albums": albums,
                  "bot": self.bot_username, "page": 0}
        text, markup = editions_page(report, 0)
        sent = self.notify(stored_chat_id, text, parse_mode="HTML", disable_web_page_preview=True,
                           reply_markup=markup)
        if sent is False:
            self.dbs.delete(chat_id)
            logging.info("User %s blocked the bot, removed from database" % chat_id)
            return
        if not sent:
            # nothing saved: the report is retried tomorrow
            return

        # to tick the checkboxes of this message later
        report["message_id"] = getattr(sent, "message_id", None)
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            # the list may have changed during the API calls
            for item in db["release_list"]:
                item.update(updates.get(item["release_id"], {}))
            # kept for the page buttons
            db["editions_report"] = report
            db.save()

    def _is_new_pressing(self, version, followed):
        """Old pressings get added to Discogs every day: keep those released
        this year or last year."""
        released = str(version.get("released") or "")[:4]
        if not released.isdigit() or int(released) < time.localtime().tm_year - 1:
            return False
        fmt = version.get("format") or ""
        if "Test Pressing" in fmt or (self.disable_unofficial and "Unofficial" in fmt):
            return False
        return str(version["id"]) not in followed

    def _editions_album(self, item, master_id, versions, newest):
        """What the report keeps of an album, enough to follow a pressing without an API call."""
        shown = []
        for v in versions[:MAX_GROUPED]:
            details = ", ".join(str(v[key]) for key in ("released", "country") if v.get(key))
            shown.append({"id": str(v["id"]), "label": "%s (%s)" % (v.get("format") or "Vinyl", details)})
        return {
            "artist": item["artist"],
            "title": item["title"],
            "master_id": master_id,
            "last_version": newest,
            "versions": shown,
            "more": len(versions) - len(shown),
        }

    def _record(self, stats, alerts):
        now = time.time()
        self.history.append((now, stats, alerts))
        while self.history and self.history[0][0] < now - 86400:
            self.history.popleft()

    def recent_stats(self):
        """Checks, errors and alerts sent over the last 24h."""
        total = {"checked": 0, "errors": 0, "cf_errors": 0, "alerts": 0}
        cutoff = time.time() - 86400
        for at, stats, alerts in list(self.history):
            if at >= cutoff:
                for key in ("checked", "errors", "cf_errors"):
                    total[key] += stats[key]
                total["alerts"] += alerts
        return total

    def next_check(self, chat_id, interval, minute=None):
        """Epoch minute of the user's next scheduled check (see due_chat_ids)."""
        if minute is None:
            minute = int(time.time() // 60)
        return minute + (-(int(chat_id) + minute)) % interval

    def due_chat_ids(self, interval, minute=None):
        """Users whose turn it is this minute: each user gets a fixed offset in
        the interval (chat_id modulo interval) so checks are spread out instead
        of hitting Discogs for everyone at once."""
        if minute is None:
            minute = int(time.time() // 60)
        return [c for c in self.dbs.chat_ids() if (int(c) + minute) % interval == 0]

    def check_cycle(self, chat_ids=None):
        if chat_ids is None:
            chat_ids = self.dbs.chat_ids()
        logging.info("Check lists for %s user(s)" % len(chat_ids))
        total = {"checked": 0, "errors": 0, "cf_errors": 0}
        for chat_id in chat_ids:
            stats = self.check_user(chat_id)
            for key in total:
                total[key] += stats[key]
        logging.info(
            "Check cycle done: %s/%s checks failed (%s Cloudflare)"
            % (total["errors"], total["checked"], total["cf_errors"])
        )
        if total["errors"] and self.admin_chat_id:
            self.notify(
                self.admin_chat_id,
                "⚠️ Discoger: %s/%s checks en échec ce cycle (dont %s Cloudflare 403 / 429)"
                % (total["errors"], total["checked"], total["cf_errors"]),
            )
