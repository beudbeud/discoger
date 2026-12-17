#!/usr/bin/env python3

import configparser
import functools
import logging
import re
import threading
import time

import discogs_client
import schedule
from pathlib import Path
from time import sleep
from telebot import types, util, telebot

from discoger import scrap, utils
from discoger.checker import DISCOGS_URL, PAUSE_DAYS, Checker, editions_page

DELETE_PAGE = 10
from discoger.database import UserDatabases


class Discoger:
    def __init__(self):
        self.home = str(Path.home())
        self.config_file = Path(self.home + "/.config/discoger/config.ini")
        self.discogs_url = "https://www.discogs.com"

        if self.config_file.exists():
            self.config = configparser.ConfigParser()
            self.config.read(self.config_file)
        else:
            logging.error("No config file, please create a config file following the example")
            raise SystemExit()

        self.token = self.config["telegram"]["token"]
        self.secret = self.config["discogs"]["secret"]
        self.bot = telebot.TeleBot(self.token)
        self.log_level = self.config["DEFAULT"].get("log_level", fallback="INFO")
        self.allow_registration = self.config["DEFAULT"].getboolean("allow_registration", fallback=True)
        self.schedule_time = int(self.config["DEFAULT"]["schedule_time"])
        self.admin_chat_id = self.config["telegram"].get("admin_chat_id", fallback=None)

        handler = logging.StreamHandler()
        handler.setFormatter(utils.CustomFormatter())
        logger = logging.getLogger()
        logger.addHandler(handler)
        logger.setLevel(self.log_level)

        self.commands = {
            "/start": "Get used to the bot",
            "/help": "Gives you information about the available commands",
            "/list": "Show all items in your following list",
            "/status": "When your list was last checked and when the next check is",
            "/delete": "Pick releases to remove from your following list",
            "/wantlist": "Synchronize Discogs wantlist to following list",
            "/report": "Turn on or off the monthly report of new pressings",
            "https://www.discogs.com/release|master/.*": "Add release or master release in following list (ex: https://www.discogs.com/release/26741825)",
        }

        try:
            self.d = discogs_client.Client("DiscogsAlert/0.1", user_token=self.secret)
            self.me = self.d.identity()
        except discogs_client.exceptions.HTTPError as e:
            logging.error("Error: Unable to authenticate.")
            raise SystemExit(e)

        try:
            bot_username = self.bot.get_me().username
        except Exception as e:
            logging.error("Error: Unable to reach Telegram.")
            raise SystemExit(e)

        self.dbs = UserDatabases(self.home + "/.config/discoger/databases")
        self.checker = Checker(
            d=self.d,
            dbs=self.dbs,
            notify=functools.partial(utils.send_msg, self.bot),
            disable_unofficial=self.config["DEFAULT"].getboolean("disable_unofficial", fallback=True),
            admin_chat_id=self.admin_chat_id,
            discogs_url=self.discogs_url,
            bot_username=bot_username,
        )

        self._check_thread = None
        self._editions_thread = None
        self._check_thread_lock = threading.Lock()

        self._register_handlers()
        self._run()

    # -------------------------------------------------------------------------
    # Telegram handlers
    # -------------------------------------------------------------------------

    def _send_help_keyboard(self, chat_id):
        markup = types.ReplyKeyboardMarkup()
        markup.row(
            types.KeyboardButton("/help"),
            types.KeyboardButton("/check"),
            types.KeyboardButton("/wantlist"),
        )
        markup.row(
            types.KeyboardButton("/list"),
            types.KeyboardButton("/delete"),
            types.KeyboardButton("/status"),
        )
        help_text = "What do you want?\n"
        for key, description in self.commands.items():
            help_text += "%s %s\n" % (key, description)
        utils.send_msg(
            self.bot, chat_id, help_text,
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    def _handle_start(self, message):
        chat_id = message.chat.id
        payload = (message.text or "").partition(" ")[2]
        if payload[:1] == "f" and payload[1:].isdigit():
            self._follow_from_report(message, payload[1:])
            return
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            if not db.get("release_list"):
                db["release_list"] = list()
                db["chat_id"] = chat_id
                db.save()
        self.bot.reply_to(message, "Hi there, I am Discoger bot")
        self._send_help_keyboard(chat_id)

    def _handle_check(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            has_list = bool(db.get("release_list"))
        if not has_list:
            utils.send_msg(self.bot, chat_id, "Your following list is empty, send me a url first")
            return
        # ponytail: single check thread slot shared with the scheduled cycle,
        # so only one check ever uses the curl session at a time
        if self._start_check(self.checker.check_user, chat_id):
            utils.send_msg(self.bot, chat_id, "Okay i'm checking your following list")
        else:
            utils.send_msg(self.bot, chat_id, "A check is already running, try again in a few minutes")

    def _handle_add_release(self, message):
        chat_id = message.chat.id
        url = message.text
        match = re.search(r"\d+", url)
        if not match:
            utils.send_msg(self.bot, chat_id, "No release id in this url, check it")
            return
        release_id = match.group()
        try:
            with self.dbs.lock(chat_id):
                db = self.dbs.open(chat_id)
                if not db.search("release_list[?release_id=='%s']" % release_id):
                    release = scrap.DiscogerInfo(url, self.d, release_id)
                    db["release_list"] = (db.get("release_list") or []) + [release.release_info]
                    db["chat_id"] = chat_id
                    db.save()
                    utils.send_msg(self.bot, chat_id, "%s is added in following list" % release_id)
                else:
                    utils.send_msg(self.bot, chat_id, "%s is already in following list" % release_id)
        except Exception as e:
            logging.error("Error adding release %s: %s" % (release_id, e))
            utils.send_msg(self.bot, chat_id, "Error adding %s, check the url" % release_id)

    def _handle_list(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            if not db.get("release_list"):
                utils.send_msg(self.bot, chat_id, "Your following list is empty, send me a url first")
                return
            lines = []
            for idx, item in enumerate(db["release_list"]):
                sell_type = item.get("type", "release")
                paused = ""
                if (item.get("paused_until") or 0) > time.time():
                    paused = " (paused until %s)" % time.strftime("%d/%m", time.localtime(item["paused_until"]))
                lines.append("%s: %s - %s %s/%s/%s%s" % (
                    idx,
                    item["artist"],
                    item["title"],
                    self.discogs_url,
                    sell_type,
                    item["release_id"],
                    paused,
                ))
        for chunk in util.split_string("\n".join(lines), 3000):
            utils.send_msg(self.bot, chat_id, chunk, disable_web_page_preview=True)

    def _delete_keyboard(self, release_list, page):
        """One button per release, DELETE_PAGE per page, with page navigation."""
        pages = max(1, -(-len(release_list) // DELETE_PAGE))
        page = min(max(page, 0), pages - 1)
        markup = types.InlineKeyboardMarkup()
        for item in release_list[page * DELETE_PAGE:(page + 1) * DELETE_PAGE]:
            label = "✖ %s - %s" % (item["artist"], item["title"])
            markup.row(types.InlineKeyboardButton(
                label if len(label) <= 60 else label[:59] + "…",
                callback_data="del:%s:%s" % (item["release_id"], page),
            ))
        if pages > 1:
            nav = []
            if page > 0:
                nav.append(types.InlineKeyboardButton("‹ Prev", callback_data="delpage:%s" % (page - 1)))
            nav.append(types.InlineKeyboardButton("%s/%s" % (page + 1, pages), callback_data="delpage:%s" % page))
            if page < pages - 1:
                nav.append(types.InlineKeyboardButton("Next ›", callback_data="delpage:%s" % (page + 1)))
            markup.row(*nav)
        return markup

    def _handle_delete(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            release_list = self.dbs.open(chat_id).get("release_list") or []
        if not release_list:
            utils.send_msg(self.bot, chat_id, "Your following list is empty, send me a url first")
            return
        utils.send_msg(self.bot, chat_id, "Tap a release to remove it from your list:",
                       parse_mode=None, reply_markup=self._delete_keyboard(release_list, 0))

    def _handle_button(self, call):
        """Buttons under the alerts (pause, unfollow) and in the /delete list."""
        chat_id = call.message.chat.id
        action, _, data = call.data.partition(":")
        release_id, page = None, 0
        if action == "del":
            release_id, _, page = data.rpartition(":")
        elif action == "delpage":
            page = data
        else:
            release_id = data
        if action == "done":
            self._answer(call, None)
            return
        answer = label = None
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            release_list = db.get("release_list") or []
            idx = None
            if release_id is not None:
                idx = next((i for i, item in enumerate(release_list) if str(item["release_id"]) == release_id), None)
                answer = label = "Not in your following list anymore"
            if idx is not None:
                item = release_list[idx]
                if action == "pause":
                    item["paused_until"] = time.time() + PAUSE_DAYS * 86400
                    answer = "No alerts for this one during %s days" % PAUSE_DAYS
                    label = "⏸ Paused until %s" % time.strftime("%d/%m", time.localtime(item["paused_until"]))
                else:
                    release_list.pop(idx)
                    answer = "Removed %s - %s" % (item["artist"], item["title"])
                    label = "✖ Unfollowed"
                db["release_list"] = release_list
                db.save()
        if action in ("del", "delpage"):
            self._refresh_delete_list(call, release_list, int(page))
        else:
            self._mark_alert(call, label)
        self._answer(call, answer)

    def _handle_editions(self, call):
        """Prev/next buttons of the monthly report."""
        chat_id = call.message.chat.id
        _, month, page = call.data.split(":")
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            report = db.get("editions_report") or {}
            if report.get("month") != month:
                self._answer(call, "Only the latest report can be used")
                return
            # the checkboxes redraw the page shown
            report["page"] = int(page)
            db["editions_report"] = report
            db.save()
            followed = self._followed(db)
        self._show_report(chat_id, call.message.message_id, report, followed)
        self._answer(call, None)

    def _follow_from_report(self, message, release_id):
        """A checkbox of the report: "/start f<release id>"."""
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            report = db.get("editions_report") or {}
            release_list = db.get("release_list") or []
            answer = self._toggle_edition(report, release_list, release_id) if report else None
            db["release_list"] = release_list
            db.save()
            followed = self._followed(db)
        try:
            # the "/start ..." the checkbox sent is clutter
            self.bot.delete_message(chat_id, message.message_id)
        except Exception as e:
            logging.debug("Could not delete checkbox message for %s: %s" % (chat_id, e))
        if answer and not answer.startswith("Not in"):
            self._show_report(chat_id, report.get("message_id"), report, followed)
        else:
            utils.send_msg(self.bot, chat_id, "This pressing is not in your latest report anymore", parse_mode=None)

    def _show_report(self, chat_id, message_id, report, followed):
        if not message_id:
            return
        text, markup = editions_page(report, report.get("page") or 0, followed)
        try:
            self.bot.edit_message_text(text, chat_id, message_id, parse_mode="HTML",
                                       disable_web_page_preview=True, reply_markup=markup)
        except Exception as e:
            # "message is not modified" when nothing changed
            logging.debug("Could not refresh report for %s: %s" % (chat_id, e))

    @staticmethod
    def _followed(db):
        return {str(item["release_id"]) for item in db.get("release_list") or [] if item.get("type") != "master"}

    def _toggle_edition(self, report, release_list, release_id):
        """Follow or unfollow a pressing of the report, in place. Returns what was done."""
        for i, item in enumerate(release_list):
            if str(item["release_id"]) == release_id and item.get("type") != "master":
                release_list.pop(i)
                return "Unfollowed %s - %s" % (item["artist"], item["title"])
        for album in report["albums"]:
            if any(version["id"] == release_id for version in album["versions"]):
                release_list.append({
                    "release_id": release_id,
                    "artist": album["artist"],
                    "title": album["title"],
                    "url": "%s/release/%s" % (DISCOGS_URL, release_id),
                    "type": "release",
                    "image": None,  # fetched by the next check
                    "last_sell": {},
                    "master_id": int(album["master_id"]),
                    "last_version": album["last_version"],
                })
                return "Following %s - %s" % (album["artist"], album["title"])
        return "Not in this report anymore"

    def _answer(self, call, text):
        try:
            self.bot.answer_callback_query(call.id, text)
        except Exception as e:
            # an answer to a click older than a few minutes is refused, the change is done anyway
            logging.warning("Could not answer button click from %s: %s" % (call.message.chat.id, e))

    def _mark_alert(self, call, label):
        """Replace the pause/unfollow buttons of an alert by what was done, the toast alone is easy to miss."""
        markup = types.InlineKeyboardMarkup()
        old = call.message.reply_markup
        if old and old.keyboard and old.keyboard[0][0].url:
            markup.row(old.keyboard[0][0])
        markup.row(types.InlineKeyboardButton(label, callback_data="done:"))
        try:
            self.bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=markup)
        except Exception as e:
            logging.debug("Could not update alert buttons for %s: %s" % (call.message.chat.id, e))

    def _refresh_delete_list(self, call, release_list, page):
        chat_id, message_id = call.message.chat.id, call.message.message_id
        try:
            if release_list:
                self.bot.edit_message_reply_markup(chat_id, message_id,
                                                   reply_markup=self._delete_keyboard(release_list, page))
            else:
                self.bot.edit_message_text("Your following list is empty", chat_id, message_id)
        except Exception as e:
            # "message is not modified" when the page did not change
            logging.debug("Could not refresh delete list for %s: %s" % (chat_id, e))

    def _handle_report(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            enabled = not db.get("editions_enabled")
            db["editions_enabled"] = enabled
            db["chat_id"] = chat_id
            db.save()
            sent_this_month = (db.get("editions_report") or {}).get("month") == time.strftime("%Y-%m")
        if not enabled:
            text = "Monthly report of new pressings: off. Send /report to turn it back on"
        else:
            next_one = "on the 1st" if sent_this_month else (
                "today" if time.localtime().tm_hour < 10 else "tomorrow")
            text = ("Monthly report of new pressings: on. The next one comes %s at 10:00, "
                    "send /report to turn it off" % next_one)
        utils.send_msg(self.bot, chat_id, text, parse_mode=None)

    def _handle_status(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            release_list = db.get("release_list") or []
        now = time.time()
        paused = sum(1 for item in release_list if (item.get("paused_until") or 0) > now)
        lines = ["Following %s release(s)%s" % (len(release_list), ", %s paused" % paused if paused else "")]
        last = self.checker.last_checked.get(str(chat_id))
        if last:
            lines.append("Last check: %s min ago" % int((now - last) // 60))
        next_minute = self.checker.next_check(chat_id, self.schedule_time)
        lines.append("Next check: in %s min" % max(0, int(next_minute - now // 60)))
        lines.append(self._website_status(now))
        utils.send_msg(self.bot, chat_id, "\n".join(lines), parse_mode=None)

    def _handle_stats(self, message):
        chat_id = message.chat.id
        if not self.admin_chat_id or str(chat_id) != str(self.admin_chat_id):
            return
        users = self.dbs.chat_ids()
        followed, distinct, paused = 0, set(), 0
        now = time.time()
        for user in users:
            with self.dbs.lock(user):
                release_list = self.dbs.open(user).get("release_list") or []
            followed += len(release_list)
            distinct.update(str(item["release_id"]) for item in release_list)
            paused += sum(1 for item in release_list if (item.get("paused_until") or 0) > now)
        recent = self.checker.recent_stats()
        lines = [
            "Users: %s" % len(users),
            "Followed: %s (%s distinct, %s paused)" % (followed, len(distinct), paused),
            "Last 24h: %s checks, %s errors (%s Cloudflare 403/429), %s alerts sent"
            % (recent["checked"], recent["errors"], recent["cf_errors"], recent["alerts"]),
            self._website_status(now),
        ]
        utils.send_msg(self.bot, chat_id, "\n".join(lines), parse_mode=None)

    def _website_status(self, now):
        if self.checker.blocked():
            return "Discogs website: paused for %s more min, alerts come from the API meanwhile" % (
                int((self.checker.blocked_until - now) // 60) + 1)
        return "Discogs website: OK"

    def _handle_wantlist(self, message):
        chat_id = message.chat.id
        with self.dbs.lock(chat_id):
            db = self.dbs.open(chat_id)
            wantlist_user = db.get("wantlist_user")
        if wantlist_user:
            message.text = wantlist_user
            self._process_wantlist(message)
        else:
            answer = self.bot.reply_to(message, "Give your Discogs username to sync your wantlist:")
            self.bot.register_next_step_handler(answer, self._process_wantlist)

    def _process_wantlist(self, message):
        chat_id = message.chat.id
        username = message.text
        try:
            user_info = self.d.user(username)
            for i in user_info.wantlist:
                with self.dbs.lock(chat_id):
                    db = self.dbs.open(chat_id)
                    if not db.search("release_list[?release_id=='%s']" % i.id):
                        release_info = self.d.release(i.id)
                        release = scrap.DiscogerInfo(release_info.url, self.d, str(i.id))
                        db["release_list"] = (db.get("release_list") or []) + [release.release_info]
                        db.save()
                        logging.info("Item %s added in following list" % i.id)
                    else:
                        logging.info("Item %s already in your following list" % i.id)
            utils.send_msg(self.bot, chat_id, "Your wantlist is synchronized")
            with self.dbs.lock(chat_id):
                db = self.dbs.open(chat_id)
                if not db.get("wantlist_user"):
                    db["wantlist_user"] = username
                    db.save()
        except Exception as e:
            logging.error("Error syncing wantlist %s: %s" % (username, e))
            utils.send_msg(self.bot, chat_id, "Error, %s" % e)

    # -------------------------------------------------------------------------
    # Scheduling
    # -------------------------------------------------------------------------

    def _start_check(self, target, *args):
        """Start target in the single check thread slot. Returns False if busy."""
        with self._check_thread_lock:
            if self._check_thread and self._check_thread.is_alive():
                return False
            self._check_thread = threading.Thread(target=target, args=args, daemon=True)
            self._check_thread.start()
            return True

    def _scheduled_check(self):
        due = self.checker.due_chat_ids(self.schedule_time)
        if not due:
            return
        # ponytail: a user whose minute lands while another check runs waits a
        # full interval; queue them if that starts to matter
        if not self._start_check(self.checker.check_cycle, due):
            logging.warning("Previous check still running, skipping users %s" % due)

    def _scheduled_editions(self):
        """Runs daily, each user gets one report a month: a missed or failed
        one goes out the next day. Own thread, as it is long and API only."""
        if self._editions_thread and self._editions_thread.is_alive():
            return
        self._editions_thread = threading.Thread(target=self.checker.editions_cycle, daemon=True)
        self._editions_thread.start()

    # -------------------------------------------------------------------------
    # Wiring
    # -------------------------------------------------------------------------

    def _guard(self, handler):
        """Reject chats without a database when new registrations are closed."""
        @functools.wraps(handler)
        def wrapper(message):
            chat_id = message.chat.id
            if not self.allow_registration and not self.dbs.exists(chat_id):
                logging.info("Registrations closed, ignoring chat %s" % chat_id)
                utils.send_msg(self.bot, chat_id, "Sorry, new registrations are closed")
                return
            return handler(message)
        return wrapper

    def _register_handlers(self):
        self.bot.register_message_handler(
            self._guard(self._handle_start),
            commands=["help", "start"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_check),
            commands=["check"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_list),
            commands=["list"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_delete),
            commands=["delete"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_wantlist),
            commands=["wantlist"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_report),
            commands=["report"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_status),
            commands=["status"],
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._handle_stats,
            commands=["stats"],
            pass_bot=False,
        )
        self.bot.register_callback_query_handler(
            self._handle_button,
            func=lambda call: (call.data or "").startswith(("pause:", "unfollow:", "del:", "delpage:", "done:")),
            pass_bot=False,
        )
        self.bot.register_callback_query_handler(
            self._handle_editions,
            func=lambda call: (call.data or "").startswith("editions:"),
            pass_bot=False,
        )
        self.bot.register_message_handler(
            self._guard(self._handle_add_release),
            regexp="^https://www.discogs.com/.*(release|master)/.*",
            pass_bot=False,
        )

    def _bot_polling(self):
        while True:
            try:
                logging.info("Starting bot polling now. New bot instance started!")
                self.bot.polling(none_stop=True, interval=3, timeout=30)
            except Exception as ex:
                logging.error("Bot polling failed, restarting in 30sec. Error:\n%s" % ex)
                self.bot.stop_polling()
                sleep(30)
            else:
                self.bot.stop_polling()
                logging.info("Bot polling loop finished.")
                break

    def _run(self):
        schedule.every(1).minutes.do(self._scheduled_check)
        schedule.every().day.at("10:00").do(self._scheduled_editions)
        polling_thread = threading.Thread(target=self._bot_polling, daemon=True)
        polling_thread.start()
        while True:
            schedule.run_pending()
            time.sleep(1)


def main():
    Discoger()


if __name__ == "__main__":
    main()
