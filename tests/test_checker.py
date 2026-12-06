import time

import pytest

from discoger import scrap
from discoger.checker import Checker
from discoger.database import UserDatabases


class Notifier:
    def __init__(self, blocked=False):
        self.sent = []
        self.blocked = blocked

    def __call__(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        return not self.blocked


def make_item(release_id="42", last_sell=None):
    return {
        "release_id": release_id,
        "artist": "Pink Floyd",
        "title": "Animals",
        "url": "https://www.discogs.com/release/%s" % release_id,
        "type": "release",
        "image": "https://img.discogs.com/x.jpg",
        "last_sell": last_sell or {},
    }


def make_checker(tmp_path, notify, **kwargs):
    dbs = UserDatabases(tmp_path)
    return Checker(d=None, dbs=dbs, notify=notify, pause=0, **kwargs), dbs


def seed(dbs, chat_id, items):
    db = dbs.open(chat_id)
    db["chat_id"] = int(chat_id)
    db["release_list"] = items
    db.save()


def market(num, price=None):
    return {"num_for_sale": num, "lowest_price": price, "currency": "EUR"}


def sale(listing_id):
    return dict(SELL, id=str(listing_id), url="https://www.discogs.com/sell/item/%s" % listing_id)


SELL = {
    "id": "99",
    "price": "EUR 10.00",
    "url": "https://www.discogs.com/sell/item/99",
    "media_condition": "VG+",
    "sleeve_condition": "NM",
    "shipping_from": "France",
}


def test_new_sell_notifies_and_saves(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])
    monkeypatch.setattr(scrap, "get_suggestion_price", lambda d, rid: "12 EUR")

    stats = checker.check_user("111")

    assert stats == {"checked": 1, "errors": 0, "cf_errors": 0}
    assert len(notify.sent) == 1
    assert "EUR 10.00" in notify.sent[0][1]
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "99"


def test_known_sell_no_notification(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])

    stats = checker.check_user("111")

    assert stats == {"checked": 1, "errors": 0, "cf_errors": 0}
    assert notify.sent == []
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "100"


def test_block_pauses_all_checks(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(str(i)) for i in range(50)])
    seed(dbs, "222", [make_item("x")])

    def blocked(*a, **k):
        time.sleep(0.005)
        raise scrap.ScrapeError("403", cloudflare=True)

    monkeypatch.setattr(scrap, "check_sales", blocked)

    stats = checker.check_user("111")

    # first block stops the cycle: the item the worker already started is
    # skipped, not scraped, and the profile rotates
    assert stats["cf_errors"] == 1
    assert stats["checked"] == 1
    assert checker.blocked()
    assert checker._session_epoch == 1
    assert notify.sent == []
    # every later check is skipped until the cooldown ends
    assert checker.check_user("222")["checked"] == 0
    checker.blocked_until = 0
    assert checker.check_user("222")["checked"] == 1


def test_rate_limit_keeps_profile(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier())
    seed(dbs, "111", [make_item()])

    def limited(*a, **k):
        raise scrap.ScrapeError("429", cloudflare=True, rate_limited=True)

    monkeypatch.setattr(scrap, "check_sales", limited)
    checker.check_user("111")
    assert checker.blocked()
    assert checker._session_epoch == 0


def test_blocked_user_db_removed(tmp_path, monkeypatch):
    notify = Notifier(blocked=True)
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])
    monkeypatch.setattr(scrap, "get_suggestion_price", lambda d, rid: "12 EUR")

    checker.check_user("111")

    assert not (tmp_path / "111.yaml").exists()


def test_cycle_sends_admin_alert_on_errors(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify, admin_chat_id="999")
    seed(dbs, "111", [make_item()])

    def broken(*a, **k):
        raise scrap.ScrapeError("boom")

    monkeypatch.setattr(scrap, "check_sales", broken)

    checker.check_cycle()

    assert len(notify.sent) == 1
    chat_id, text = notify.sent[0]
    assert chat_id == "999"
    assert "1/1" in text


def test_cycle_quiet_when_all_green(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify, admin_chat_id="999")
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])

    checker.check_cycle()

    assert notify.sent == []


def test_renew_sessions_rotates_profile(tmp_path, monkeypatch):
    used = []
    monkeypatch.setattr("discoger.checker.new_session", lambda p: used.append(p) or p)
    checker, _ = make_checker(tmp_path, Notifier())
    for _ in range(4):
        checker._get_session()
        checker.renew_sessions()
    assert used == ["chrome", "safari", "chrome", "safari"]


def test_due_chat_ids_spreads_users(tmp_path):
    checker, dbs = make_checker(tmp_path, Notifier())
    for chat_id in ["100", "101", "-102"]:
        seed(dbs, chat_id, [make_item()])
    due = [checker.due_chat_ids(45, minute=m) for m in range(45)]
    # each user exactly once per interval, never all at the same minute
    assert sorted(c for d in due for c in d) == ["-102", "100", "101"]
    assert max(len(d) for d in due) == 1


def test_nothing_for_sale_skips_scrape(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier())
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(0))

    def scraped(*a, **k):
        raise AssertionError("should not scrape")

    monkeypatch.setattr(scrap, "check_sales", scraped)
    assert checker.check_user("111") == {"checked": 1, "errors": 0, "cf_errors": 0}


def test_every_new_listing_notified_oldest_first(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    # a relist gets a new id: 103 and 101 are new, 100 is the known one
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(103), sale(101), sale(100)])

    checker.check_user("111")

    assert [text.rsplit("/", 1)[1] for _, text in notify.sent] == ["101", "103"]
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "103"


def test_failed_send_keeps_last_sell_on_last_sent(tmp_path, monkeypatch):
    sent = []

    def notify(chat_id, text, **kwargs):
        sent.append(text)
        return True if len(sent) == 1 else None

    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(103), sale(101)])

    checker.check_user("111")

    # 101 went out, 103 failed: next cycle retries 103 only
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "101"


def test_api_fallback_while_blocked(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    item = make_item(last_sell={"id": "100"})
    item["market"] = market(1, 40.0)
    seed(dbs, "111", [item])
    checker.blocked_until = time.time() + 3600

    def scraped(*a, **k):
        raise AssertionError("must not scrape while blocked")

    monkeypatch.setattr(scrap, "check_sales", scraped)

    # nothing moved: no alert, and the check does not count as a scrape
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(1, 40.0))
    assert checker.check_user("111")["checked"] == 0
    assert notify.sent == []

    # one more listing: one API alert, not repeated next cycle
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(2, 40.0))
    checker.check_user("111")
    checker.check_user("111")
    assert len(notify.sent) == 1
    assert "2 for sale" in notify.sent[0][1]
    db_item = dbs.open("111")["release_list"][0]
    assert db_item["market"]["num_for_sale"] == 2
    assert db_item["last_sell"]["id"] == "100"

    # website back: the detailed alert follows
    checker.blocked_until = 0
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(101), sale(100)])
    checker.check_user("111")
    assert len(notify.sent) == 2
    assert notify.sent[1][1].endswith("/sell/item/101")


def test_api_fallback_cheaper_listing_and_rate_noise(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    item = make_item(last_sell={"id": "100"})
    item["market"] = market(1, 40.0)
    seed(dbs, "111", [item])
    checker.blocked_until = time.time() + 3600

    # exchange-rate wobble: ignored
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(1, 39.5))
    checker.check_user("111")
    assert notify.sent == []
    # sold and relisted cheaper (same count): alert
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(1, 30.0))
    checker.check_user("111")
    assert len(notify.sent) == 1


def test_api_baseline_recorded_silently(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    checker.blocked_until = time.time() + 3600
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(5, 10.0))

    checker.check_user("111")

    assert notify.sent == []
    assert dbs.open("111")["release_list"][0]["market"]["num_for_sale"] == 5


def test_unexpected_error_does_not_lose_sent_alerts(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item("1", last_sell={"id": "100"}), make_item("2", last_sell={"id": "100"})])

    def check_sales(http, url, unofficial, release_id, type_sell):
        if release_id == "2":
            raise ValueError("page layout changed")
        return [sale(101)]

    monkeypatch.setattr(scrap, "check_sales", check_sales)

    stats = checker.check_user("111")

    assert stats == {"checked": 2, "errors": 1, "cf_errors": 0}
    assert len(notify.sent) == 1
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "101"


def test_master_scraped_even_when_api_says_zero(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier())
    item = make_item()
    item["type"] = "master"
    seed(dbs, "111", [item])
    monkeypatch.setattr(scrap, "get_stats", lambda d, rid, t: market(0))
    scraped = []
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: scraped.append(1) or [])

    checker.check_user("111")

    assert scraped == [1]
