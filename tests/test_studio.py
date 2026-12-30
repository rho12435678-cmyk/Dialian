import asyncio
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from config import Settings
from ddh.blueprint import DESCRIPTION, ICONS_KEY, LEGACY_DESCRIPTION, ORIGINAL_FIELD_ROLES, RETIRED_FIELDS
from ddh.bot import DDHCommands, Dialian
from ddh.commission_views import CommissionActions, CommissionDeveloperSelect, open_transfer
from ddh.commissions import assign, form_labels, progress, quote, save_account, transfer_snapshot
from ddh.content import GUIDE_INTRO, START_HERE, publish_guide
from ddh.participation import report
from ddh.server import UserError, provision, roles_for
from ddh.studio import BUTTON, StudioConfirm, apply_studio, inspect_studio, show_studio, welcome, WelcomeConfirm
from fakes import Guild, Role


async def empty(*args, **kwargs):
    for _ in ():
        yield _


class StudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        g = self.g = Guild()
        b = self.b = Dialian(Settings("test", g.id, Path(temp.name) / "bot.db"))
        self.addAsyncCleanup(b.close)
        await b.store.initialize()
        await provision(g, b.store, b.settings)
        await b.store.set(g.id, "setup_complete", True)
        g.description = LEGACY_DESCRIPTION
        g.me.bot = True
        g.fetch_roles = AsyncMock(return_value=g.roles)
        g.active_threads = AsyncMock(return_value=[])
        b.fetch_guild = AsyncMock(return_value=g)
        r = self.r = await roles_for(g, b.store)
        self.owner = g.member(g.owner_id, admin=True)
        self.staff = g.member(42, [r["staff"]])
        self.customer = g.member(43, [r["member"]])
        self.a, self.z = [g.member(i, [r["member"], r["field:gfx"]]) for i in (44, 45)]
        self.anim = g.member(46, [r["member"], r["field:animation"]])
        self.old = {}
        for key in RETIRED_FIELDS:
            role = self.old[key] = g.make_role("보관・" + ORIGINAL_FIELD_ROLES[key])
            await b.store.set(g.id, "role:field:" + key, role.id)
        self.guide = await publish_guide(b, g)
        self.state = await self.b.store.settings(g.id)
        self.chat = g.get_channel(self.state["channel:general"])

    async def preview(self):
        return (await inspect_studio(self.b, self.g, self.g.owner_id))[0]

    def interaction(self, user, channel):
        return SimpleNamespace(guild=self.g, channel=channel, channel_id=channel.id, user=user,
                               followup=SimpleNamespace(send=AsyncMock()),
                               response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock(), is_done=lambda: True),
                               edit_original_response=AsyncMock())

    async def ticket(self, field="gfx"):
        return await self.b.tickets.create(self.g, self.customer, "commission", {
            "_developer": self.a.id if field == "gfx" else self.anim.id, "_field": field,
            **{label: "brief" for label in form_labels(field)}})

    async def test_owner_can_update_just_the_guide_without_touching_another_bot_message(self):
        g, b = self.g, self.b
        channel = self.guide.channel
        unrelated = await channel.send(embed=discord.Embed(title="보존"))
        await b.store.set(g.id, "message:guide", unrelated.id)
        self.guide.embeds[0].description = "기존 가이드"
        commands = DDHCommands(b)
        with self.assertRaises(UserError):
            await commands.panels.callback(commands, self.interaction(self.staff, self.chat), guide_only=True)
        self.assertEqual(self.guide.embeds[0].description, "기존 가이드")
        with patch("ddh.bot.publish_panels", new_callable=AsyncMock) as bulk:
            await commands.panels.callback(commands, self.interaction(self.owner, self.chat), guide_only=True)
            bulk.assert_not_awaited()
        self.assertEqual(channel.messages, [self.guide, unrelated])
        self.assertEqual(unrelated.embeds[0].title, "보존")
        self.assertEqual(self.guide.embeds[0].description, GUIDE_INTRO)
        self.assertEqual(await b.store.get(g.id, "message:guide"), self.guide.id)
        self.assertFalse(self.guide.content)

    async def test_preview_does_not_write_or_ping_and_requires_live_owner(self):
        with self.assertRaises(UserError):
            await inspect_studio(self.b, self.g, self.staff.id)
        self.b.fetch_guild.return_value = SimpleNamespace(owner_id=99)
        with self.assertRaises(UserError):
            await self.preview()
        self.b.fetch_guild.return_value = self.g
        i = self.interaction(self.owner, self.chat)
        with patch.object(discord.ForumChannel, "archived_threads", empty):
            await show_studio(self.b, i)
        self.assertIsInstance(i.followup.send.await_args.kwargs["view"], StudioConfirm)
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertEqual(self.state, await self.b.store.settings(self.g.id))
        self.assertEqual(self.chat.name, "채팅-chat")

    async def test_apply_scoped_icons_actions_roles_and_no_repeat(self):
        g, b = self.g, self.b
        channel = await self.ticket()
        panel = channel.messages[1]
        panel.view = None
        manual = await g.create_text_channel("자료실", category=self.chat.category)
        untracked = await g.create_text_channel("별도")
        already = await g.create_text_channel("🎨・작업", category=self.chat.category)
        original = {c.id: (c.category_id, c.overwrites) for c in g.channels}
        plan = await self.preview()
        self.assertEqual(set(plan.remove), {r.id for r in self.old.values()})
        self.assertEqual(plan.renames[self.chat.id][1], "💬・채팅-chat")
        self.assertIn("영구 삭제", plan.summary())

        async def delete(role, **kwargs):
            g.roles.remove(role)

        with patch.object(Role, "delete", delete), patch.object(g, "edit", wraps=g.edit) as edit_guild:
            result = await apply_studio(b, g, g.owner_id, plan)
        self.assertNotIn("미적용", result)
        self.assertTrue(all(role in g.roles for role in self.r.values()))
        self.assertTrue(all(role not in g.roles for role in self.old.values()))
        self.assertEqual(channel.name, "🎨・gfx-0001")
        self.assertEqual(manual.name, "📂・자료실")
        self.assertEqual(untracked.name, "별도")
        self.assertEqual(already.name, "🎨・작업")
        self.assertTrue(any(c.custom_id == BUTTON for c in panel.view.children))
        self.assertEqual(original, {c.id: (c.category_id, c.overwrites) for c in g.channels})
        self.assertEqual(edit_guild.await_args.kwargs["description"], DESCRIPTION)
        self.assertEqual(self.guide.embeds[0].description, GUIDE_INTRO)
        self.assertEqual([f.name for f in self.guide.embeds[0].fields].count(START_HERE), 1)
        self.assertFalse((await self.preview()).renames)
        self.assertFalse((await self.preview()).remove)
        self.assertFalse(g.get_channel(self.state["channel:announcements"]).messages)
        await b.tickets.close(g, channel, self.staff)
        self.customer = g.member(97, [self.r["member"]])
        self.assertTrue((await self.ticket("animation")).name.startswith("🎞️・animation-"))

    async def test_busy_changed_privileged_or_mislinked_roles_retained(self):
        g = self.g
        await self.b.store.reserve(g.id, self.customer.id, "commission", {"_field": "ui"})
        self.old["modeling"].name = "운영자가 재사용"
        await self.old["vfx"].edit(permissions=discord.Permissions(manage_channels=True))
        await self.b.store.set(g.id, "role:field:scripting", self.r["field:gfx"].id)
        await self.chat.set_permissions(self.old["building"], overwrite=discord.PermissionOverwrite(send_messages=True))
        plan = await self.preview()
        self.assertEqual(list(plan.remove), [self.old["clothing"].id])
        await self.a.add_roles(self.old["clothing"])
        with self.assertRaises(UserError):
            await apply_studio(self.b, g, g.owner_id, plan)
        self.assertEqual(self.chat.name, "채팅-chat")

    async def test_open_request_between_preview_and_click_aborts(self):
        plan = await self.preview()
        await self.b.store.reserve(self.g.id, self.customer.id, "commission", {"_field": "building"})
        with self.assertRaises(UserError):
            await apply_studio(self.b, self.g, self.g.owner_id, plan)

    async def test_owner_post_no_duplicate_no_role_ping(self):
        g, b = self.g, self.b
        await b.store.set(g.id, ICONS_KEY, True)
        news, card = await welcome(b, g)
        v = WelcomeConfirm(b, news.id, card)
        with self.assertRaises(UserError):
            await v.publish.callback(self.interaction(self.staff, news))
        await v.publish.callback(self.interaction(self.owner, news))
        with self.assertRaises(UserError):
            await v.publish.callback(self.interaction(self.owner, news))
        self.assertEqual(len(news.messages), 1)
        self.assertFalse(news.messages[0].content)
        self.assertIn("착지", str(news.messages[0].embeds[0].to_dict()))

    async def test_activity_counts_members_without_ticket_contents(self):
        now = discord.utils.utcnow()

        async def messages(**kw):
            for m, days in [(self.a, 0), (self.a, 2), (self.z, 1), (self.g.me, 0)]:
                yield SimpleNamespace(author=m, webhook_id=None, is_system=lambda: False,
                                      created_at=now - timedelta(days=days))
        self.chat.history = messages
        self.g.active_threads.return_value = [SimpleNamespace(parent_id=self.state["channel:questions"],
            owner_id=self.a.id, id=100, created_at=now, history=messages)]
        with patch.object(discord.ForumChannel, "archived_threads", empty):
            text = await report(self.g, self.state, {r.id: r for r in self.g.roles}, self.g.members.values())
        self.assertIn("참여 2명 · 이틀 이상 참여 1명", text)
        self.assertIn("질문 1건 중 다른 멤버의 답글 미확인 0건", text)
        self.assertIn("GFX 2명 / 애니메이션 1명", text)
        self.assertNotIn(self.a.name, text)

    async def test_picker_and_confirm_keep_revision_and_block_old_controls(self):
        g, b = self.g, self.b
        c = await self.ticket()
        await save_account(b, g, self.a, "은행", "123456", "이름")
        await quote(b, g, c, self.a, "1200", "견적")
        await progress(b, g, c, self.a, "revision")
        i = self.interaction(self.staff, c)
        await CommissionActions(b).reassign.callback(i)
        picker = i.followup.send.await_args.kwargs["view"]
        self.assertEqual(picker.developers, [self.z])
        select = next(x for x in picker.children if isinstance(x, CommissionDeveloperSelect))
        select._values = [str(self.z.id)]
        await select.callback(i)
        confirm = i.response.edit_message.await_args.kwargs["view"]
        self.assertTrue(c.permissions_for(self.a).view_channel)
        await confirm.accept.callback(i)
        ticket = await b.tickets.current(g, c.id)
        self.assertEqual((ticket["assigned_id"], ticket["stage"]), (self.z.id, "revision"))
        self.assertFalse(c.permissions_for(self.a).view_channel)
        self.assertTrue(c.permissions_for(self.z).view_channel)
        self.assertTrue(c.permissions_for(self.customer).view_channel)
        self.assertNotIn("123456", str([m.embeds[0].to_dict() for m in c.messages]))
        with self.assertRaises(UserError):
            await confirm.accept.callback(i)
        with self.assertRaises(UserError):
            await progress(b, g, c, self.a, "working")

    async def test_slash_rechecks_stage_roles_and_authority(self):
        g, b = self.g, self.b
        c = await self.ticket()
        i = self.interaction(self.staff, c)
        with self.assertRaises(UserError):
            await open_transfer(b, self.interaction(self.a, c), self.z)
        for wrong in (self.a, self.customer, self.anim):
            with self.assertRaises(UserError):
                await open_transfer(b, i, wrong)
        await open_transfer(b, i, self.z)
        confirm = i.followup.send.await_args.kwargs["view"]
        await progress(b, g, c, self.a, "working")
        with self.assertRaises(UserError):
            await confirm.accept.callback(i)
        snapshot = transfer_snapshot(await b.tickets.current(g, c.id))
        await self.z.remove_roles(self.r["field:gfx"])
        with self.assertRaises(UserError):
            await assign(b, g, c, self.staff, self.z, expected=snapshot)
        await self.z.add_roles(self.r["field:gfx"])
        await self.staff.remove_roles(self.r["staff"])
        with self.assertRaises(UserError):
            await assign(b, g, c, self.staff, self.z, expected=snapshot)
        await progress(b, g, c, self.a, "delivered")
        with self.assertRaises(UserError):
            await open_transfer(b, self.interaction(self.owner, c), self.z)

    async def test_two_concurrent_transfers_only_change_the_assignee_once(self):
        g, b = self.g, self.b
        c = await self.ticket()
        await progress(b, g, c, self.a, "working")
        snapshot = transfer_snapshot(await b.tickets.current(g, c.id))
        third = g.member(99, [self.r["member"], self.r["field:gfx"]])
        results = await asyncio.gather(
            assign(b, g, c, self.staff, self.z, expected=snapshot),
            assign(b, g, c, self.owner, third, expected=snapshot), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, UserError) for x in results), 1)
        self.assertEqual(sum(isinstance(x, str) for x in results), 1)
        self.assertEqual(sum(c.permissions_for(m).view_channel for m in (self.z, third)), 1)
        current = await b.tickets.current(g, c.id)
        winner = g.get_member(current["assigned_id"])
        await save_account(b, g, winner, "은행", "567891", "담당자")
        await quote(b, g, c, winner, "5000", "남은 작업")
        self.assertEqual((await b.tickets.current(g, c.id))["stage"], "working")

    async def test_preinvited_replacement_is_not_a_leak(self):
        c = await self.ticket()
        await c.set_permissions(self.z, overwrite=discord.PermissionOverwrite(view_channel=True))
        i = self.interaction(self.staff, c)
        await open_transfer(self.b, i, self.z)
        confirm = i.followup.send.await_args.kwargs["view"]
        self.assertEqual(confirm.changes, {})
        await confirm.accept.callback(i)
        self.assertFalse(c.permissions_for(self.a).view_channel)
        self.assertTrue(c.permissions_for(self.z).view_channel)

    async def test_owner_reviews_exact_public_and_extra_access_before_transfer(self):
        g, b = self.g, self.b
        c = await self.ticket()
        await c.set_permissions(g.default_role, overwrite=discord.PermissionOverwrite(view_channel=True))
        await c.set_permissions(self.r['member'], overwrite=discord.PermissionOverwrite(view_channel=True, attach_files=False))
        await c.set_permissions(self.anim, overwrite=discord.PermissionOverwrite(view_channel=True))
        before = c.overwrites
        with self.assertRaises(UserError):
            await open_transfer(b, self.interaction(self.staff, c), self.z)
        i = self.interaction(self.owner, c)
        await open_transfer(b, i)
        picker = i.followup.send.await_args.kwargs["view"]
        select = next(x for x in picker.children if isinstance(x, CommissionDeveloperSelect))
        select._values = [str(self.z.id)]
        await select.callback(i)
        confirm = i.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(set(confirm.changes), {g.id, self.r['member'].id, self.anim.id})
        self.assertEqual(before, c.overwrites)
        await confirm.accept.callback(i)
        self.assertFalse(c.permissions_for(self.anim).view_channel)
        self.assertFalse(c.permissions_for(self.a).view_channel)
        self.assertTrue(c.permissions_for(self.customer).view_channel)
        self.assertTrue(c.permissions_for(self.z).view_channel)
        self.assertIs(c.overwrites_for(self.r['member']).attach_files, False)

    async def test_changed_visibility_refuses_unapproved_repair(self):
        c = await self.ticket()
        i = self.interaction(self.owner, c)
        await open_transfer(self.b, i, self.z)
        confirm = i.followup.send.await_args.kwargs["view"]
        await c.set_permissions(self.anim, overwrite=discord.PermissionOverwrite(view_channel=True))
        with self.assertRaises(UserError):
            await confirm.accept.callback(i)
        self.assertEqual((await self.b.tickets.current(self.g, c.id))["assigned_id"], self.a.id)
