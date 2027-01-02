import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord

from ddh.bot import DDHCommands
from ddh.contest import Contest, DAY, KEY, WEEK, change, listing, new_round, phase, results
from ddh.server import UserError
from ddh.store import Store


class ContestRules(unittest.TestCase):
    def setUp(self):
        self.s = new_round({}, 0)
        for uid in (1, 2):
            change(self.s, 0, uid, "GFX 출품", field="gfx", thread=100+uid)
        change(self.s, 0, 1, "애니메이션 출품", field="animation", thread=103)

    def test_modeling_is_scored_independently(self):
        change(self.s, 0, 1, "모델링 출품", field="modeling", thread=104)
        for entry in ("1", "3", "4"):
            change(self.s, 5*DAY, 4, "투표", entry=entry)
        self.assertEqual(len(self.s["votes"]), 3)
        self.assertIn("🏆 **모델링** · 1표", results(self.s, NS(id=1), self.s["entries"]))

    def test_boundaries(self):
        self.assertEqual([phase(self.s, t) for t in (5*DAY-1, 5*DAY, WEEK-1, WEEK)],
                         ["open", "vote", "vote", "end"])
        for t in (0, WEEK):
            with self.assertRaises(UserError):
                change(self.s, t, 3, "투표", entry="1")
        with self.assertRaises(UserError):
            change(self.s, 5*DAY, 1, "출품 취소", entry="1")

    def test_ownership_unique_and_withdraw(self):
        for uid, thread in [(1, 200), (3, 101)]:
            with self.assertRaises(UserError):
                change(self.s, 0, uid, "GFX 출품", field="gfx", thread=thread)
        with self.assertRaises(UserError):
            change(self.s, 1, 2, "출품 취소", entry="1")
        change(self.s, 1, 1, "출품 취소", entry="1")
        self.assertNotIn("1", self.s["entries"])

    def test_vote_change_cancel_and_self(self):
        with self.assertRaises(UserError):
            change(self.s, 6*DAY, 1, "투표", entry="1")
        for k in ("1", "2", "2", "3"):
            change(self.s, 6*DAY, 4, "투표", entry=k)
        self.assertEqual(self.s["votes"], {"4:gfx": "2", "4:animation": "3"})
        change(self.s, 6*DAY, 4, "투표 취소", entry="2")
        self.assertEqual(self.s["votes"], {"4:animation": "3"})

    def test_tie_zero_deleted(self):
        for k in ("1", "2"):
            change(self.s, 6*DAY, 10+int(k), "투표", entry=k)
        text = str(results(self.s, NS(id=5), self.s["entries"]))
        self.assertIn("공동 수상", text)
        self.assertIn("득표작 없음", text)
        self.assertNotIn("<@1>", str(results(self.s, NS(id=5), {"2"})))

    def test_pagination(self):
        for i in range(4, 15):
            change(self.s, 0, i, "GFX 출품", field="gfx", thread=100+i)
        self.assertIn("#11 ", listing(self.s, NS(id=5), 0, 2))
        with self.assertRaises(UserError):
            listing(self.s, NS(id=5), 0, 3)


class Weekly(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name)/"contest.db")
        await self.store.initialize()
        await self.store.set(5, "setup_complete", True)
        self.bot = NS(store=self.store, settings=NS(guild_id=5))
        self.c = Contest(self.bot)
        self.g = NS(id=5, owner_id=22, me=NS(id=9))
        self.chat = NS(send=AsyncMock())
        self.forum = NS(id=12, mention="<#12>")
        self.c.channels = AsyncMock(return_value=(self.chat, self.forum))
        timer = patch("ddh.contest.time", Mock())
        self.clock = timer.start()
        self.addCleanup(timer.stop)
        self.clock.time.return_value = 100

    async def test_owner_start_and_empty_week(self):
        await self.c.tick(self.g)
        self.assertIn("준비 중", await self.c.manage(self.g, "조회"))
        self.chat.send.assert_not_awaited()
        self.c.channels.assert_not_awaited()
        await asyncio.gather(*(self.c.manage(self.g, "시작") for _ in range(2)))
        self.clock.time.return_value += 5*DAY
        await self.c.tick(self.g)
        self.chat.send.assert_awaited_once()
        self.clock.time.return_value += 2*DAY
        await self.c.tick(self.g)
        self.assertEqual(self.chat.send.await_count, 2)
        await self.c.manage(self.g, "중지")
        self.clock.time.return_value += WEEK
        await self.c.tick(self.g)
        self.assertEqual(self.chat.send.await_count, 2)

    async def test_owner_check(self):
        cmd = DDHCommands(self.bot)
        with self.assertRaises(UserError):
            await cmd.weekly.callback(cmd, NS(guild=self.g, user=NS(id=23)), "시작")

    async def test_submission_and_rollover(self):
        await self.c.manage(self.g, "시작")
        role = NS(is_default=lambda: False, managed=False)
        self.g.get_role = lambda x: role
        self.forum.permissions_for = lambda u: NS(view_channel=True)
        thread = Mock(spec=discord.Thread, parent_id=12, owner_id=1, locked=False, id=111)
        thread.is_private.return_value = False
        thread.created_at.timestamp.return_value = 101
        it = NS(guild=self.g, user=NS(id=1, roles=[], bot=False), channel=thread)
        with patch("ddh.contest.channel_for", AsyncMock(return_value=self.forum)):
            with self.assertRaises(UserError):
                await self.c.member(it, "GFX 출품", None, 1)
            it.user.roles = [role]
            await self.c.member(it, "GFX 출품", None, 1)
            self.clock.time.return_value += 5*DAY
            await self.c.tick(self.g)
            it.user.id = 2
            await self.c.member(it, "투표", 1, 1)
        self.g.fetch_channel = AsyncMock(return_value=thread)
        self.clock.time.return_value += 2*DAY
        await self.c.tick(self.g)
        await self.c.tick(self.g)
        self.assertEqual(self.chat.send.await_count, 4)
        self.assertIn("1표", self.chat.send.await_args_list[2].kwargs["embed"].description)
        state = await self.store.get(5, KEY)
        self.assertEqual((state["number"], state["entries"], state["votes"]), (2, {}, {}))

    async def test_restart_pending_message(self):
        self.chat.send.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.c.manage(self.g, "시작")
        async def history(**kwargs):
            yield NS(author=self.g.me, embeds=[self.chat.send.await_args.kwargs["embed"]])
        self.chat.history = history
        restarted = Contest(self.bot)
        restarted.channels = self.c.channels
        await restarted.tick(self.g)
        await restarted.tick(self.g)
        self.chat.send.assert_awaited_once()

    async def test_stop_before_first_tick_survives_restart(self):
        await self.c.manage(self.g, "중지")
        restarted = Contest(self.bot)
        restarted.channels = self.c.channels
        await restarted.tick(self.g)
        self.chat.send.assert_not_awaited()
        await restarted.manage(self.g, "시작")
        self.chat.send.assert_awaited_once()

    async def test_owner_start_waits_for_setup_and_channels(self):
        await self.store.set(5, "setup_complete", False)
        with self.assertRaises(UserError):
            await self.c.manage(self.g, "시작")
        self.c.channels.assert_not_awaited()
        await self.store.set(5, "setup_complete", True)
        self.c.channels.side_effect = UserError("missing")
        with self.assertRaises(UserError):
            await self.c.manage(self.g, "시작")
        self.assertIsNone(await self.store.get(5, KEY))
        self.c.channels.side_effect = None
        await asyncio.gather(self.c.tick(self.g), self.c.tick(self.g))
        self.chat.send.assert_not_awaited()

    async def test_legacy_auto_round_stays_dormant_until_owner_starts(self):
        legacy = new_round({}, 100)
        del legacy["owner_started"]
        legacy["entries"]["1"] = dict(author=1, field="gfx", thread=101)
        legacy["serial"] = 1
        await self.store.set(5, KEY, legacy)
        self.clock.time.return_value += WEEK * 3
        await self.c.tick(self.g)
        self.assertIn("준비 중", await self.c.manage(self.g, "조회"))
        with self.assertRaisesRegex(UserError, "준비 중"):
            await self.c.member(NS(guild=self.g, user=NS(id=1)), "목록", None, 1)
        self.c.channels.assert_not_awaited()
        self.assertEqual(await self.store.get(5, KEY), legacy)
        await self.c.manage(self.g, "시작")
        self.chat.send.assert_awaited_once()
        for i in range(3):
            self.clock.time.return_value += WEEK
            restarted = Contest(self.bot)
            restarted.channels = self.c.channels
            await restarted.tick(self.g)
            await restarted.tick(self.g)
            self.assertEqual(self.chat.send.await_count, i+2)
