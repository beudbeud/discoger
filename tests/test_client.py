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
    client._handle_button(SimpleNamespace(id="c", data=data, message=SimpleNamespace(chat=SimpleNamespace(id=chat_id))))
    return answers[0]


def test_buttons_pause_and_unfollow(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    db = client.dbs.open(1)
    db["release_list"] = [{"release_id": "42"}, {"release_id": "43"}]
    db.save()

    assert "7 days" in click(client, 1, "pause:42")
    assert client.dbs.open(1)["release_list"][0]["paused_until"] > 0

    assert "Removed" in click(client, 1, "unfollow:43")
    assert [i["release_id"] for i in client.dbs.open(1)["release_list"]] == ["42"]

    assert "anymore" in click(client, 1, "unfollow:43")


def test_stats_admin_only(tmp_path):
    client = make_client(tmp_path, allow_registration=True)
    client.admin_chat_id = "999"
    client._handle_stats(SimpleNamespace(chat=SimpleNamespace(id=1)))
    assert client.bot.sent == []
