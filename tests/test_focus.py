import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from config import Settings
from ddh.blueprint import DESCRIPTION, ORIGINAL_FIELD_ROLES, RETIRED_FIELDS
from ddh.bot import Dialian
from ddh.commission_views import CommissionFieldSelect
from ddh.commissions import progress, validate_commission
from ddh.content import embed, upsert_panel
from ddh.focus import KEY, OLD_TOPICS, plan_focus
from ddh.reviews import configure_reviews, submit_review
from ddh.server import UserError, provision, roles_for
from ddh.tickets import validate_payload
from ddh.views import FieldSelect, SupportView
from fakes import Guild


class FocusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        g = self.guild = Guild()
        b = self.bot = Dialian(Settings("test", g.id, Path(tmp.name) / "test.db"))
        self.addAsyncCleanup(b.close)
        await b.store.initialize()
        await provision(g, b.store, b.settings)
        await b.store.set(g.id, "setup_complete", True)
        self.roles = await roles_for(g, b.store)
        for key, name in ORIGINAL_FIELD_ROLES.items():
            if key in RETIRED_FIELDS:
                role = g.make_role(name)
                self.roles["field:" + key] = role
                await b.store.set(g.id, "role:field:" + key, role.id)
            else:
                self.roles["field:" + key].name = name
        self.channels = {key: g.get_channel(await b.store.get(g.id, "channel:" + key)) for key in OLD_TOPICS}
        for key, topic in OLD_TOPICS.items():
            self.channels[key].topic = topic
        q = self.channels["questions"]
        q.name = "질문-question"
        q.topic += "\n이전 대화 기록: <#123>"
        self.legacy = discord.ForumTag(name="스크립팅")
        self.legacy.id = 999999
        q._available_tags = {self.legacy.id: self.legacy}
        self.support = await upsert_panel(self.channels["support_panel"], b.store, "support",
            embed("문의", "**개발자 신청** — 분야 선택 후 작업물을 첨부하세요.\n직접 작성한 정책"),
            view=SupportView(b))
        g.description = "예전 소개"
        g.fetch_roles = AsyncMock(return_value=g.roles)
        b.fetch_guild = AsyncMock(return_value=g)
        g.edit = AsyncMock()

    async def run_focus(self, apply=True):
        return await plan_focus(self.bot, self.guild, self.guild.owner_id, apply=apply)

    async def test_only_current_owner_in_target_guild_and_preview_is_read_only(self):
        b, g = self.bot, self.guild
        before = await b.store.settings(g.id)
        admin = g.member(77, [self.roles["admin"]], admin=True)
        with self.assertRaises(UserError):
            await plan_focus(b, g, admin.id, apply=True)
        with self.assertRaises(UserError):
            await plan_focus(b, Guild(g.id + 1), g.owner_id, apply=True)
        preview = await self.run_focus(False)
        self.assertIn(DESCRIPTION, preview)
        self.assertIn("보관・", preview)
        self.assertEqual(self.channels["questions"].name, "질문-question")
        self.assertEqual(self.roles["field:ui"].name, ORIGINAL_FIELD_ROLES["ui"])
        self.assertEqual(before, await b.store.settings(g.id))
        b.fetch_guild.return_value = SimpleNamespace(owner_id=77)
        with self.assertRaises(UserError):
            await self.run_focus()
        g.edit.assert_not_awaited()

    async def test_preserve_manual_changes_permissions_links_components_and_ids(self):
        b, g = self.bot, self.guild
        gfx = self.roles["field:gfx"]
        gfx.name = "직접 만든 GFX 역할"
        self.channels["hiring"].topic = "별도 운영 정책"
        unrelated = await g.create_text_channel("질문-question")
        ids = [c.id for c in g.channels], [r.id for r in g.roles]
        policy = {c.id: c.overwrites for c in g.channels}
        view = self.support.view
        q = self.channels["questions"]
        with patch.object(q, "edit", wraps=q.edit) as edit:
            report = await self.run_focus()
            tags = edit.call_args.kwargs["available_tags"]
        self.assertIn("개편 완료", report)
        self.assertEqual([(t.name, t.id, t.moderated) for t in tags],
                         [("보관·스크립팅", self.legacy.id, True), ("GFX", 0, False), ("애니메이션", 0, False)])
        self.assertEqual(self.legacy.name, "스크립팅")
        self.assertEqual(q.name, "배움과질문-learning")
        self.assertIn("<#123>", q.topic)
        self.assertEqual(unrelated.name, "질문-question")
        self.assertIn("GFX", self.support.embeds[0].description)
        self.assertIn("직접 작성한 정책", self.support.embeds[0].description)
        self.assertIs(self.support.view, view)
        self.assertEqual(self.channels["hiring"].topic, "별도 운영 정책")
        self.assertEqual(gfx.name, "직접 만든 GFX 역할")
        self.assertTrue(self.roles["field:ui"].name.startswith("보관・"))
        self.assertEqual(ids, ([c.id for c in g.channels], [r.id for r in g.roles]))
        self.assertEqual(policy, {c.id: c.overwrites for c in g.channels})
        self.assertEqual(g.edit.call_args.kwargs["description"], DESCRIPTION)
        q.name = "소유자가 수정한 이름"
        await self.run_focus()
        with (patch.object(b, "get_guild", return_value=g), patch("ddh.bot.publish_due", new_callable=AsyncMock),
              patch.object(b.operations, "catch_up", new_callable=AsyncMock)):
            await b.on_ready()
            await b.maintenance_once()
        g.edit.assert_awaited_once()
        self.assertEqual(q.name, "소유자가 수정한 이름")
        for key in ("guide", "updates", "commission_panel"):
            self.assertEqual(g.get_channel(await b.store.get(g.id, "channel:" + key)).messages, [])

    async def test_preview_is_not_mutating_original_embed_and_counts_verified_artists(self):
        b, g = self.bot, self.guild
        old = "GFX·UI·복장·스크립팅·VFX·빌딩·모델링·애니메이션"
        card = embed("가이드", "DDH")
        card.add_field(name="② 개발자 찾기 · 작품 알리기", value=old)
        msg = await upsert_panel(self.channels["guide"], b.store, "guide", card)
        g.member(101, [self.roles["member"], self.roles["field:gfx"]])
        g.member(102, [self.roles["field:gfx"]])
        self.assertIn("GFX 1명", await self.run_focus(False))
        self.assertEqual(msg.embeds[0].fields[0].value, old)
        await self.run_focus()
        self.assertNotIn("스크립팅", msg.embeds[0].fields[0].value)
        self.assertIn("애니메이터", msg.embeds[0].fields[0].value)
        self.assertIn("GFX 1명", await self.run_focus(False))

    async def test_duplicate_links_abort_before_any_change(self):
        await self.bot.store.set(self.guild.id, "channel:general", self.channels["hiring"].id)
        with self.assertRaisesRegex(UserError, "중복"):
            await self.run_focus()
        self.guild.edit.assert_not_awaited()
        self.assertEqual(self.roles["field:gfx"].name, ORIGINAL_FIELD_ROLES["gfx"])

    async def test_retry_only_failed_edits_and_never_recreate_deleted_panels(self):
        await self.support.delete()
        denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
        with patch.object(self.channels["guide"], "edit", side_effect=denied):
            self.assertIn("미적용", await self.run_focus())
        self.assertFalse(await self.bot.store.get(self.guild.id, KEY))
        self.guild.description = "직접 변경"
        self.assertIn("개편 완료", await self.run_focus())
        self.guild.edit.assert_awaited_once()
        self.assertEqual(self.channels["support_panel"].messages, [])

    async def test_new_intake_has_only_two_fields_and_rejects_stale_forms(self):
        for menu in (FieldSelect(), CommissionFieldSelect()):
            self.assertEqual([item.value for item in menu.options], ["gfx", "animation"])
        for field in RETIRED_FIELDS:
            with self.assertRaises(UserError):
                validate_commission({"_field": field})
            with self.assertRaises(UserError):
                validate_payload("developer", {"_fields": ["gfx", field], "Roblox 사용자명·프로필": "x",
                                               "경력·도구·본인 담당 부분": "x"})
        for key in RETIRED_FIELDS:
            self.guild.roles.remove(self.roles["field:" + key])
        await provision(self.guild, self.bot.store, self.bot.settings)
        self.assertFalse(any(r.name in ORIGINAL_FIELD_ROLES.values() for r in self.guild.roles
                             if r not in [self.roles["field:gfx"], self.roles["field:animation"]]))

    async def test_old_commission_recovery_delivery_and_review_survive(self):
        b, g = self.bot, self.guild
        reviews = await configure_reviews(b, g)
        customer = g.member(80, [self.roles["member"]])
        dev = g.member(81, [self.roles["member"], self.roles["field:ui"]])
        ticket = await b.store.reserve(g.id, customer.id, "commission", {"_field": "ui"}, assigned_id=dev.id)
        await self.run_focus()
        await b.tickets.recover(g)
        row = await b.store.ticket(ticket["id"], g.id)
        channel = g.get_channel(row["channel_id"])
        self.assertTrue(channel.permissions_for(dev).view_channel)
        await progress(b, g, channel, dev, "delivered")
        await submit_review(b, g, channel, customer, 5, "좋아요")
        self.assertIn("UI", reviews.messages[0].embeds[0].title)
