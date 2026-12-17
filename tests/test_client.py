from types import SimpleNamespace

from discoger import utils
from discoger.client import Discoger
from discoger.database import UserDatabases


class Bot:
    def __init__(self, fail_markdown=False):
        self.fail_markdown = fail_markdown
        self.sent = []

    def send_message(self, chat_id, text, parse_mode=None, **kwargs):
        if self.fail_markdown and parse_mode:
            raise Exception("Bad Request: can't parse entities")
        self.sent.append((chat_id, text, parse_mode))


def test_lock_same_for_int_and_str(tmp_path):
    dbs = UserDatabases(tmp_path)
    assert dbs.lock(123) is dbs.lock("123")


def test_save_never_leaves_a_cut_file(tmp_path, monkeypatch):
    import sys

    dbs = UserDatabases(tmp_path)
    db = dbs.open(1)
    db["release_list"] = [{"release_id": "40"}]

    def crash(data, stream, **kwargs):
        stream.write("release_list:\n- rel")
        raise OSError("No space left on device")

    # yamldb writes with oyaml, and saves on every assignment
    monkeypatch.setattr(sys.modules["yamldb.YamlDB"].yaml, "dump", crash)
    try:
        db["release_list"] = []
    except OSError:
        pass
    assert dbs.open(1)["release_list"] == [{"release_id": "40"}]
    assert dbs.chat_ids() == ["1"]


def test_send_msg_falls_back_to_plain_text():
    bot = Bot(fail_markdown=True)
    assert utils.send_msg(bot, 1, "Some_Artist") is True
    assert bot.sent == [(1, "Some_Artist", None)]


def test_send_msg_failure_is_not_a_block():
    class Broken:
        def send_message(self, **kwargs):
            raise Exception("network down")

    assert utils.send_msg(Broken(), 1, "x") is None


def make_client(tmp_path, allow_registration):
    client = Discoger.__new__(Discoger)  # skip __init__: it needs config and network
    client.bot = Bot()
    client.dbs = UserDatabases(tmp_path)
    client.allow_registration = allow_registration
    return client


def test_closed_registration_blocks_only_new_chats(tmp_path):
    client = make_client(tmp_path, allow_registration=False)
    db = client.dbs.open(1)
    db["release_list"] = []
    db.save()
    calls = []
    handler = client._guard(lambda message: calls.append(message.chat.id))

    handler(SimpleNamespace(chat=SimpleNamespace(id=1)))
    handler(SimpleNamespace(chat=SimpleNamespace(id=2)))

    assert calls == [1]
    assert client.bot.sent[0][0] == 2
    assert not client.dbs.exists(2)


def test_open_registration_lets_new_chats_in(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    calls = []
    client._guard(lambda message: calls.append(message.chat.id))(SimpleNamespace(chat=SimpleNamespace(id=2)))
    assert calls == [2]


def click(client, chat_id, data):
    answers = []
    client.bot.answer_callback_query = lambda call_id, text: answers.append(text)
    client.bot.edits = []
    client.bot.edit_message_reply_markup = lambda c, m, reply_markup: client.bot.edits.append(reply_markup)
    client.bot.edit_message_text = lambda text, c, m: client.bot.edits.append(text)
    message = SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=7, reply_markup=None)
    client._handle_button(SimpleNamespace(id="c", data=data, message=message))
    return answers[0]


def seed_list(client, chat_id, count):
    db = client.dbs.open(chat_id)
    db["release_list"] = [{"release_id": str(40 + i), "artist": "A", "title": "T%s" % i} for i in range(count)]
    db.save()


def test_buttons_pause_and_unfollow(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    seed_list(client, 1, 2)

    assert "7 days" in click(client, 1, "pause:40")
    assert client.dbs.open(1)["release_list"][0]["paused_until"] > 0

    assert client.bot.edits[0].keyboard[0][0].text.startswith("⏸ Paused until")

    assert "Removed" in click(client, 1, "unfollow:41")
    assert [i["release_id"] for i in client.dbs.open(1)["release_list"]] == ["40"]
    assert client.bot.edits[0].keyboard[0][0].text == "✖ Unfollowed"

    assert "anymore" in click(client, 1, "unfollow:41")


def labels(markup):
    return [button.text for row in markup.keyboard for button in row]


def test_delete_list_pages_and_refreshes(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    seed_list(client, 1, 12)
    keyboard = client._delete_keyboard(client.dbs.open(1)["release_list"], 0)
    assert labels(keyboard)[:2] == ["✖ A - T0", "✖ A - T1"]
    assert labels(keyboard)[-2:] == ["1/2", "Next ›"]

    # removing from page 2 keeps page 2 shown, without the removed one
    assert click(client, 1, "del:51:1") == "Removed A - T11"
    assert labels(client.bot.edits[0]) == ["✖ A - T10", "‹ Prev", "2/2"]

    # page 2 emptied: back to the last page left
    click(client, 1, "del:50:1")
    assert labels(client.bot.edits[0])[-1] == "✖ A - T9"
    assert len(client.dbs.open(1)["release_list"]) == 10


def test_delete_last_release_empties_message(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    seed_list(client, 1, 1)
    click(client, 1, "del:40:0")
    assert client.bot.edits == ["Your following list is empty"]


def test_stats_admin_only(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    client.admin_chat_id = "999"
    client._handle_stats(SimpleNamespace(chat=SimpleNamespace(id=1)))
    assert client.bot.sent == []


def test_editions_report_pages_and_checkboxes(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    seed_list(client, 1, 1)
    db = client.dbs.open(1)
    db["editions_report"] = {"month": "2026-12", "title": "📀 New", "bot": "B", "page": 0, "message_id": 7,
                             "albums": [{"artist": "ดำสนิท", "title": "T%s." % i, "master_id": "7",
                                         "last_version": 200, "more": 0,
                                         "versions": [{"id": str(100 + i), "label": "LP"}]} for i in range(12)]}
    db.save()
    edits, answers, deleted = [], [], []
    client.bot.edit_message_text = lambda text, c, m, reply_markup, **k: edits.append((text, labels(reply_markup)))
    client.bot.answer_callback_query = lambda call_id, text: answers.append(text)
    client.bot.delete_message = lambda c, m: deleted.append(m)

    def press(data):
        message = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=7)
        client._handle_editions(SimpleNamespace(id="c", data=data, message=message))

    def tick(release_id):
        client._handle_start(SimpleNamespace(chat=SimpleNamespace(id=1), message_id=9,
                                             text="/start f%s" % release_id))

    def following():
        return [item["release_id"] for item in client.dbs.open(1)["release_list"]]

    press("editions:2026-12:1")
    text, buttons = edits[-1]
    assert "ดำสนิท - T5." in text and "T9." in text and "T4." not in text and "T10." not in text
    assert buttons == ["‹ Prev", "2/3", "Next ›"]

    # ticking redraws the page shown, and removes the "/start" it sent
    tick(106)
    assert following() == ["40", "106"] and deleted == [9]
    assert '?start=f106">☑ Following</a>' in edits[-1][0] and "T5." in edits[-1][0]
    tick(106)
    assert following() == ["40"] and '?start=f106">☐ Follow</a>' in edits[-1][0]

    # a pressing not in the latest report changes nothing
    tick(999)
    assert following() == ["40"] and "not in your latest report" in client.bot.sent[-1][1]

    press("editions:2026-11:1")
    assert "latest" in answers[-1]


def test_report_command_toggles(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    message = SimpleNamespace(chat=SimpleNamespace(id=1))
    assert not client.dbs.open(1).get("editions_enabled")
    client._handle_report(message)
    assert client.dbs.open(1)["editions_enabled"] is True and ": on." in client.bot.sent[-1][1]
    client._handle_report(message)
    assert client.dbs.open(1)["editions_enabled"] is False and ": off." in client.bot.sent[-1][1]
