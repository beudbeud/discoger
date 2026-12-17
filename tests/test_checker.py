import time

import pytest

from discoger import scrap
from discoger.checker import Checker, editions_page
from discoger.database import UserDatabases


class Notifier:
    def __init__(self, blocked=False):
        self.sent = []
        self.blocked = blocked

        self.kwargs = []

    def __call__(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text))
        self.kwargs.append(kwargs)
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
    db["editions_enabled"] = True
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
    monkeypatch.setattr(scrap, "get_price_suggestions", lambda d, rid: {"Mint (M)": {"value": 12, "currency": "EUR"}})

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

    # the second 403 in a row stops the cycle: the item the worker already
    # started is skipped, not scraped, and the profile rotates
    assert stats["cf_errors"] == 2
    assert stats["checked"] == 2
    assert checker.blocked()
    assert checker._session_epoch == 1
    assert notify.sent == []
    # every later check is skipped until the cooldown ends
    assert checker.check_user("222")["checked"] == 0
    checker.blocked_until = 0
    assert checker.check_user("222")["checked"] == 1


def test_lone_403_skips_only_that_release(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier())
    seed(dbs, "111", [make_item("1"), make_item("2", last_sell={"id": "100"}), make_item("3")])
    calls = []

    def flaky(http, url, unofficial, release_id, type_sell):
        calls.append(release_id)
        if release_id in ("1", "3"):
            raise scrap.ScrapeError("403", cloudflare=True)
        return [dict(SELL)]

    monkeypatch.setattr(scrap, "check_sales", flaky)
    stats = checker.check_user("111")

    # 403s separated by a success never pause the site
    assert calls == ["1", "2", "3"]
    assert stats["cf_errors"] == 2
    assert not checker.blocked()
    assert checker._session_epoch == 0


def test_rate_limit_keeps_profile(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier())
    seed(dbs, "111", [make_item()])

    def limited(*a, **k):
        raise scrap.ScrapeError("429", cloudflare=True, rate_limited=True)

    monkeypatch.setattr(scrap, "check_sales", limited)
    checker.check_user("111")
    assert checker.blocked()
    # short pause: a 429 is about pace, not a block
    assert checker.blocked_until - time.time() <= checker.rate_cooldown
    assert checker._session_epoch == 0


def test_blocked_user_db_removed(tmp_path, monkeypatch):
    notify = Notifier(blocked=True)
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])
    monkeypatch.setattr(scrap, "get_price_suggestions", lambda d, rid: {"Mint (M)": {"value": 12, "currency": "EUR"}})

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


def test_several_new_listings_one_message(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    # a relist gets a new id: 103 and 101 are new, 100 is the known one
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(103), sale(101), sale(100)])

    checker.check_user("111")

    assert len(notify.sent) == 1
    text = notify.sent[0][1]
    assert text.startswith("**2 new listings for:**")
    assert text.index("/sell/item/103") < text.index("/sell/item/101")
    assert "/sell/item/100" not in text
    # the button opens the sell page, not one of the listings
    assert notify.kwargs[0]["reply_markup"].keyboard[0][0].url.startswith("https://www.discogs.com/sell/release/42")
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "103"


def test_grouped_message_caps_listings_and_flags_deals(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    listings = [dict(sale(200 - i), media_condition="Very Good Plus (VG+)") for i in range(7)]
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: listings)
    monkeypatch.setattr(scrap, "get_price_suggestions",
                        lambda d, rid: {"Very Good Plus (VG+)": {"value": 20.0, "currency": "EUR"}})

    checker.check_user("111")

    text = notify.sent[0][1]
    assert text.count("/sell/item/") == 5
    assert "…and 2 more: https://www.discogs.com/sell/release/42" in text
    assert "• EUR 10.00 (suggested 20.0 EUR) 🔥 -50% · VG+ / NM · France" in text


def test_failed_send_keeps_last_sell(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, lambda chat_id, text, **kwargs: None)
    seed(dbs, "111", [make_item(last_sell={"id": "100"})])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(103), sale(101)])

    checker.check_user("111")

    # nothing went out: next cycle retries both
    assert dbs.open("111")["release_list"][0]["last_sell"]["id"] == "100"


def test_long_caption_sent_without_photo(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    item = make_item(last_sell={"id": "100"})
    item["title"] = "x" * 1100
    seed(dbs, "111", [item])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(101)])

    checker.check_user("111")

    assert notify.kwargs[0]["photo"] is None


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


def test_alert_has_buttons_and_counts(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(SELL)])

    checker.check_user("111")

    buttons = notify.kwargs[0]["reply_markup"].keyboard
    assert buttons[0][0].url == SELL["url"]
    assert [b.callback_data for b in buttons[1]] == ["pause:42", "unfollow:42"]
    assert checker.recent_stats() == {"checked": 1, "errors": 0, "cf_errors": 0, "alerts": 1}
    assert "111" in checker.last_checked


def test_good_deal_badge_uses_listing_condition(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item(release_id="1"), make_item(release_id="2")])
    cheap = dict(SELL, media_condition="Very Good Plus (VG+)")  # EUR 10.00
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [dict(cheap)])
    suggestions = {
        "1": {"Very Good Plus (VG+)": {"value": 20.0, "currency": "EUR"}},
        # 10 vs 11: not far enough under
        "2": {"Very Good Plus (VG+)": {"value": 11.0, "currency": "EUR"}},
    }
    monkeypatch.setattr(scrap, "get_price_suggestions", lambda d, rid: suggestions[rid])

    checker.check_user("111")

    texts = dict(zip(["1", "2"], (t for _, t in notify.sent)))
    assert texts["1"].startswith("🔥 Good deal: 50% under")
    assert "Recommended price: 20.0 EUR" in texts["1"]
    assert "Good deal" not in texts["2"]


def test_deal_needs_same_currency():
    from discoger.checker import deal_line
    assert deal_line({"price": "USD 1.00"}, {"value": 20.0, "currency": "EUR"}) == ""
    assert deal_line({"price": "EUR 1.00"}, None) == ""


def test_paused_release_skipped_then_resumes_with_newest_only(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    item = make_item(last_sell={"id": "100"})
    item["paused_until"] = time.time() + 3600
    seed(dbs, "111", [item])
    monkeypatch.setattr(scrap, "check_sales", lambda *a, **k: [sale(103), sale(102), sale(101)])

    assert checker.check_user("111")["checked"] == 0
    assert notify.sent == []

    db = dbs.open("111")
    db["release_list"][0]["paused_until"] = time.time() - 1
    db.save()
    checker.check_user("111")

    # back from the pause: the newest listing only, not the backlog
    assert len(notify.sent) == 1
    assert notify.sent[0][1].endswith("/sell/item/103")
    assert not dbs.open("111")["release_list"][0]["paused_until"]


def test_next_check_matches_due_chat_ids(tmp_path):
    checker, dbs = make_checker(tmp_path, Notifier())
    for chat_id in ["100", "-102"]:
        seed(dbs, chat_id, [make_item()])
        minute = checker.next_check(chat_id, 45, minute=1000)
        assert 1000 <= minute < 1045
        assert chat_id in checker.due_chat_ids(45, minute=minute)


def version(version_id, released="", fmt="LP, Album, RE"):
    return {"id": version_id, "released": released or time.strftime("%Y"), "format": fmt, "country": "US"}


def test_editions_report(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item("42"), make_item("43"), make_item("44")])
    # 42 and 43 are two pressings of the same album, 44 has no master
    monkeypatch.setattr(scrap, "get_master_id", lambda d, rid: {"42": 7, "43": 7, "44": 0}[rid])
    versions = [version(43), version(50), version(51, "1977"), version(52, fmt="LP, Unofficial Release"),
                version(53, fmt="LP, Test Pressing")]
    monkeypatch.setattr(scrap, "get_vinyl_versions", lambda d, mid: list(versions))

    checker.report_editions("111", "2026-12")
    assert len(notify.sent) == 1
    text = notify.sent[0][1]
    assert text.count("Pink Floyd - Animals") == 1
    assert '<a href="https://www.discogs.com/release/50">LP, Album, RE (' in text
    for hidden in ("/release/43", "/release/51", "/release/52", "/release/53"):
        assert hidden not in text

    # once a month only
    checker.report_editions("111", "2026-12")
    assert len(notify.sent) == 1

    # next month: only what was added since
    versions.append(version(60))
    checker.report_editions("111", "2027-01")
    assert "/release/60" in notify.sent[1][1] and "/release/50" not in notify.sent[1][1]

    checker.report_editions("111", "2027-02")
    assert "Nothing new" in notify.sent[2][1]


@pytest.mark.parametrize("api_down, sent", [(True, True), (False, None)])
def test_editions_report_retried_after_failure(tmp_path, monkeypatch, api_down, sent):
    calls = []
    checker, dbs = make_checker(tmp_path, lambda *a, **k: calls.append(a) or sent)
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "get_master_id", lambda d, rid: 7)
    monkeypatch.setattr(scrap, "get_vinyl_versions", lambda d, mid: None if api_down else [version(50)])
    checker.report_editions("111", "2026-12")
    assert len(calls) == (0 if api_down else 1)
    db = dbs.open("111")
    assert db.get("editions_report") is None
    assert "last_version" not in db["release_list"][0]


def test_editions_report_removes_user_who_blocked_the_bot(tmp_path, monkeypatch):
    checker, dbs = make_checker(tmp_path, Notifier(blocked=True))
    seed(dbs, "111", [make_item()])
    monkeypatch.setattr(scrap, "get_master_id", lambda d, rid: 0)
    checker.report_editions("111", "2026-12")
    assert not dbs.exists("111")


def test_editions_page_escapes_and_caps(tmp_path):
    checker, _ = make_checker(tmp_path, Notifier())
    item = dict(make_item(), artist="Iron & Wine", title="<3")
    album = checker._editions_album(item, 7, [version(i) for i in range(7)], 6)
    report = {"month": "2026-12", "title": "x", "albums": [album], "bot": "Discogers_bot"}
    text, markup = editions_page(report, 0, {"1"})
    assert "<b>Iron &amp; Wine - &lt;3</b>" in text
    assert text.count("/release/") == 5
    assert '/master/7">…and 2 more</a>' in text
    assert '<a href="https://t.me/Discogers_bot?start=f0">☐ Follow</a> · <a href="https://www.discogs.com/release/0">' in text
    assert '?start=f1">☑ Following</a>' in text
    assert markup is None


def test_editions_report_off_by_default(tmp_path, monkeypatch):
    notify = Notifier()
    checker, dbs = make_checker(tmp_path, notify)
    seed(dbs, "111", [make_item()])
    db = dbs.open("111")
    db["editions_enabled"] = False
    db.save()
    monkeypatch.setattr(scrap, "get_master_id", lambda d, rid: pytest.fail("no API call when off"))
    checker.report_editions("111", "2026-12")
    assert notify.sent == []
