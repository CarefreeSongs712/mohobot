"""`/forget` 参数校验回归，不接触真实会话数据。"""

import unittest

from mohobot.interceptors.command_handler import CommandHandler
from mohobot.models.onebot import PrivateMessageEvent, Sender


class _ContextManager:
    def __init__(self):
        self.calls = []

    async def forget_last_n(self, bot_id, chat_type, chat_id, count):
        self.calls.append((bot_id, chat_type, chat_id, count))
        return count


def _event():
    return PrivateMessageEvent(
        time=0,
        self_id=1,
        post_type="message",
        message_type="private",
        message_id=1,
        user_id=1001,
        sender=Sender(user_id=1001),
        message="/forget",
    )


class ForgetCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context_manager = _ContextManager()
        self.handler = CommandHandler(
            context_manager=self.context_manager,
            llm_service=None,
            ws_server=None,
        )

    async def test_invalid_integer_formats_return_usage_without_deleting(self):
        for value in ("abc", "1.5"):
            with self.subTest(value=value):
                reply = await self.handler._cmd_forget(
                    "bot_001", _event(), [value],
                )
                self.assertEqual(reply, "请输入正整数，例如 /forget 2。")
                self.assertEqual(self.context_manager.calls, [])

    async def test_non_positive_values_return_usage_without_deleting(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                reply = await self.handler._cmd_forget(
                    "bot_001", _event(), [value],
                )
                self.assertEqual(reply, "请输入正整数，例如 /forget 2。")
                self.assertEqual(self.context_manager.calls, [])

    async def test_no_argument_keeps_default_of_one(self):
        reply = await self.handler._cmd_forget("bot_001", _event(), [])

        self.assertEqual(reply, "已删除最近 1 条对话记录。")
        self.assertEqual(
            self.context_manager.calls,
            [("bot_001", "private", "1001", 1)],
        )

    async def test_positive_integer_is_forwarded(self):
        reply = await self.handler._cmd_forget("bot_001", _event(), ["2"])

        self.assertEqual(reply, "已删除最近 2 条对话记录。")
        self.assertEqual(
            self.context_manager.calls,
            [("bot_001", "private", "1001", 2)],
        )


if __name__ == "__main__":
    unittest.main()
