import datetime
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Message, MessageEntity, Update, User

import bot
import storage

TOKEN = "123456:abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"
USER_ID = 101


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", str(tmp_path / "test.db"))
    storage.init_db()
    yield


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "SendMessage":
            return Message(
                message_id=len(self.calls),
                date=datetime.datetime.now(),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        if name == "EditMessageText":
            return Message(
                message_id=1,
                date=datetime.datetime.now(),
                chat=Chat(id=USER_ID, type="private"),
                text=method.text,
            )
        if name in ("AnswerCallbackQuery", "DeleteMessage"):
            return True
        if name == "GetMe":
            return User(id=bot.id, is_bot=True, first_name="Test", username="test_bot")
        raise RuntimeError(f"unexpected method {name}")


class Harness:
    def __init__(self, bot_instance, dp, session, user_id=USER_ID):
        self.bot = bot_instance
        self.dp = dp
        self.session = session
        self.user_id = user_id
        self._seq = 0
        self.key = StorageKey(bot_id=bot_instance.id, chat_id=user_id, user_id=user_id)

    async def send(self, text):
        self._seq += 1
        entities = None
        if text.startswith("/"):
            entities = [MessageEntity(type="bot_command", offset=0, length=len(text.split()[0]))]
        msg = Message(
            message_id=self._seq,
            date=datetime.datetime.now(),
            chat=Chat(id=self.user_id, type="private"),
            from_user=User(id=self.user_id, is_bot=False, first_name="U"),
            text=text,
            entities=entities,
        )
        self.session.calls.clear()
        await self.dp.feed_update(
            self.bot, Update(update_id=self._seq, message=msg)
        )
        return list(self.session.calls)

    async def click(self, data):
        self._seq += 1
        msg = Message(
            message_id=self._seq,
            date=datetime.datetime.now(),
            chat=Chat(id=self.user_id, type="private"),
            text="old",
        )
        cb = CallbackQuery(
            id=str(self._seq),
            from_user=User(id=self.user_id, is_bot=False, first_name="U"),
            chat_instance="ci",
            data=data,
            message=msg,
        )
        self.session.calls.clear()
        await self.dp.feed_update(
            self.bot, Update(update_id=self._seq, callback_query=cb)
        )
        return list(self.session.calls)

    async def state(self):
        return await self.dp.storage.get_state(self.key)

    async def data(self):
        return await self.dp.storage.get_data(self.key)


def sent_text(calls):
    """Текст последнего отправленного или отредактированного сообщения."""
    for call in reversed(calls):
        if type(call).__name__ in ("SendMessage", "EditMessageText"):
            return call.text
    return None


def last_call(calls, name):
    for call in reversed(calls):
        if type(call).__name__ == name:
            return call
    return None


@pytest_asyncio.fixture
async def tg():
    session = FakeSession()
    bot_instance = Bot(
        token=TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN),
    )
    bot.dp.fsm.storage = MemoryStorage()
    await bot.dp.emit_startup()
    try:
        yield Harness(bot_instance, bot.dp, session)
    finally:
        await session.close()
