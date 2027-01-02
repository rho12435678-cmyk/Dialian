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
        g.verification_level = discord.VerificationLevel.medium
        g.description = "예전 소개"
        g.fetch_roles = AsyncMock(return_value=g.roles)
        b.fetch_guild = AsyncMock(return_value=g)
        g.edit = AsyncMock(return_value=SimpleNamespace(verification_level=discord.VerificationLevel.medium))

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

    async def add_permalink(self):
        b, g = self.bot, self.guild
        from ddh.permalink import INVITE
        b.fetch_invite = AsyncMock(return_value=SimpleNamespace(code=INVITE, guild=g))
        await g.create_text_channel("🔗・영구링크-permalink", overwrites={
            self.roles["member"]: discord.PermissionOverwrite(view_channel=True),
            g.me: discord.PermissionOverwrite(view_channel=True, read_message_history=True,
                                             send_messages=True, mention_everyone=True)})

    async def test_preserve_manual_changes_permissions_links_components_and_ids(self):
        await self.add_permalink()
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
                         [("보관·스크립팅", self.legacy.id, True), ("GFX", 0, False), ("애니메이션", 0, False), ("모델링", 0, False)])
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
        updates = g.get_channel(await b.store.get(g.id, "channel:updates"))
        self.assertEqual(len(updates.messages), 1)
        self.assertFalse(updates.messages[0].content)
        for key in ("guide", "commission_panel"):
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

    async def test_new_intake_has_three_fields_and_rejects_stale_forms(self):
        for menu in (FieldSelect(), CommissionFieldSelect()):
            self.assertEqual([item.value for item in menu.options], ["gfx", "animation", "modeling"])
        for field in RETIRED_FIELDS:
            with self.assertRaises(UserError):
                validate_commission({"_field": field})
            with self.assertRaises(UserError):
                validate_payload("developer", {"_fields": ["gfx", field], "Roblox 사용자명·프로필": "x",
                                               "경력·도구·본인 담당 부분": "x"})
        for key in RETIRED_FIELDS:
            self.guild.roles.remove(self.roles["field:" + key])
        await provision(self.guild, self.bot.store, self.bot.settings)
        retired = {ORIGINAL_FIELD_ROLES[key] for key in RETIRED_FIELDS}
        self.assertFalse(any(r.name in retired for r in self.guild.roles))
        self.assertEqual([r for r in self.guild.roles if r.name == ORIGINAL_FIELD_ROLES["modeling"]],
                         [self.roles["field:modeling"]])

    async def test_old_commission_survives_without_a_new_review(self):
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
        self.assertIsNone(await b.store.commission_review(g.id, ticket["id"]))
        with self.assertRaisesRegex(UserError, "GFX"):
            await submit_review(b, g, channel, customer, 5, "좋아요")
        self.assertEqual(reviews.messages, [])

    async def test_studio_moderate_and_simpler_entry_only_after_owner_applies(self):
        from datetime import datetime, timedelta, timezone
        from ddh.verification import verify_member
        from ddh.views import RulesView
        b, g = self.bot, self.guild
        g.verification_level = discord.VerificationLevel.high
        channel = await g.create_text_channel("인증-verify")
        await b.store.set(g.id, "channel:verification", channel.id)
        control = RulesView(b)
        msg = await upsert_panel(channel, b.store, "verification",
            embed("DDH 멤버 인증", "계정 생성 후 7일 이상이어야 하며, Discord 규칙에 동의하세요."), view=control)
        fresh = g.member(82)
        fresh.created_at = datetime.now(timezone.utc) - timedelta(minutes=6)
        await self.run_focus(False)
        with self.assertRaises(UserError):
            await verify_member(b, g, fresh.id)
        self.assertIn("7일", msg.embeds[0].description)
        await self.run_focus()
        self.assertEqual([call.kwargs["verification_level"] for call in g.edit.await_args_list
                          if "verification_level" in call.kwargs], [discord.VerificationLevel.medium])
        self.assertIn("5분", msg.embeds[0].description)
        self.assertIs(msg.view, control)
        fresh.pending = True
        with self.assertRaises(UserError):
            await verify_member(b, g, fresh.id)
        fresh.pending = False
        self.assertTrue(await verify_member(b, g, fresh.id))
        newcomer = g.member(83)
        newcomer.created_at = datetime.now(timezone.utc) - timedelta(minutes=4)
        with self.assertRaisesRegex(UserError, "5분"):
            await verify_member(b, g, newcomer.id)
        newcomer.add_roles.assert_not_awaited()

    async def test_studio_categories_and_artists_preserve_custom_colours_and_order(self):
        from ddh.blueprint import STUDIO_CATEGORIES, FIELD_COLOURS
        b, g = self.bot, self.guild
        categories = {}
        for key, (old, new) in STUDIO_CATEGORIES.items():
            obj = g.get_channel(await b.store.get(g.id, "category:" + key))
            obj.name = old
            categories[key] = obj
        categories["jobs"].name = "맞춤 협업"
        gfx, animator = self.roles["field:gfx"], self.roles["field:animation"]
        gfx._colour, animator._colour = 0xF1C40F, 0x123456
        before = [(c.id, c.category_id, c.position, c.overwrites) for c in g.channels]
        await self.run_focus()
        self.assertEqual(before, [(c.id, c.category_id, c.position, c.overwrites) for c in g.channels])
        self.assertEqual(categories["jobs"].name, "맞춤 협업")
        self.assertEqual(categories["community"].name, STUDIO_CATEGORIES["community"][1])
        self.assertEqual(gfx.colour.value, FIELD_COLOURS["gfx"])
        self.assertEqual(animator.colour.value, 0x123456)

    async def test_focus_preserves_owner_announcement_pause(self):
        from ddh.updates import RELEASE_NOTICES_KEY
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, False)
        await self.run_focus()
        self.assertIs(await self.bot.store.get(self.guild.id, RELEASE_NOTICES_KEY), False)

    async def test_owner_command_posts_full_notice_once_and_only_after_success(self):
        from ddh.focus import reform
        from ddh.showcase import install_showcase
        from ddh.updates import RELEASE_NOTICES_KEY, publish_release
        b, g = self.bot, self.guild
        await install_showcase(b, g)
        await self.add_permalink()
        interaction = SimpleNamespace(client=b, guild=g, user=g.member(g.owner_id),
                                      response=SimpleNamespace(defer=AsyncMock()))
        await b.store.set(g.id, RELEASE_NOTICES_KEY, True)
        self.assertFalse(await publish_release(b, g))
        updates = self.channels["updates"]
        denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
        with patch("ddh.focus.reply", new_callable=AsyncMock):
            with patch.object(self.channels["guide"], "edit", side_effect=denied):
                await reform.callback(interaction, apply=True)
            self.assertFalse(await publish_release(b, g))
            self.assertEqual(updates.messages, [])
            await reform.callback(interaction, apply=True)
            await reform.callback(interaction, apply=True)
        self.assertEqual(len(updates.messages), 1)
        message = updates.messages[0]
        self.assertFalse(message.content)
        card = message.embeds[0]
        self.assertEqual(len(card.fields), 4)
        self.assertLess(len(card), 6000)
        self.assertTrue(all(not f.inline and len(f.value) <= 1024 for f in card.fields))
        self.assertIn(self.channels["commission_panel"].mention, card.fields[0].value)
        self.assertIn("독점", card.fields[1].value)
        self.assertIn("판매종료", card.fields[3].value)

    async def test_queued_legacy_reviews_are_preserved_and_not_posted(self):
        from ddh.reviews import recover_reviews
        b, g = self.bot, self.guild
        dest = await configure_reviews(b, g)
        ticket = await b.store.reserve(g.id, 91, "commission", {"_field": "ui"}, assigned_id=92)
        await b.store.request_review(g.id, ticket)
        await b.store.submit_review(g.id, ticket["id"], 4, "보존", dest.id)
        await recover_reviews(b, g)
        self.assertEqual(await b.store.pending_reviews(g.id), [])
        saved = await b.store.commission_review(g.id, ticket["id"])
        self.assertEqual(saved["body"], "보존")
        self.assertIsNone(saved["published_at"])
        self.assertFalse(dest.messages)

    async def test_directory_hides_staff_controls_and_links_every_registered_command(self):
        from ddh.directory import directory_embed, split_commands
        from ddh.bot import DDHCommands
        ids = {"운영": 123, "ddh": 234, "분야개편": 345}
        member = str(directory_embed(ids).to_dict())
        self.assertIn("</ddh review:234>", member)
        self.assertNotIn("운영 check", member)
        self.assertNotIn("ddh assign", member)
        self.assertNotIn("ddh close", member)
        self.assertIn("ddh complete", str(directory_embed(ids, creator=True).to_dict()))
        owner = str(directory_embed(ids, owner=True).to_dict())
        for part in split_commands(DDHCommands(self.bot)):
            for cmd in part.commands:
                self.assertIn(f"</{cmd.qualified_name}:{ids[part.name]}>", owner)
        self.assertNotIn("초대복구", owner)
