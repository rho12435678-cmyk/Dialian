import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from config import Settings
from ddh.activity import repair_activity, FORUM_KEYS
from ddh import __version__, permalink
from ddh.announcements import protect_announcement_channels
from ddh.backups import backup, restore_dry_run, verify_snapshot
from ddh.directory import PUBLIC, split_commands
from ddh.blueprint import STUDIO_KEY, CATEGORIES, CHANNELS, FIELDS, overwrites
from ddh.bot import DDHCommands, Dialian
from ddh.cleanup import cleanup_legacy
from ddh.content import (GUIDE_VERSION, guide, publish_guide, publish_panels,
                         repair_legacy_verification_panels, repair_missing_panels,
                         retire_update_alerts_panel)
from ddh.operations import inspect_automod, inspect_layout
from ddh.permissions import operator_migration
from ddh.verification import verify_member
from ddh.visibility import apply_visibility, visibility_plan
from ddh.layout import LEGACY_MIGRATION_KEY, cosmetic_layout
from ddh.notices import OWNER_NOTICES_KEY, due_date, publish_due
from ddh.server import UserError, preflight, provision, roles_for
from ddh.security import rule_trigger_type, specifications
from ddh.showcase import CHANNEL as SHOWCASE_CHANNEL, NAME as SHOWCASE_NAME, install_showcase, showcase_status
from ddh.store import Store
from ddh.tickets import validate_payload
from ddh.updates import intro_status, RELEASE_NOTICES_KEY, RELEASE_SENT_KEY, publish_release, redact_legacy_release_links, release_embed
from ddh.views import ReportModal, RulesView, SupportView, TicketActions, TicketModal
from fakes import Guild, Text


class HubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.guild = Guild()
        self.settings = Settings("test", self.guild.id, Path(self.tmp.name) / "ddh.db")
        self.bot = Dialian(self.settings)
        self.addAsyncCleanup(self.bot.close)
        await self.bot.store.initialize()
        # These fixtures represent an installation after the requested copy rollout,
        # with this edition's optional announcement explicitly paused.
        await self.bot.store.set(self.guild.id, 'requested-copy:1.4.0', True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, False)
        await provision(self.guild, self.bot.store, self.settings)
        await self.bot.store.set(self.guild.id, "setup_complete", True)
        await self.bot.store.set(self.guild.id, "setup_at", "2026-11-12T00:00:00+00:00")
        self.roles = await roles_for(self.guild, self.bot.store)
        self.member = self.guild.member(3, [self.roles["member"]])
        self.staff = self.guild.member(4, [self.roles["staff"]])
        self.visitor = self.guild.member(5)

    async def channel(self, key):
        return self.guild.get_channel(await self.bot.store.get(self.guild.id, f"channel:{key}"))

    def payload(self):
        return {"_fields": ["gfx", "animation"], "Roblox 사용자명·프로필": "Dial",
                "포트폴리오 링크": "https://example.com/works", "경력·도구·본인 담당 부분": "Blender, 본인 작업"}

    async def test_security_api_failure_reports_exact_stage_and_keeps_incomplete(self):
        self.guild.fetch_automod_rules = AsyncMock(side_effect=RuntimeError("API unavailable"))
        with self.assertRaisesRegex(UserError, "AutoMod 규칙 목록 조회"):
            await self.bot.apply_security(self.guild)
        self.assertFalse(await self.bot.store.get(self.guild.id, "security_complete"))
        self.assertIn(
            "AutoMod 규칙 목록 조회",
            await self.bot.store.get(self.guild.id, "security:last_error"),
        )

    async def test_security_rejects_exposed_log_channel_with_owner_hint(self):
        audit = await self.channel("security_log")
        await audit.edit(overwrites={
            self.guild.default_role: discord.PermissionOverwrite(view_channel=True),
            self.guild.me: discord.PermissionOverwrite(view_channel=True),
        })
        with self.assertRaisesRegex(UserError, "비공개 권한 불일치"):
            await self.bot.apply_security(self.guild)
        self.assertFalse(await self.bot.store.get(self.guild.id, "security_complete"))

    async def test_actual_automod_trigger_shape_does_not_break_health_checks(self):
        # discord.py AutoModRule from the live server has .trigger.type,
        # not necessarily .trigger_type. The old code crashed every minute.
        active_rules = [
            SimpleNamespace(
                name=name, trigger=SimpleNamespace(type=trigger.type),
                enabled=True,
                actions=[
                    discord.AutoModRuleAction(),
                    discord.AutoModRuleAction(
                        channel_id=await self.bot.store.get(self.guild.id, "channel:security_log")
                    ),
                ],
            )
            for name, trigger, _ in specifications()
        ]
        self.guild.fetch_automod_rules = AsyncMock(return_value=active_rules)
        self.assertIsNone(getattr(active_rules[0], "trigger_type", None))
        self.assertEqual(rule_trigger_type(active_rules[0]),
                         discord.AutoModRuleTriggerType.keyword)
        self.assertEqual(await inspect_automod(self.guild, self.bot.store), [])
        self.assertIsInstance(await self.bot.operations.check(self.guild), list)

    async def test_security_reuses_active_rule_without_trigger_type_attribute(self):
        existing = [SimpleNamespace(
            name="서버 기존 스팸 차단",
            trigger=SimpleNamespace(type=discord.AutoModRuleTriggerType.spam),
            enabled=True,
            actions=[discord.AutoModRuleAction()],
        )]
        self.guild.fetch_automod_rules = AsyncMock(side_effect=lambda: list(existing))

        async def create_rule(**kwargs):
            rule = SimpleNamespace(
                name=kwargs["name"],
                trigger=SimpleNamespace(type=kwargs["trigger"].type),
                enabled=True, actions=kwargs["actions"],
            )
            existing.append(rule)
            return rule

        self.guild.create_automod_rule = AsyncMock(side_effect=create_rule)
        result = await self.bot.apply_security(self.guild)
        self.assertTrue(await self.bot.store.get(self.guild.id, "security_complete"))
        self.assertIn("기존 활성 규칙 유지", " ".join(result))
        self.assertEqual(len(existing), 3)

    async def test_security_does_not_claim_success_with_disabled_existing_spam(self):
        rules = [SimpleNamespace(
            name="서버 기존 스팸 차단",
            trigger=SimpleNamespace(type=discord.AutoModRuleTriggerType.spam),
            enabled=False, actions=[],
        )]
        self.guild.fetch_automod_rules = AsyncMock(side_effect=lambda: list(rules))

        async def create_rule(**params):
            rule = SimpleNamespace(
                name=params["name"], trigger=SimpleNamespace(type=params["trigger"].type),
                enabled=params["enabled"], actions=params["actions"],
            )
            rules.append(rule)
            return rule

        self.guild.create_automod_rule = AsyncMock(side_effect=create_rule)
        with self.assertRaisesRegex(UserError, "기존 Discord 규칙이 비활성화"):
            await self.bot.apply_security(self.guild)
        self.assertFalse(await self.bot.store.get(self.guild.id, "security_complete"))

    async def test_security_applies_all_automod_rules_and_clears_error(self):
        rules = []
        self.guild.fetch_automod_rules = AsyncMock(side_effect=lambda: list(rules))

        async def create_rule(**params):
            rule = SimpleNamespace(
                name=params["name"], trigger=SimpleNamespace(type=params["trigger"].type),
                enabled=params["enabled"], actions=params["actions"],
            )
            rules.append(rule)
            return rule

        self.guild.create_automod_rule = AsyncMock(side_effect=create_rule)
        await self.bot.store.set(self.guild.id, "security:last_error", "이전 실패")
        result = await self.bot.apply_security(self.guild)
        self.assertEqual(len(result), 3)
        self.assertTrue(await self.bot.store.get(self.guild.id, "security_complete"))
        self.assertIsNone(await self.bot.store.get(self.guild.id, "security:last_error"))
        self.assertEqual(len(rules), 3)

    async def test_existing_operator_is_adopted_without_legacy_staff_duplication(self):
        operator = next(role for role in self.guild.roles if role.name == "운영자")
        self.assertEqual(self.roles["staff"].id, operator.id)
        previous = self.guild.make_role("운영진・Staff")
        await self.bot.store.set(self.guild.id, "role:staff", previous.id)
        await provision(self.guild, self.bot.store, self.settings)
        self.assertEqual(await self.bot.store.get(self.guild.id, "role:staff"), operator.id)
        self.assertEqual(len([role for role in self.guild.roles if role.name == "운영자"]), 1)
        self.assertIn("이전 운영진", " ".join(await inspect_layout(self.guild, self.bot.store)))

    async def test_owner_only_operator_permission_migration_is_conservative(self):
        old = self.guild.make_role("운영진・Staff")
        channel = await self.channel("audit")
        previous = dict(channel.overwrites)
        previous[old] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        custom = self.guild.make_role("무관한 맞춤역할")
        previous[custom] = discord.PermissionOverwrite(view_channel=False)
        await channel.edit(overwrites=previous)
        preview = await operator_migration(self.guild, self.bot.store, apply=False)
        self.assertIn("운영진・Staff", preview)
        self.assertIn(old, channel.overwrites)
        result = await operator_migration(self.guild, self.bot.store, apply=True)
        self.assertIn("변경 완료", result)
        self.assertNotIn(old, channel.overwrites)
        self.assertIn(self.roles["staff"], channel.overwrites)
        self.assertIn(custom, channel.overwrites)
        self.assertEqual(await self.bot.store.get(self.guild.id, "role:staff"), self.roles["staff"].id)
        self.assertIn(old, self.guild.roles)  # deletion is owner-controlled
        again = await operator_migration(self.guild, self.bot.store, apply=False)
        self.assertIn("0개", again)

    async def test_no_second_operator_is_created_when_owner_role_missing(self):
        guild = Guild(self.guild.id + 914)
        guild.roles = [role for role in guild.roles if role.name != "운영자"]
        count = len(guild.roles)
        with self.assertRaisesRegex(UserError, "운영자"):
            await provision(guild, self.bot.store, Settings("test", guild.id))
        self.assertEqual(len(guild.roles), count)

    async def test_private_report_flow_and_basic_validation(self):
        view = SupportView(self.bot)
        self.assertTrue(any(item.custom_id == "ddh:report:v1" for item in view.children))
        self.assertEqual(ReportModal(self.bot).title, "DDH 거래·도용 신고")
        report = await self.bot.tickets.create(
            self.guild, self.member, "feedback",
            {"제목": "[거래·작품 신고] 게시물 도용", "내용": "제작물 원본을 무단 게시한 것으로 신고"},
        )
        self.assertFalse(report.permissions_for(self.visitor).view_channel)
        self.assertTrue(report.permissions_for(self.staff).view_channel)
        stored = await self.bot.store.channel_ticket(self.guild.id, report.id)
        self.assertEqual(stored["kind"], "feedback")
        self.assertIn("거래·작품 신고", stored["fields"])

    async def test_backup_restore_dry_run_and_freshness(self):
        await self.bot.store.reserve(
            self.guild.id, 699, "feedback", {"제목": "verify", "내용": "test"}
        )
        self.assertIn("백업 없음", " ".join(self.bot.operations.backup_warnings()))
        snapshot = await backup(self.settings.database)
        self.assertTrue(verify_snapshot(snapshot))
        self.assertEqual(self.bot.operations.backup_warnings(), [])
        restored = restore_dry_run(snapshot, Path(self.tmp.name) / "restore-check.db")
        with sqlite3.connect(restored) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM tickets WHERE owner_id=699").fetchone()[0], 1
            )
        with self.assertRaises(FileExistsError):
            restore_dry_run(snapshot, restored)
        os.utime(snapshot, (0, 0))
        self.assertIn("백업 지연", " ".join(self.bot.operations.backup_warnings()))

    async def test_support_report_button_is_upgraded_once_automatically(self):
        await publish_panels(self.bot, self.guild)
        channel = await self.channel("support_panel")
        original = channel.messages[0]
        await self.bot.store.set(self.guild.id, "panels:version", "legacy")
        self.assertTrue(await repair_missing_panels(self.bot, self.guild))
        self.assertEqual(len(channel.messages), 1)
        self.assertEqual(channel.messages[0].id, original.id)
        self.assertTrue(any(
            item.custom_id == "ddh:report:v1"
            for item in channel.messages[0].view.children
        ))
        self.assertFalse(await repair_missing_panels(self.bot, self.guild))

    async def test_repair_deleted_guides_without_reposting_healthy_panels(self):
        self.assertTrue(await repair_missing_panels(self.bot, self.guild))
        self.assertFalse(await repair_missing_panels(self.bot, self.guild))
        self.assertEqual(len((await self.channel("rules")).messages), 1)
        guide_channel = await self.channel("guide")
        guide_channel.messages.clear()
        self.assertTrue(await repair_missing_panels(self.bot, self.guild))
        self.assertEqual(len(guide_channel.messages), 1)
        self.assertEqual(len((await self.channel("support_panel")).messages), 1)

    async def test_setup_keeps_owner_names_permissions_positions_and_ids(self):
        counts = len(self.guild.channels), len(self.guild.roles)
        channel = await self.channel("general")
        channel.name = "owner-chat"
        channel.position = 73
        policy = {self.guild.default_role: discord.PermissionOverwrite(send_messages=True)}
        await channel.edit(overwrites=policy)
        admin = self.roles["admin"]
        admin.name = "owner-custom-admin"
        admin.position = 230
        with patch.object(self.guild, "edit_role_positions", new_callable=AsyncMock) as order:
            await provision(self.guild, self.bot.store, self.settings)
        order.assert_not_awaited()
        self.assertEqual(counts, (len(self.guild.channels), len(self.guild.roles)))
        self.assertEqual((channel.name, channel.position, channel.overwrites), ("owner-chat", 73, policy))
        self.assertEqual((admin.name, admin.position), ("owner-custom-admin", 230))
        self.assertEqual(channel.id, (await self.channel("general")).id)

    async def test_startup_leaves_legacy_automation_disabled(self):
        await self.bot.store.set(self.guild.id, "notices_enabled", True)
        with (patch.object(self.bot, "get_guild", return_value=self.guild),
              patch.object(self.bot, "bootstrap", new_callable=AsyncMock) as setup,
              patch.object(self.bot, "apply_security", new_callable=AsyncMock) as security,
              patch("ddh.bot.publish_release", new_callable=AsyncMock) as release):
            await self.bot.on_ready()
        setup.assert_not_awaited()
        security.assert_not_awaited()
        release.assert_awaited_once_with(self.bot, self.guild)
        self.assertEqual(len((await self.channel("guide")).messages), 0)  # no automatic panel restoration
        self.assertFalse(await publish_due(self.bot, self.guild, datetime(2026, 11, 12, 9, 1, tzinfo=timezone.utc)))

    async def test_server_mutations_require_actual_owner(self):
        group = DDHCommands(self.bot)
        administrator = self.guild.member(83, [self.roles["admin"]], admin=True)
        interaction = SimpleNamespace(guild=self.guild, user=administrator)
        for command in ("setup", "security", "panels", "verify", "notices", "updates", "visibility", "activity", "commissions", "logs"):
            with self.subTest(command=command), self.assertRaises(UserError):
                kwargs = {"member": self.member} if command == "verify" else {"enabled": True} if command in ("notices", "updates") else {}
                await getattr(group, command).callback(group, interaction, **kwargs)
        group.owner(SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=self.guild.owner_id)))

    async def test_job_and_portfolio_channels_use_forum_types_and_tags(self):
        for key in ("hiring", "portfolio"):
            channel = await self.channel(key)
            self.assertIsInstance(channel, discord.ForumChannel)
            self.assertGreaterEqual(len(channel.available_tags), 3)
        self.assertEqual((await self.channel("announcements")).type, discord.ChannelType.news)
        self.assertEqual((await self.channel("updates")).type, discord.ChannelType.news)

    async def test_forum_permissions_support_member_comments_not_fake_portfolios(self):
        forum = await self.channel("portfolio")
        viewer = self.guild.member(120, [self.roles["member"]])
        gfx = self.guild.member(121, [self.roles["member"], self.roles["developer"], self.roles["field:gfx"]])
        self.assertTrue(forum.permissions_for(viewer).view_channel)
        self.assertTrue(forum.permissions_for(viewer).send_messages_in_threads)
        self.assertFalse(forum.permissions_for(viewer).send_messages)
        self.assertTrue(forum.permissions_for(gfx).send_messages)
        self.assertFalse(forum.permissions_for(self.visitor).send_messages)
        commission = await self.channel("hiring")
        self.assertTrue(commission.permissions_for(viewer).send_messages)

    async def test_setup_adopts_existing_text_board_without_changing_its_type(self):
        guild = Guild(self.guild.id + 321)
        old = await guild.create_text_channel("구인")
        await old.send(embed=discord.Embed(title="기존 구인 글"))
        await provision(guild, self.bot.store, Settings("test", guild.id))
        new = guild.get_channel(await self.bot.store.get(guild.id, "channel:hiring"))
        self.assertIsInstance(new, discord.TextChannel)
        self.assertEqual(old.id, new.id)
        self.assertEqual(old.name, "구인")
        self.assertEqual(len(old.messages), 1)
        self.assertFalse(old.permissions_for(guild.member(500)).send_messages)
        count = len(guild.channels)
        await provision(guild, self.bot.store, Settings("test", guild.id))
        self.assertEqual(count, len(guild.channels))
        self.assertEqual(new.id, await self.bot.store.get(guild.id, "channel:hiring"))

    async def test_missing_news_feature_preserves_text_and_reports_pending(self):
        guild = Guild(self.guild.id + 322)
        guild.features = []
        old = await guild.create_text_channel("공지사항")
        await provision(guild, self.bot.store, Settings("test", guild.id))
        new = guild.get_channel(await self.bot.store.get(guild.id, "channel:announcements"))
        self.assertEqual(old.id, new.id)
        self.assertEqual(new.type, discord.ChannelType.text)
        self.assertTrue(await self.bot.store.get(guild.id, "news_format_pending"))
        self.assertIsInstance(guild.get_channel(await self.bot.store.get(guild.id, "channel:hiring")), discord.ForumChannel)
        guild.features = ["NEWS", "COMMUNITY"]
        await provision(guild, self.bot.store, Settings("test", guild.id))
        self.assertEqual(new.type, discord.ChannelType.text)
        self.assertTrue(await self.bot.store.get(guild.id, "news_format_pending"))

    async def test_compact_bilingual_layout_and_announce_support(self):
        self.assertEqual(len(CATEGORIES), 8)
        names = {ch.name for ch in CHANNELS}
        self.assertIn("포트폴리오-portfolio", names)
        self.assertIn("문의-support", names)
        self.assertNotIn("english-chat", names)
        self.assertEqual({ch.key for ch in CHANNELS if ch.forum and ch.category == "community"},
                         {"questions", "ideas", "pictures"})
        self.assertEqual((await self.channel("support_panel")).type, discord.ChannelType.news)
        self.assertEqual((await self.channel("partners")).type, discord.ChannelType.news)
        self.assertEqual((await self.channel("portfolio")).type, discord.ChannelType.forum)
        self.assertFalse((await self.channel("portfolio")).permissions_for(self.member).send_messages)

    async def test_legacy_cleanup_requires_explicit_confirmation(self):
        old_tickets = await self.guild.create_category("🔐 티켓・Tickets")
        old_archive = await self.guild.create_category("📁 보관・Archive")
        await self.bot.store.set(self.guild.id, "category:tickets", old_tickets.id)
        await self.bot.store.set(self.guild.id, "category:archive", old_archive.id)
        old = await self.guild.create_text_channel("보관-잡담", category=old_archive)
        await old.send(embed=discord.Embed(title="영구삭제 전 기록"))
        ongoing = await self.bot.tickets.create(
            self.guild, self.member, "developer", self.payload()
        )
        await ongoing.edit(category=old_tickets)
        plan = await cleanup_legacy(
            self.guild, self.bot.store, self.settings, confirm=False
        )
        self.assertIn("삭제 대상", plan)
        self.assertIn(old, self.guild.channels)
        self.assertIn(ongoing, self.guild.channels)
        self.assertIn(old_archive, self.guild.channels)

        result = await cleanup_legacy(
            self.guild, self.bot.store, self.settings, confirm=True
        )
        self.assertIn("정리 완료", result)
        self.assertNotIn(old, self.guild.channels)
        self.assertNotIn(old_archive, self.guild.channels)
        self.assertNotIn(old_tickets, self.guild.channels)
        self.assertIn(ongoing, self.guild.channels)
        ops = await self.bot.store.get(self.guild.id, "category:ops")
        self.assertEqual(ongoing.category_id, ops)
        self.assertEqual(
            (await self.bot.store.channel_ticket(self.guild.id, ongoing.id))["state"],
            "open",
        )

    async def test_admin_role_and_top_community_rules_shortcut(self):
        admin = self.roles["admin"]
        self.assertTrue(admin.permissions.manage_channels)
        self.assertTrue(admin.permissions.manage_roles)
        self.assertFalse(admin.permissions.administrator)
        self.assertLess(self.roles["developer"], admin)
        self.assertLess(admin, self.roles["staff"])
        rules = await self.channel("rules")
        self.assertEqual(self.guild.rules_channel.id, rules.id)
        self.assertEqual([ch.key for ch in CHANNELS][:2], ["announcements", "updates"])

    async def test_active_ticket_in_staff_area_and_closed_channel_removed(self):
        channel = await self.bot.tickets.create(
            self.guild, self.member, "feedback", {"제목": "test", "내용": "hello"}
        )
        self.assertEqual(
            channel.category_id,
            await self.bot.store.get(self.guild.id, "category:ops"),
        )
        await self.bot.tickets.close(self.guild, channel, self.staff, "resolved")
        self.assertNotIn(channel, self.guild.channels)
        record = await self.bot.store.channel_ticket(self.guild.id, channel.id)
        self.assertEqual(record["state"], "closed")

    async def test_support_categories_follow_notice_categories(self):
        expected = ["info", "support", "community", "jobs"]
        self.assertEqual([category.key for category in CATEGORIES][:4], expected)

    async def test_adopts_original_screenshot_channels(self):
        guild = Guild(self.guild.id + 1)
        original = await guild.create_text_channel("general")
        lounge = await guild.create_voice_channel("Lounge")
        await provision(guild, self.bot.store, Settings("test", guild.id))
        self.assertEqual(await self.bot.store.get(guild.id, "channel:general"), original.id)
        self.assertEqual(await self.bot.store.get(guild.id, "channel:lounge"), lounge.id)

    async def test_duplicate_names_fail_before_mutations(self):
        guild = Guild(self.guild.id + 1)
        await guild.create_text_channel("general")
        await guild.create_text_channel("자유채팅")
        with self.assertRaises(UserError):
            await preflight(guild, self.bot.store)
        self.assertEqual(len(guild.roles), 3)  # everyone, existing 운영자, Dialian bot

    async def test_missing_role_permission_blocks_creation_only(self):
        role = self.roles["field:gfx"]
        self.guild.roles.remove(role)
        self.guild.me.guild_permissions.manage_roles = False
        with self.assertRaises(UserError):
            await provision(self.guild, self.bot.store, self.settings)

    async def test_announcement_channels_block_posts_attachments_threads_for_everyone(self):
        staff = self.staff
        admin = self.guild.member(42, [self.roles["member"], self.roles["admin"]])
        developer = self.guild.member(
            43, [self.roles["member"], self.roles["developer"], self.roles["field:gfx"]],
        )
        other = self.guild.make_role(
            "커스텀 회원", permissions=discord.Permissions(
                send_messages=True, attach_files=True,
                create_public_threads=True, send_messages_in_threads=True,
            ),
        )
        custom = self.guild.member(44, [self.roles["member"], other])
        for spec in CHANNELS:
            if spec.policy != "readonly":
                continue
            with self.subTest(channel=spec.key):
                channel = await self.channel(spec.key)
                for person in (self.visitor, self.member, developer, custom):
                    effective = channel.permissions_for(person)
                    self.assertEqual(effective.view_channel, not (spec.key == "commission_panel" and person is self.visitor))
                    for permission in (
                        "send_messages", "attach_files", "embed_links",
                        "add_reactions", "send_messages_in_threads",
                        "create_public_threads", "create_private_threads",
                        "create_polls", "manage_threads", "manage_webhooks",
                    ):
                        self.assertFalse(
                            getattr(effective, permission),
                            f"{spec.key} {person.id} can {permission}",
                        )
                self.assertTrue(channel.permissions_for(staff).send_messages)
                self.assertTrue(channel.permissions_for(admin).send_messages)
                self.assertTrue(channel.permissions_for(self.guild.me).send_messages)

    async def test_existing_announcement_permissions_self_heal_without_deleting_posts(self):
        channel = await self.channel("announcements")
        await channel.send(embed=discord.Embed(title="기존 공지 보존"))
        first = channel.messages[0]
        public = self.guild.make_role(
            "방문자 추가 역할", permissions=discord.Permissions(send_messages=True),
        )
        visitor = self.guild.member(50, [self.roles["member"], public])
        changed = dict(channel.overwrites)
        changed[public] = discord.PermissionOverwrite(
            send_messages=True, attach_files=True, create_public_threads=True,
        )
        await channel.edit(overwrites=changed)
        self.assertTrue(channel.permissions_for(visitor).send_messages)
        updated = await protect_announcement_channels(self.bot, self.guild)
        self.assertIn("announcements", updated)
        restored = channel.permissions_for(visitor)
        self.assertFalse(restored.send_messages)
        self.assertFalse(restored.attach_files)
        self.assertFalse(restored.create_public_threads)
        self.assertEqual(channel.messages[0].id, first.id)
        self.assertEqual(await protect_announcement_channels(self.bot, self.guild), [])
        self.assertEqual(len((await self.channel("updates")).messages), 0)

    async def test_old_verification_v1_panel_migrates_without_deleting_message(self):
        legacy_channel = await self.guild.create_text_channel("인증-verify")
        legacy = discord.Embed(
            title="DDH 멤버 인증", description="이전 인증 시스템 안내",
        )
        legacy.set_footer(text="DDH:verification:v1")
        outdated = discord.ui.View(timeout=None)
        outdated.add_item(discord.ui.Button(
            label="규칙 동의 · 멤버 인증", custom_id="ddh:verification:old",
        ))
        message = await legacy_channel.send(embed=legacy, view=outdated)
        original_id = message.id
        self.assertTrue(
            await repair_legacy_verification_panels(self.bot, self.guild)
        )
        self.assertEqual(len(legacy_channel.messages), 1)
        self.assertEqual(message.id, original_id)
        self.assertEqual(message.embeds[0].footer.text, "DDH:verification:v1")
        self.assertEqual(
            [item.custom_id for item in message.view.children],
            ["ddh:rules:v1"],
        )
        self.assertFalse(
            await repair_legacy_verification_panels(self.bot, self.guild)
        )
        self.assertEqual(
            await self.bot.store.get(self.guild.id, "message:verification"),
            original_id,
        )

    async def test_old_verification_not_migrated_if_written_by_other_bot(self):
        channel = await self.guild.create_text_channel("인증-verify")
        card = discord.Embed(title="인증")
        card.set_footer(text="DDH:verification:v1")
        message = await channel.send(embed=card)
        message.author = SimpleNamespace(id=999999)
        self.assertFalse(
            await repair_legacy_verification_panels(self.bot, self.guild)
        )
        self.assertIsNone(message.view)

    async def test_rules_view_acknowledges_before_database_checks(self):
        interaction = AsyncMock()
        interaction.response.is_done = Mock(return_value=True)
        interaction.guild = self.guild
        interaction.user = self.visitor
        verification = await self.guild.create_text_channel("인증-verify")
        await self.bot.store.set(self.guild.id, "channel:verification", verification.id)
        interaction.channel_id = verification.id
        original = self.bot.tickets.ready
        async def check_ack(guild):
            interaction.response.defer.assert_awaited_once_with(
                ephemeral=True, thinking=True,
            )
            return await original(guild)
        with patch.object(self.bot.tickets, "ready", side_effect=check_ack):
            view = RulesView(self.bot)
            self.assertTrue(await view.interaction_check(interaction))
            await view.accept.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        self.visitor.add_roles.assert_awaited_once()

    async def test_panel_refresh_does_not_restore_rules_or_guide_buttons(self):
        await publish_panels(self.bot, self.guild)
        for key in ("rules", "guide"):
            self.assertIsNone((await self.channel(key)).messages[0].view)
        self.assertFalse(await repair_missing_panels(self.bot, self.guild))

    async def test_verification_allows_basic_existing_member_role_permissions(self):
        role = self.roles["member"]
        role._permissions = discord.Permissions(
            view_channel=True, read_message_history=True,
            use_application_commands=True,
        ).value
        self.assertTrue(await verify_member(self.bot, self.guild, self.visitor.id))
        self.assertIn(role, self.visitor.roles)

    async def test_verification_error_is_recorded_for_owner_and_success_clears(self):
        interaction = AsyncMock()
        interaction.response.is_done = Mock(return_value=True)
        interaction.guild = self.guild
        with patch("ddh.views.report_error", new_callable=AsyncMock):
            await RulesView(self.bot).on_error(
                interaction, UserError("멤버 역할 순서 확인 필요"), None,
            )
        self.assertIn(
            "역할 순서",
            await self.bot.store.get(self.guild.id, "verification:last_error"),
        )
        interaction.user = self.visitor
        verification = await self.guild.create_text_channel("인증-verify")
        await self.bot.store.set(self.guild.id, "channel:verification", verification.id)
        interaction.channel_id = verification.id
        await RulesView(self.bot).accept.callback(interaction)
        self.assertIsNone(
            await self.bot.store.get(self.guild.id, "verification:last_error"),
        )

    async def test_stale_verification_button_rejected_outside_verification_channel(self):
        interaction = AsyncMock()
        interaction.response.is_done = Mock(return_value=True)
        interaction.guild = self.guild
        interaction.user = self.visitor
        interaction.channel_id = 992211330012345678  # Server Guide resource view
        with self.assertRaisesRegex(UserError, "인증 채널"):
            await RulesView(self.bot).accept.callback(interaction)
        self.visitor.add_roles.assert_not_awaited()

    async def test_verification_rejects_underage_account_without_role_grant(self):
        self.visitor.created_at = datetime.now(timezone.utc) - timedelta(days=1)
        with self.assertRaisesRegex(UserError, "계정 생성 후"):
            await verify_member(self.bot, self.guild, self.visitor.id)
        self.visitor.add_roles.assert_not_awaited()

    async def test_entry_migration_preserves_embeds_text_and_unrelated_buttons(self):
        verification = await self.guild.create_text_channel("인증-verify")
        card = discord.Embed(title="소유자가 수정한 안내", description="보존할 본문")
        messages = []
        for key in ("rules", "guide"):
            view = RulesView(self.bot)
            view.add_item(discord.ui.Button(label="별도 링크", url="https://example.com"))
            channel = await self.channel(key)
            message = await channel.send(embed=card, content="기존 메시지", view=view)
            messages.append(message)
        await apply_visibility(self.bot, self.guild, apply=True)
        for message in messages:
            self.assertEqual(message.embeds[0].to_dict(), card.to_dict())
            self.assertEqual(message.content, "기존 메시지")
            self.assertEqual([item.url for item in message.view.children], ["https://example.com"])
        self.assertEqual(len(verification.messages), 1)
        self.assertEqual(verification.messages[0].view.children[0].custom_id, "ddh:rules:v1")
        await apply_visibility(self.bot, self.guild, apply=True)
        self.assertEqual(len(verification.messages), 1)
        for key in ("rules", "guide"):
            self.assertTrue((await self.channel(key)).permissions_for(self.member).view_channel)

    async def test_one_time_visibility_only_exposes_verification(self):
        verification = await self.guild.create_text_channel("인증-verify")
        # Before the requested one-time change, unverified users still see chat.
        self.assertTrue((await self.channel("general")).permissions_for(self.visitor).view_channel)
        before = {channel.id: channel.overwrites for channel in self.guild.channels}
        preview = await apply_visibility(self.bot, self.guild)
        self.assertIn("미인증자에게 보일 채널: 인증-verify", preview)
        self.assertEqual(before, {
            channel.id: channel.overwrites for channel in self.guild.channels
        })
        result = await apply_visibility(self.bot, self.guild, apply=True)
        self.assertIn("완료", result)
        allowed = {verification.id}
        non_member_role = self.guild.make_role(
            "외부 홍보 역할",
            permissions=discord.Permissions(view_channel=True),
        )
        visitor_with_role = self.guild.member(957, [non_member_role])
        for channel in self.guild.channels:
            if isinstance(channel, discord.CategoryChannel):
                continue
            self.assertEqual(
                channel.permissions_for(self.visitor).view_channel,
                channel.id in allowed,
                f"미인증자에게 보이는 채널: {channel.name}",
            )
            self.assertEqual(
                channel.permissions_for(visitor_with_role).view_channel,
                channel.id in allowed,
                f"추가 역할만 보유한 미인증자에게 보이는 채널: {channel.name}",
            )
        self.assertTrue((await self.channel("general")).permissions_for(self.member).view_channel)
        self.assertFalse((await self.channel("audit")).permissions_for(self.member).view_channel)
        self.assertTrue((await self.channel("audit")).permissions_for(self.staff).view_channel)
        self.assertEqual(
            await self.bot.store.get(self.guild.id, "channel:verification"),
            verification.id,
        )
        _, pending = await visibility_plan(self.bot, self.guild)
        errors = []
        for ch, future in pending[:2]:
            before = {target.id: p.view_channel for target, p in ch.overwrites.items()}
            after = {target.id: p.view_channel for target, p in future.items()}
            errors.append((ch.name, {
                k: (before.get(k), after.get(k))
                for k in set(before) | set(after)
                if before.get(k) != after.get(k)
            }))
        self.assertEqual(len(pending), 0, errors)

    async def test_owner_visibility_changes_are_not_reverted_by_background_jobs(self):
        verification = await self.guild.create_text_channel("인증")
        await apply_visibility(self.bot, self.guild, apply=True)
        updates = await self.channel("updates")
        # The owner intentionally makes a previously restricted channel
        # visible. The bot is not permitted to undo this manual decision.
        edited = dict(updates.overwrites)
        visitor_policy = discord.PermissionOverwrite(view_channel=True)
        edited[self.guild.default_role] = visitor_policy
        await updates.edit(overwrites=edited)
        before = updates.overwrites
        with (
            patch.object(self.bot, "get_guild", return_value=self.guild),
            patch("ddh.bot.publish_release", new_callable=AsyncMock),
            patch("ddh.bot.publish_due", new_callable=AsyncMock),
            patch.object(self.bot.tickets, "recover", new_callable=AsyncMock),
            patch.object(self.bot.operations, "catch_up", new_callable=AsyncMock),
            patch.object(self.bot.operations, "flush", new_callable=AsyncMock),
        ):
            await self.bot.on_ready()
            await self.bot.maintenance_once()
        self.assertEqual(updates.overwrites, before)
        self.assertTrue(updates.permissions_for(self.visitor).view_channel)
        self.assertFalse((await self.channel("general")).permissions_for(self.visitor).view_channel)
        self.assertTrue(verification.permissions_for(self.visitor).view_channel)

    async def test_non_public_custom_role_overwrite_cannot_bypass_visibility(self):
        verification = await self.guild.create_text_channel("인증")
        public = await self.channel("general")
        custom = self.guild.make_role("임시역할", permissions=discord.Permissions(view_channel=True))
        before = dict(public.overwrites)
        before[custom] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        await public.edit(overwrites=before)
        unverified = self.guild.member(903, [custom])
        self.assertTrue(public.permissions_for(unverified).view_channel)
        await apply_visibility(self.bot, self.guild, apply=True)
        self.assertFalse(public.permissions_for(unverified).view_channel)
        self.assertTrue(public.permissions_for(self.member).view_channel)
        self.assertTrue(public.permissions_for(self.staff).view_channel)
        self.assertTrue(verification.permissions_for(unverified).view_channel)

    async def test_ambiguous_verification_channel_refuses_to_mutate(self):
        await self.guild.create_text_channel("인증-one")
        await self.guild.create_text_channel("인증-two")
        before = {channel.id: channel.overwrites for channel in self.guild.channels}
        with self.assertRaisesRegex(UserError, "verification_channel"):
            await apply_visibility(self.bot, self.guild, apply=True)
        self.assertEqual(before, {
            channel.id: channel.overwrites for channel in self.guild.channels
        })

    async def test_showcase_gallery_permissions_links_and_single_delivery(self):
        g, b = self.guild, self.bot
        original = {c.id: (c.name, c.overwrites) for c in g.channels}
        guide_message = await publish_guide(b, g)
        with patch.object(b, "get_guild", return_value=g), patch.object(g, "create_forum", wraps=g.create_forum) as create:
            await asyncio.gather(b.on_ready(), b.on_ready())
            create.assert_awaited_once()
            self.assertEqual(create.await_args.kwargs["default_layout"], discord.ForumLayoutType.gallery_view)
        forum = await self.channel("model_showcase")
        self.assertIsInstance(forum, discord.ForumChannel)
        self.assertEqual(forum.category_id, (await self.channel("portfolio")).category_id)
        self.assertEqual(forum.name, SHOWCASE_NAME)
        self.assertIn("판매가", forum.topic)
        self.assertTrue({"독점", "비독점", "판매종료", "판매중"} <= {t.name for t in forum.available_tags})
        self.assertEqual(original, {c.id: (c.name, c.overwrites) for c in g.channels if c != forum})
        self.assertEqual(await showcase_status(g, b.store), forum.mention)
        self.assertFalse(forum.permissions_for(self.visitor).view_channel)
        self.assertFalse(forum.permissions_for(g.member(91, [self.roles["developer"]])).view_channel)
        buyer = forum.permissions_for(self.member)
        self.assertTrue(buyer.view_channel and buyer.send_messages_in_threads)
        self.assertFalse(buyer.send_messages)
        self.assertFalse(forum.permissions_for(g.member(92, [self.roles["member"], self.roles["field:modeling"]])).send_messages)
        for field in FIELDS:
            seller = g.member(g.next_id(), [self.roles["member"], self.roles["developer"], self.roles["field:" + field]])
            perms = forum.permissions_for(seller)
            self.assertTrue(perms.view_channel and perms.send_messages and perms.attach_files and perms.send_messages_in_threads)
            self.assertFalse(perms.manage_threads or perms.mention_everyone)
        self.assertEqual(str(guide_message.embeds[0].to_dict()).count(forum.mention), 1)
        self.assertIs(await publish_guide(b, g), guide_message)
        self.assertEqual(str(guide_message.embeds[0].to_dict()).count(forum.mention), 1)
        self.assertFalse((await self.channel("updates")).messages)
        self.assertFalse((await self.channel("announcements")).messages)

    async def test_showcase_resumes_interrupted_save_but_honors_later_manual_changes(self):
        g, b = self.guild, self.bot
        saved = b.store.set

        async def interrupt(gid, key, value):
            if key == SHOWCASE_CHANNEL:
                raise RuntimeError("interrupted")
            await saved(gid, key, value)

        with patch.object(b.store, "set", side_effect=interrupt), self.assertRaises(RuntimeError):
            await install_showcase(b, g)
        created = next(c for c in g.channels if c.name == SHOWCASE_NAME)
        await install_showcase(b, g)
        self.assertIs(await self.channel("model_showcase"), created)
        self.assertEqual(len([c for c in g.channels if c.name == SHOWCASE_NAME]), 1)
        await created.edit(name="직접 편집", topic="직접 작성")
        await install_showcase(b, g)
        self.assertEqual((created.name, created.topic), ("직접 편집", "직접 작성"))
        await created.delete()
        await install_showcase(b, g)
        self.assertFalse(any(c.name == SHOWCASE_NAME for c in g.channels))
        self.assertIn("확인", await showcase_status(g, b.store))

    async def test_showcase_checks_only_forum_access_without_relaxing_role_grants(self):
        g, b, r = self.guild, self.bot, self.roles
        await r["member"].edit(permissions=discord.Permissions(manage_events=True, mention_everyone=True))
        await r["developer"].edit(permissions=discord.Permissions(
            manage_channels=True, manage_messages=True, manage_threads=True,
            manage_roles=True, manage_webhooks=True, view_audit_log=True))
        await b.store.set(g.id, "role:admin", r["staff"].id)
        before = {role.id: role.permissions.value for role in g.roles}
        await install_showcase(b, g)
        forum = await self.channel("model_showcase")
        self.assertEqual({role.id: role.permissions.value for role in g.roles}, before)
        self.assertIn("자동 지급 제한", await showcase_status(g, b.store))
        seller = g.member(71, [r["member"], r["developer"]])
        self.assertTrue(forum.permissions_for(seller).send_messages)
        self.assertTrue(forum.permissions_for(self.member).send_messages_in_threads)
        self.assertFalse(forum.permissions_for(self.member).send_messages)
        for user in (self.member, seller):
            for bit in ("manage_channels", "manage_messages", "manage_threads",
                        "manage_roles", "manage_webhooks", "mention_everyone"):
                self.assertFalse(getattr(forum.permissions_for(user), bit))
        with self.assertRaisesRegex(UserError, "과도한 관리자"):
            await verify_member(b, g, self.visitor.id)
        self.assertNotIn(r["member"], self.visitor.roles)

    async def test_showcase_blocks_administrator_and_unsafe_mappings_with_details(self):
        g, b = self.guild, self.bot
        await self.roles["developer"].edit(permissions=discord.Permissions(administrator=True))
        with self.assertRaisesRegex(UserError, "개발자.*Administrator"):
            await install_showcase(b, g)
        await b.store.set(g.id, "role:developer", self.roles["member"].id)
        with self.assertRaisesRegex(UserError, "멤버·개발자.*같은 ID"):
            await install_showcase(b, g)
        await b.store.set(g.id, "role:developer", g.id)
        with self.assertRaisesRegex(UserError, "개발자.*기본 역할"):
            await install_showcase(b, g)
        await b.store.set(g.id, "role:developer", None)
        with self.assertRaisesRegex(UserError, "개발자 역할 연결 ID"):
            await install_showcase(b, g)
        self.assertIsNone(await self.channel("model_showcase"))
        self.assertFalse((await self.channel("updates")).messages)

    async def test_showcase_nonadmin_does_not_request_unsupported_overwrites(self):
        g, b = self.guild, self.bot
        g.me.guild_permissions.administrator = False
        g.me.guild_permissions.manage_webhooks = False
        g.me.guild_permissions.mention_everyone = False
        await install_showcase(b, g)
        forum = await self.channel("model_showcase")
        for rule in forum.overwrites.values():
            self.assertIsNone(rule.manage_roles)
            self.assertIsNone(rule.manage_webhooks)
            self.assertIsNone(rule.mention_everyone)

    async def test_showcase_233_retry_posts_both_notices_once(self):
        from ddh.showcase import KEY
        g, b = self.guild, self.bot
        await b.store.set(g.id, STUDIO_KEY, True)
        await b.store.set(g.id, RELEASE_NOTICES_KEY, True)
        await b.store.set(g.id, KEY + ":error", "멤버·개발자·운영 역할 연결 및 권한 확인 필요")
        await self.roles["developer"].edit(permissions=discord.Permissions(manage_threads=True))
        promo = await g.create_text_channel("🔗・영구링크-permalink", overwrites={
            self.roles["member"]: discord.PermissionOverwrite(view_channel=True),
            g.me: discord.PermissionOverwrite(view_channel=True, read_message_history=True,
                                              send_messages=True, mention_everyone=True)})
        b.fetch_invite = AsyncMock(return_value=SimpleNamespace(code=permalink.INVITE, guild=g))
        with patch.object(b, "get_guild", return_value=g):
            await b.on_ready()
            await b.on_ready()
        self.assertTrue(await b.store.get(g.id, KEY))
        self.assertIsNone(await b.store.get(g.id, KEY + ":error"))
        self.assertEqual(len((await self.channel("updates")).messages), 1)
        self.assertEqual(len(promo.messages), 1)
        self.assertEqual(promo.messages[0].content.count("@everyone"), 1)

    async def test_showcase_rejects_unrelated_forum_and_role_conflicts(self):
        g, b = self.guild, self.bot
        custom = await g.create_forum(SHOWCASE_NAME, topic="직접 만든 채널")
        with self.assertRaises(UserError):
            await install_showcase(b, g)
        self.assertEqual(custom.topic, "직접 만든 채널")
        self.assertIsNone(await b.store.get(g.id, SHOWCASE_CHANNEL))
        await custom.delete()
        await b.store.set(g.id, "role:developer", self.roles["member"].id)
        with self.assertRaises(UserError):
            await install_showcase(b, g)
        self.assertFalse(any(c.name == SHOWCASE_NAME for c in g.channels))

    async def test_public_permission_matrix_uses_discord_resolution(self):
        general = await self.channel("general")
        rules = await self.channel("rules")
        portfolio = await self.channel("portfolio")
        voice = await self.channel("lounge")
        gfx = self.guild.member(6, [self.roles["member"], self.roles["developer"], self.roles["field:gfx"]])
        animation = self.guild.member(7, [self.roles["member"], self.roles["developer"], self.roles["field:animation"]])
        self.assertTrue(general.permissions_for(self.visitor).view_channel)
        self.assertFalse(general.permissions_for(self.visitor).send_messages)
        self.assertTrue(general.permissions_for(self.member).send_messages)
        self.assertFalse(rules.permissions_for(self.member).send_messages)
        self.assertTrue(portfolio.permissions_for(animation).send_messages)
        self.assertTrue(portfolio.permissions_for(gfx).send_messages)
        self.assertFalse(voice.permissions_for(self.visitor).connect)
        self.assertTrue(voice.permissions_for(self.member).connect)
        self.assertFalse((await self.channel("staff_chat")).permissions_for(self.member).view_channel)

    async def test_private_ticket_only_owner_staff_and_bot(self):
        modal = TicketModal(self.bot, "developer", ["gfx"])
        values = {**self.payload(), "포트폴리오 링크": ""}
        for item in modal.children:
            item._value = values.get(item.label, "신청 소개")
        self.assertFalse(next(item for item in modal.children if item.label == "포트폴리오 링크").required)
        interaction = AsyncMock(guild=self.guild, user=self.member)
        interaction.response.is_done = Mock(return_value=True)
        await modal.on_submit(interaction)
        ticket = await self.bot.store.active(self.guild.id, self.member.id, "developer")
        channel = self.guild.get_channel(ticket["channel_id"])
        self.assertTrue(channel.permissions_for(self.member).attach_files)
        self.assertIn("작업 이미지·영상·PDF", channel.messages[0].embeds[0].description)
        for person in (self.member, self.staff, self.guild.me):
            self.assertTrue(channel.permissions_for(person).view_channel)
        for person in (self.visitor, self.guild.member(8, [self.roles["developer"], self.roles["partner"]])):
            self.assertFalse(channel.permissions_for(person).view_channel)
        self.assertFalse(channel.permissions_for(self.member).mention_everyone)
        self.assertFalse(channel.permissions_for(self.member).create_public_threads)

    async def test_duplicate_submissions_return_one_ticket(self):
        channels = await asyncio.gather(*[self.bot.tickets.create(self.guild, self.member, "developer", self.payload()) for _ in range(3)])
        self.assertEqual(len({c.id for c in channels}), 1)
        self.assertEqual(len(await self.bot.store.tickets(self.guild.id, "open")), 1)

    async def test_db_constraint_survives_two_store_instances(self):
        second = Store(self.settings.database)
        await self.bot.store.reserve(self.guild.id, 99, "feedback", {"제목": "a", "내용": "b"})
        with self.assertRaises(sqlite3.IntegrityError):
            await second.reserve(self.guild.id, 99, "feedback", {})
        self.assertIsNone(await second.active(self.guild.id + 1, 99, "feedback"))

    async def test_wrong_guild_and_nonmember_denied(self):
        with self.assertRaises(UserError):
            await self.bot.tickets.create(Guild(self.guild.id + 1), self.member, "developer", self.payload())
        with self.assertRaises(UserError):
            await self.bot.tickets.create(self.guild, self.visitor, "developer", self.payload())

    async def test_animator_can_also_be_approved_for_modeling(self):
        fields = {**self.payload(), "_fields": ["animation", "modeling"]}
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", fields)
        await self.bot.tickets.review(self.guild, channel, self.staff, True, "겸업")
        for key in ("developer", "field:modeling", "field:animation"):
            self.assertIn(self.roles[key], self.member.roles)
        self.assertNotIn(self.roles["field:gfx"], self.member.roles)

    async def test_approve_grants_only_selected_fields_and_is_single_use(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, channel, self.member, True, "self")
        await self.bot.tickets.review(self.guild, channel, self.staff, True, "본인 작품 확인")
        for key in ("developer", "field:gfx", "field:animation"):
            self.assertIn(self.roles[key], self.member.roles)
        self.assertNotIn(self.roles["staff"], self.member.roles)
        self.assertNotIn("field:ui", self.roles)
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, channel, self.staff, False, "second")

    async def test_partner_approval_and_feedback_rejection(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "partner", {
            "서버 이름": "Example", "초대 링크": "https://discord.gg/example", "서버 소개·제휴 제안": "개발 커뮤니티"})
        await self.bot.tickets.review(self.guild, channel, self.staff, True, "승인")
        self.assertIn(self.roles["partner"], self.member.roles)
        other = self.guild.member(21, [self.roles["member"]])
        feedback = await self.bot.tickets.create(self.guild, other, "feedback", {"제목": "건의", "내용": "테스트"})
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, feedback, self.staff, True, "승인")

    async def test_rejection_does_not_grant_roles(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        await self.bot.tickets.review(self.guild, channel, self.staff, False, "자료 부족")
        self.assertNotIn(self.roles["developer"], self.member.roles)
        ticket = await self.bot.store.channel_ticket(self.guild.id, channel.id)
        self.assertEqual(ticket["decision"], "rejected")

    async def test_api_role_failure_keeps_approval_recoverable(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        self.member.add_roles.side_effect = RuntimeError("network")
        with self.assertRaises(RuntimeError):
            await self.bot.tickets.review(self.guild, channel, self.staff, True, "승인")
        ticket = await self.bot.store.channel_ticket(self.guild.id, channel.id)
        self.assertEqual(ticket["decision"], "approving")
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, channel, self.staff, False, "cannot undo partial grant")

    async def test_approval_recovers_after_grant_before_decision_save(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        original = self.bot.store.update_ticket
        async def fail_approved(*args, **kwargs):
            if kwargs.get("decision") == "approved":
                raise RuntimeError("DB failure after roles granted")
            return await original(*args, **kwargs)
        with patch.object(self.bot.store, "update_ticket", side_effect=fail_approved):
            with self.assertRaises(RuntimeError):
                await self.bot.tickets.review(self.guild, channel, self.staff, True, "verified")
        self.assertIn(self.roles["developer"], self.member.roles)
        await self.bot.tickets.recover(self.guild)
        self.assertEqual((await self.bot.store.channel_ticket(self.guild.id, channel.id))["decision"], "approved")

    async def test_close_preserves_review_reason(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        await self.bot.tickets.review(self.guild, channel, self.staff, True, "작품 확인")
        await self.bot.tickets.close(self.guild, channel, self.staff, "답변 완료")
        ticket = await self.bot.store.channel_ticket(self.guild.id, channel.id)
        self.assertEqual(ticket["reason"], "작품 확인")
        self.assertEqual(ticket["close_reason"], "답변 완료")
        self.assertEqual(ticket["closed_by"], self.staff.id)

    async def test_modified_developer_role_cannot_escalate_applicant(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        self.roles["field:gfx"]._permissions = discord.Permissions(manage_roles=True).value
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, channel, self.staff, True, "승인")
        self.member.add_roles.assert_not_called()

    async def test_legacy_database_is_refused_without_modification(self):
        path = Path(self.tmp.name) / "legacy.db"
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE commissions(id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO commissions VALUES (42)")
        with self.assertRaisesRegex(RuntimeError, "DDS"):
            await Store(path).initialize()
        with sqlite3.connect(path) as db:
            self.assertEqual(db.execute("SELECT id FROM commissions").fetchone()[0], 42)
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='tickets'").fetchone())

    async def test_creation_recovers_after_discord_success_before_db_save(self):
        real_update = self.bot.store.update_ticket
        failed = False
        async def update(*args, **kwargs):
            nonlocal failed
            if "channel_id" in kwargs and not failed:
                failed = True
                raise RuntimeError("DB unavailable after channel creation")
            return await real_update(*args, **kwargs)
        with patch.object(self.bot.store, "update_ticket", side_effect=update):
            with self.assertRaises(RuntimeError):
                await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        before = len(self.guild.channels)
        await self.bot.tickets.recover(self.guild)
        self.assertEqual(before, len(self.guild.channels))
        self.assertEqual(len(await self.bot.store.tickets(self.guild.id, "open")), 1)

    async def test_close_failure_is_recovered_and_archive_is_private(self):
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        with self.assertRaises(UserError):
            await self.bot.tickets.close(self.guild, channel, self.visitor, "no")
        with patch.object(channel, "delete", side_effect=RuntimeError("Discord unavailable")):
            with self.assertRaises(RuntimeError):
                await self.bot.tickets.close(self.guild, channel, self.staff)
        self.assertEqual((await self.bot.store.channel_ticket(self.guild.id, channel.id))["state"], "closing")
        await self.bot.tickets.recover(self.guild)
        self.assertEqual((await self.bot.store.channel_ticket(self.guild.id, channel.id))["state"], "closed")
        self.assertNotIn(channel, self.guild.channels)

    async def test_rules_button_cannot_grant_a_modified_powerful_role(self):
        role = self.roles["member"]
        role._permissions = discord.Permissions(manage_roles=True).value
        interaction = AsyncMock()
        interaction.response.is_done = Mock(return_value=True)
        interaction.guild = self.guild
        interaction.channel_id = (await self.channel("rules")).id
        interaction.user = self.visitor
        with self.assertRaises(UserError):
            await RulesView(self.bot).accept.callback(interaction)
        self.visitor.add_roles.assert_not_called()

    async def test_public_guide_explains_purpose_and_first_steps(self):
        card = await guide(self.guild, self.bot.store)
        self.assertIn('DDH', card.title)
        values = '\n'.join(field.value for field in card.fields)
        self.assertIn('Roblox', card.description)
        self.assertLess(len(card), 1100)
        self.assertIn('구인·구직', values)
        self.assertIn('포트폴리오', values)
        self.assertIn((await self.channel('rules')).mention, values)
        self.assertIn((await self.channel('support_panel')).mention, values)
        self.assertIn((await self.channel('hiring')).mention, values)
        self.assertLess(len(card), 6000)

    async def test_guide_refresh_is_idempotent(self):
        original = await publish_guide(self.bot, self.guild)
        self.assertEqual(await self.bot.store.get(self.guild.id, 'guide:version'), GUIDE_VERSION)
        refreshed = await publish_guide(self.bot, self.guild)
        self.assertEqual(original.id, refreshed.id)
        channel = await self.channel('guide')
        self.assertEqual(len(channel.messages), 1)
        self.assertEqual(channel.messages[0].embeds[0].footer.text, 'DDH:guide:v1')

    async def test_existing_guide_channel_name_is_preserved(self):
        guild = Guild(self.guild.id + 100)
        old_channel = await guild.create_text_channel('이용안내')
        await provision(guild, self.bot.store, Settings('test', guild.id))
        self.assertEqual(await self.bot.store.get(guild.id, 'channel:guide'), old_channel.id)
        self.assertEqual(old_channel.name, '이용안내')
    async def test_panels_are_persistent_and_repair_without_duplicates(self):
        for view_type in (RulesView, SupportView, TicketActions):
            self.assertTrue(view_type(self.bot).is_persistent())
        await publish_panels(self.bot, self.guild)
        counts = [len(c.messages) for c in self.guild.channels if isinstance(c, Text)]
        await publish_panels(self.bot, self.guild)
        self.assertEqual(counts, [len(c.messages) for c in self.guild.channels if isinstance(c, Text)])
        support = await self.channel("support_panel")
        support.messages.clear()
        await publish_panels(self.bot, self.guild)
        self.assertEqual(len(support.messages), 1)

    async def test_scheduled_notice_restart_and_disabled(self):
        now = datetime(2026, 11, 12, 9, 1, tzinfo=timezone.utc)
        await self.bot.store.set(self.guild.id, OWNER_NOTICES_KEY, True)
        self.assertTrue(await publish_due(self.bot, self.guild, now))
        self.bot.store = Store(self.settings.database)
        self.assertFalse(await publish_due(self.bot, self.guild, now))
        self.assertEqual(len((await self.channel("announcements")).messages), 1)
        await self.bot.store.set(self.guild.id, OWNER_NOTICES_KEY, False)
        self.assertFalse(await publish_due(self.bot, self.guild, datetime(2026, 11, 14, 10, tzinfo=timezone.utc)))

    async def test_notice_recovers_after_send_before_ledger(self):
        await self.bot.store.set(self.guild.id, OWNER_NOTICES_KEY, True)
        now = datetime(2026, 11, 12, 9, 1, tzinfo=timezone.utc)
        real_set = self.bot.store.set
        async def fail_notice(guild_id, key, value):
            if key.startswith("notice:"):
                raise RuntimeError("DB failure")
            return await real_set(guild_id, key, value)
        with patch.object(self.bot.store, "set", side_effect=fail_notice):
            with self.assertRaises(RuntimeError):
                await publish_due(self.bot, self.guild, now)
        self.assertFalse(await publish_due(self.bot, self.guild, now))
        self.assertEqual(len((await self.channel("announcements")).messages), 1)

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", True)
    async def test_explicit_pause_and_owner_switch_survive_restart(self):
        await self.add_permalink()
        self.bot.release_sha = "1" * 40
        pending = {"revision": self.bot.release_sha, "nonce": "a" * 24}
        await self.bot.store.set(self.guild.id, "release:pending", pending)
        channel = await self.channel("updates")
        with patch("ddh.updates.channel_for", new_callable=AsyncMock) as lookup:
            with patch.object(self.bot, "get_guild", return_value=self.guild):
                await self.bot.on_ready()
            self.assertFalse(await publish_release(self.bot, self.guild))
            lookup.assert_not_awaited()
        self.assertEqual(channel.messages, [])
        self.assertEqual(await self.bot.store.get(self.guild.id, "release:pending"), pending)
        group = DDHCommands(self.bot)
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=self.guild.owner_id),
                                      response=SimpleNamespace(defer=AsyncMock()))
        with patch("ddh.bot.reply", new_callable=AsyncMock):
            await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
            await group.updates.callback(group, interaction, enabled=True)
        self.assertEqual(len(channel.messages), 1)
        self.assertFalse(await publish_release(self.bot, self.guild))
        with patch("ddh.bot.reply", new_callable=AsyncMock):
            await group.updates.callback(group, interaction, enabled=False)
        restarted = Dialian(self.settings)
        self.addAsyncCleanup(restarted.close)
        await restarted.store.initialize()
        restarted.release_sha = "2" * 40
        self.assertFalse(await publish_release(restarted, self.guild))
        self.assertEqual(len(channel.messages), 1)
        self.assertTrue(await restarted.store.get(self.guild.id, RELEASE_SENT_KEY))

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", False)
    async def test_release_kill_switch_blocks_even_when_database_enabled_it(self):
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        self.bot.release_sha = "d" * 40
        with patch("ddh.updates.channel_for", new_callable=AsyncMock) as lookup:
            with patch.object(self.bot, "get_guild", return_value=self.guild):
                await self.bot.on_ready()
                await self.bot.on_ready()
            self.assertFalse(await publish_release(self.bot, self.guild))
            self.bot.release_sha = "e" * 40
            self.assertFalse(await publish_release(self.bot, self.guild))
            lookup.assert_not_awaited()
        self.assertEqual((await self.channel("updates")).messages, [])
        self.assertIsNone(await self.bot.store.get(self.guild.id, "release:pending"))
        group = DDHCommands(self.bot)
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=self.guild.owner_id))
        with self.assertRaisesRegex(UserError, "완전히 중지"):
            await group.updates.callback(group, interaction, enabled=True)
        with patch("ddh.bot.reply", new_callable=AsyncMock) as response:
            await group.status.callback(group, interaction)
        self.assertIn("이번 업데이트 공지: 꺼짐", response.call_args.args[1])

    async def test_unknown_channel_does_not_block_activity_or_ticket_creation(self):
        await self.guild.create_text_channel("인증-verify")
        old_forum = await self.channel("pictures")
        self.guild.channels.remove(old_forum)
        old = await self.guild.create_text_channel("사진-pics", category=self.guild.get_channel(old_forum.category_id))
        await self.bot.store.set(self.guild.id, "channel:pictures", old.id)
        self.guild._state = Mock()
        self.guild._state.http.get_all_guild_channels = AsyncMock(return_value=[{"id": "9999", "type": 20}])
        with patch.object(self.guild, "fetch_channels", side_effect=discord.InvalidData("Unknown channel type 20")):
            await repair_activity(self.bot, self.guild, apply=True)
            ticket = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        self.assertIsInstance(await self.channel("pictures"), discord.ForumChannel)
        self.assertIn(old, self.guild.channels)
        self.assertIsInstance(ticket, discord.TextChannel)
        self.assertFalse(ticket.permissions_for(self.visitor).view_channel)

    async def test_no_weekly_update_even_after_owner_launch(self):
        from ddh.contest import KEY
        bot, g = self.bot, self.guild
        await bot.store.set(g.id, STUDIO_KEY, True)
        await bot.store.set(g.id, RELEASE_SENT_KEY, 123)
        await bot.store.set(g.id, RELEASE_NOTICES_KEY, True)
        await bot.store.set(g.id, "release:2.2.1:started", "2026-12-30T00:00:00+00:00")
        with (patch.object(bot, "get_guild", return_value=g),
              patch("ddh.bot.publish_due", new_callable=AsyncMock),
              patch.object(bot.operations, "catch_up", new_callable=AsyncMock)):
            await bot.on_ready()
            await bot.maintenance_once()
            self.assertIsNone(await bot.store.get(g.id, KEY))
            await bot.contest.manage(g, "시작")
            await bot.maintenance_once()
        self.assertEqual((await self.channel("updates")).messages, [])
        self.assertTrue((await bot.store.get(g.id, KEY))["owner_started"])
        self.assertEqual(await bot.store.get(g.id, RELEASE_SENT_KEY), 123)

    async def test_approved_showcase_edition_waits_and_never_reposts_old_news(self):
        await self.add_permalink()
        from ddh.blueprint import MODELING_KEY
        from ddh.updates import release_status
        b, g = self.bot, self.guild
        channel = await self.channel("updates")
        async with b.store.connect() as db:
            await db.execute("DELETE FROM settings WHERE guild_id=? AND key=?", (g.id, RELEASE_NOTICES_KEY))
            await db.commit()
        await b.store.set(g.id, "release:2.0.0:sent", 1234)
        await b.store.set(g.id, STUDIO_KEY, True)
        self.assertFalse(await publish_release(b, g))
        await install_showcase(b, g)
        await b.store.set(g.id, MODELING_KEY, False)
        self.assertFalse(await publish_release(b, g))
        self.assertIn("모델링", release_status(g, await b.store.settings(g.id)))
        await b.store.set(g.id, MODELING_KEY, True)
        forum = await self.channel("model_showcase")
        with patch.object(forum, "permissions_for", return_value=discord.Permissions.none()):
            self.assertFalse(await publish_release(b, g))
        self.assertEqual(channel.messages, [])
        self.assertEqual(sum(await asyncio.gather(publish_release(b, g), publish_release(b, g))), 1)
        self.assertEqual(len(channel.messages), 1)
        message = channel.messages[0]
        self.assertFalse(message.content)
        card = message.embeds[0]
        self.assertNotIn("2.3", card.title)
        self.assertIn("모델링", card.title)
        self.assertIn("쇼케이스", card.title)
        self.assertIn("v2.3.2", card.footer.text)
        for index, key in enumerate(("commission_panel", "model_showcase", "support_panel")):
            value = card.fields[index].value
            self.assertIn((await self.channel(key)).mention, value)
            self.assertLess(value.index("**이전**"), value.index("**변경**"))
            self.assertLess(value.index("**변경**"), value.index("**이용 방법**"))
        self.assertEqual(release_status(g, await b.store.settings(g.id)), "게시 완료")
        self.assertEqual(await b.store.get(g.id, "release:2.0.0:sent"), 1234)
        self.assertFalse(await publish_release(b, g))

    async def test_unapproved_edition_does_not_auto_publish(self):
        from ddh.updates import release_enabled
        with patch("ddh.updates.APPROVED_EDITION", "previous"):
            self.assertFalse(release_enabled({}))
            self.assertTrue(release_enabled({RELEASE_NOTICES_KEY: True}))

    async def prepare_intro(self):
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        return await self.add_permalink()

    async def add_permalink(self):
        self.bot.fetch_invite = AsyncMock(return_value=SimpleNamespace(code=permalink.INVITE, guild=self.guild))
        return await self.guild.create_text_channel("🔗・영구링크-permalink", overwrites={
            self.guild.default_role: discord.PermissionOverwrite(view_channel=False),
            self.roles["member"]: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
            self.guild.me: discord.PermissionOverwrite(view_channel=True, read_message_history=True,
                                                       send_messages=True, mention_everyone=True)})

    async def test_paired_release_checks_both_channels_before_posting(self):
        b, g = self.bot, self.guild
        promo = await self.prepare_intro()
        updates = await self.channel("updates")
        with patch.object(promo, "permissions_for", return_value=discord.Permissions.none()):
            self.assertFalse(await publish_release(b, g))
            self.assertIn("열람 권한", intro_status(g, await b.store.settings(g.id)))
        self.assertFalse(updates.messages)
        b.fetch_invite.return_value.guild = Guild(g.id + 1)
        self.assertFalse(await publish_release(b, g))
        self.assertFalse(updates.messages)
        self.assertFalse(promo.messages)
        b.fetch_invite.return_value.guild = g
        self.assertTrue(await publish_release(b, g))
        self.assertEqual((len(updates.messages), len(promo.messages)), (1, 1))

    async def test_blocked_showcase_announces_only_available_services_once(self):
        from ddh.showcase import KEY
        b, g = self.bot, self.guild
        await b.store.set(g.id, STUDIO_KEY, True)
        await b.store.set(g.id, RELEASE_NOTICES_KEY, True)
        await b.store.set(g.id, "role:developer", self.roles["member"].id)
        promo = await self.add_permalink()
        updates = await self.channel("updates")
        with patch.object(b, "get_guild", return_value=g):
            await b.on_ready()
            await b.on_ready()
        self.assertIn("같은 ID", await b.store.get(g.id, KEY + ":error"))
        self.assertFalse(await b.store.get(g.id, KEY))
        self.assertEqual((len(updates.messages), len(promo.messages)), (1, 1))
        card = updates.messages[0].embeds[0]
        self.assertIn("모델링", card.title)
        self.assertIn("준비 중", card.fields[1].name)
        self.assertNotIn("판매중", str(card.to_dict()))
        self.assertNotIn("쇼케이스", promo.messages[0].content)
        self.assertIn("Modeling", promo.messages[0].content)
        self.assertEqual(promo.messages[0].content.count("@everyone"), 1)
        await b.store.set(g.id, "role:developer", self.roles["developer"].id)
        await install_showcase(b, g)
        self.assertFalse(await publish_release(b, g))
        self.assertEqual((len(updates.messages), len(promo.messages)), (1, 1))

    async def test_intro_recovery_after_showcase_state_changes(self):
        from ddh.showcase import KEY
        b, g = self.bot, self.guild
        promo = await self.add_permalink()
        await b.store.set(g.id, STUDIO_KEY, True)
        await b.store.set(g.id, RELEASE_NOTICES_KEY, True)
        await b.store.set(g.id, KEY + ":error", "역할 확인 필요")
        self.assertFalse(await publish_release(b, g))
        self.assertFalse(promo.messages)
        with patch("ddh.bot.install_showcase", side_effect=UserError("역할 확인 필요")):
            await b.prepare_showcase(g)
        save = b.store.set

        async def lose_ack(gid, key, value):
            if key == permalink.SENT:
                raise RuntimeError("lost confirmation")
            await save(gid, key, value)

        with patch.object(b.store, "set", side_effect=lose_ack), self.assertRaises(RuntimeError):
            await publish_release(b, g)
        await install_showcase(b, g)
        self.assertFalse(await publish_release(b, g))
        self.assertEqual(len(promo.messages), 1)
        self.assertEqual(await b.store.get(g.id, permalink.SENT), promo.messages[0].id)

    async def test_release_and_copyable_intro_only_ping_in_permalink(self):
        channel = await self.prepare_intro()
        old = await channel.send(content="Dial의 기존 글")
        old.author = self.guild.member(self.guild.owner_id)
        updates = await self.channel("updates")
        with patch.object(channel, "send", wraps=channel.send) as send:
            await asyncio.gather(*(publish_release(self.bot, self.guild) for _ in range(3)))
        self.assertEqual(len(updates.messages), 1)
        self.assertFalse(updates.messages[0].content)
        self.assertEqual(len(channel.messages), 2)
        self.assertEqual(old.content, "Dial의 기존 글")
        self.assertEqual(channel.messages[-1].content, permalink.INTRO)
        self.assertEqual(permalink.INTRO.count("@everyone"), 1)
        self.assertLess(len(permalink.INTRO), 2000)
        for phrase in ("GFX", "Animation", "Modeling", "모델러", "쇼케이스", "discord.gg/"):
            self.assertIn(phrase, permalink.INTRO)
        self.assertEqual(send.await_args.kwargs["allowed_mentions"].to_dict(), {"parse": ["everyone"]})
        self.assertEqual(intro_status(self.guild, await self.bot.store.settings(self.guild.id)), "게시 완료")
        self.assertEqual(self.bot.fetch_invite.await_count, 1)

    async def test_permalink_after_old_release_respects_pause_target_permissions_and_invite(self):
        channel = await self.prepare_intro()
        g, b = self.guild, self.bot
        await b.store.set(g.id, RELEASE_SENT_KEY, 321)
        await b.store.set(g.id, RELEASE_NOTICES_KEY, False)
        self.assertFalse(await publish_release(b, g))
        b.fetch_invite.assert_not_awaited()
        await b.store.set(g.id, RELEASE_NOTICES_KEY, True)
        dup = await g.create_text_channel("영구링크-permalink")
        self.assertFalse(await publish_release(b, g))
        self.assertIn("중복", intro_status(g, await b.store.settings(g.id)))
        await dup.delete()
        original = channel.permissions_for

        def restricted(who):
            flags = original(who)
            if who.id == g.me.id:
                flags.mention_everyone = False
            return flags

        with patch.object(channel, "permissions_for", side_effect=restricted):
            self.assertFalse(await publish_release(b, g))
            self.assertIn("멘션 권한", intro_status(g, await b.store.settings(g.id)))
        b.fetch_invite.assert_not_awaited()
        b.fetch_invite.return_value.guild = Guild(g.id + 1)
        self.assertFalse(await publish_release(b, g))
        self.assertIn("일치", intro_status(g, await b.store.settings(g.id)))
        self.assertFalse(channel.messages)
        b.fetch_invite.return_value.guild = g
        self.assertTrue(await publish_release(b, g))
        self.assertEqual(len(channel.messages), 1)
        self.assertFalse((await self.channel("updates")).messages)
        self.assertEqual(await b.store.get(g.id, RELEASE_SENT_KEY), 321)

    async def test_intro_recovery_does_not_repeat_everyone_ping(self):
        channel = await self.prepare_intro()
        g, b = self.guild, self.bot
        save = b.store.set

        async def fail_once(gid, key, value):
            if key == permalink.SENT:
                raise RuntimeError("lost confirmation")
            await save(gid, key, value)

        with patch.object(b.store, "set", side_effect=fail_once), self.assertRaises(RuntimeError):
            await publish_release(b, g)
        self.assertFalse(await publish_release(b, g))
        self.assertEqual(len(channel.messages), 1)
        self.assertEqual(len((await self.channel("updates")).messages), 1)
        self.assertEqual(await b.store.get(g.id, permalink.SENT), channel.messages[0].id)

    async def test_update_release_announces_once_per_edition_silently(self):
        await self.add_permalink()
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        self.bot.release_sha = '1' * 40
        channel = await self.channel('updates')
        with patch.object(channel, 'send', wraps=channel.send) as send:
            self.assertTrue(await publish_release(self.bot, self.guild))
        self.bot.release_sha = '2' * 40
        self.assertFalse(await publish_release(self.bot, self.guild))
        self.assertEqual(len(channel.messages), 1)
        member = (await roles_for(self.guild, self.bot.store))['member']
        self.assertFalse(channel.messages[0].content)
        self.assertNotIn(member.mention, channel.messages[0].embeds[0].description)
        self.assertEqual(send.call_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertTrue(send.call_args.kwargs['silent'])
        self.assertNotIn(self.bot.release_sha, str(channel.messages[0].embeds[0].to_dict()))

    async def test_release_recovers_without_duplicate_when_db_save_fails(self):
        promo = await self.add_permalink()
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        real_set = self.bot.store.set
        async def fail_record(guild_id, key, value):
            if key == RELEASE_SENT_KEY:
                raise RuntimeError('after-send write failed')
            return await real_set(guild_id, key, value)
        with patch.object(self.bot.store, 'set', side_effect=fail_record):
            with self.assertRaises(RuntimeError):
                await publish_release(self.bot, self.guild)
        self.assertFalse(promo.messages)
        self.assertEqual(len((await self.channel('updates')).messages), 1)
        # The update already exists. Only the missing introduction is sent.
        self.assertTrue(await publish_release(self.bot, self.guild))
        self.assertFalse(await publish_release(self.bot, self.guild))
        self.assertEqual(len(promo.messages), 1)
        self.assertEqual(len((await self.channel('updates')).messages), 1)

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", True)
    async def test_retires_old_signup_panel_preserving_actual_release_posts(self):
        await self.add_permalink()
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        channel = await self.channel("updates")
        card = discord.Embed(title="기존 업데이트 알림 신청")
        card.set_footer(text="DDH:update-alerts:v1")
        panel = await channel.send(embed=card)
        await self.bot.store.set(self.guild.id, "message:update-alerts", panel.id)
        self.bot.release_sha = "a" * 40
        self.assertTrue(await publish_release(self.bot, self.guild))
        unrelated = await channel.send(embed=discord.Embed(title="일반 공지"))
        self.assertTrue(await retire_update_alerts_panel(self.bot, self.guild))
        self.assertNotIn(panel, channel.messages)
        self.assertIn(unrelated, channel.messages)
        self.assertEqual(len(channel.messages), 2)
        self.assertFalse(await retire_update_alerts_panel(self.bot, self.guild))
        self.assertTrue(await self.bot.store.get(self.guild.id, "updates:panel_retired"))

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", True)
    async def test_old_release_links_are_redacted_without_touching_other_notices(self):
        await self.add_permalink()
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        channel = await self.channel("updates")
        old = discord.Embed(
            title="기존 업데이트", description="https://github.com/example/repo",
        )
        old.set_footer(text="DDH:release:" + "e" * 40)
        legacy = await channel.send(embed=old)
        safe = await channel.send(embed=discord.Embed(title="일반 공지"))
        self.bot.release_sha = "e" * 40
        self.assertEqual(
            await redact_legacy_release_links(self.bot, self.guild), 1
        )
        visible = json.dumps(legacy.embeds[0].to_dict(), ensure_ascii=False).lower()
        self.assertNotIn("github.com", visible)
        self.assertNotIn("e" * 40, visible)
        self.assertIn(safe, channel.messages)
        self.assertEqual(
            await self.bot.store.get(self.guild.id, "release:last_revision"),
            "e" * 40,
        )
        self.assertEqual(
            await redact_legacy_release_links(self.bot, self.guild), 0
        )
        self.assertTrue(await publish_release(self.bot, self.guild))

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", True)
    async def test_bot_startup_posts_release_without_slash_command(self):
        await self.add_permalink()
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        self.bot.release_sha = "b" * 40
        with patch.object(self.bot, "get_guild", return_value=self.guild):
            await self.bot.on_ready()
            await self.bot.on_ready()
        channel = await self.channel("updates")
        self.assertEqual(len(channel.messages), 1)
        self.assertFalse(channel.messages[0].content)

    @patch("ddh.updates.RELEASE_ANNOUNCEMENTS_ALLOWED", True)
    async def test_update_waits_for_send_permission_without_changing_member_perms(self):
        await self.add_permalink()
        await install_showcase(self.bot, self.guild)
        await self.bot.store.set(self.guild.id, STUDIO_KEY, True)
        await self.bot.store.set(self.guild.id, RELEASE_NOTICES_KEY, True)
        channel = await self.channel("updates")
        denied = channel.overwrites_for(self.guild.me)
        denied.mention_everyone = False
        await channel.set_permissions(self.guild.me, overwrite=denied)
        self.bot.release_sha = "c" * 40
        # The fake bot role has Administrator; override the effective check to
        # exercise the real Discord bot role's permission-repair branch.
        with patch.object(channel, "permissions_for", return_value=discord.Permissions.none()):
            with self.assertRaisesRegex(UserError, '임베드 권한'):
                await publish_release(self.bot, self.guild)
        self.assertEqual(channel.messages, [])
        self.assertTrue(await publish_release(self.bot, self.guild))
        self.assertFalse(channel.overwrites_for(self.guild.me).mention_everyone)
        self.assertFalse(channel.permissions_for(self.member).mention_everyone)

    async def test_layout_applies_only_requested_changes_and_never_reapplies(self):
        guide_channel = await self.channel("guide")
        await guide_channel.edit(type=discord.ChannelType.text, name="내-가이드")
        guide_policy = guide_channel.overwrites
        await guide_channel.send("기존 가이드 글")
        community = self.guild.get_channel(await self.bot.store.get(self.guild.id, "category:community"))
        ops = self.guild.get_channel(await self.bot.store.get(self.guild.id, "category:ops"))
        questions = await self.channel("questions")
        questions.name = "내-질문-포럼"
        old_question = await self.guild.create_text_channel("질문-help", category=community)
        idea = await self.channel("ideas")
        old_idea = await self.guild.create_text_channel("아이디어-ideas", category=community)
        resources = await self.guild.create_text_channel("자료-resources", category=community)
        await resources.send("삭제할 자료")
        hiring = await self.channel("hiring")
        hiring.name = "내-구인-포럼"
        preview = await cosmetic_layout(self.guild, self.bot.store)
        self.assertIn("Staff로 이동할", preview)
        self.assertIn("영구 삭제할 자료 채널 1개", preview)
        self.assertEqual(guide_channel.type, discord.ChannelType.text)
        self.assertEqual(resources.category_id, community.id)

        await cosmetic_layout(self.guild, self.bot.store, apply=True)
        self.assertEqual(guide_channel.type, discord.ChannelType.news)
        self.assertEqual(guide_channel.name, "내-가이드")
        self.assertEqual(guide_channel.overwrites, guide_policy)
        self.assertEqual(guide_channel.messages[0].content, "기존 가이드 글")
        self.assertEqual((await self.channel("questions")).id, questions.id)
        self.assertEqual(questions.name, "내-질문-포럼")
        self.assertEqual(hiring.name, "내-구인-포럼")
        self.assertEqual((await self.channel("ideas")).id, idea.id)
        self.assertIsInstance(await self.channel("ideas"), discord.ForumChannel)
        for old in (old_question, old_idea):
            self.assertEqual(old.category_id, ops.id)
            self.assertFalse(old.permissions_for(self.visitor).view_channel)
        self.assertNotIn(resources, self.guild.channels)
        self.assertIsNone(await self.bot.store.get(self.guild.id, "channel:resources"))

        await guide_channel.edit(type=discord.ChannelType.text)
        self.assertIn("이미 적용", await cosmetic_layout(self.guild, self.bot.store, apply=True))
        self.assertEqual(guide_channel.type, discord.ChannelType.text)

    async def test_layout_corrects_previous_migration_and_deletes_archived_resources(self):
        store = self.bot.store
        guild = self.guild
        await store.set(guild.id, LEGACY_MIGRATION_KEY, True)
        community = guild.get_channel(await store.get(guild.id, "category:community"))
        staff = guild.get_channel(await store.get(guild.id, "category:ops"))
        original_idea = await self.channel("ideas")
        await original_idea.edit(name="보관-아이디어-ideas", category=staff)
        replacement = await guild.create_text_channel("아이디어-ideas", category=community)
        await store.set(guild.id, "channel:ideas", replacement.id)
        old_resources = await guild.create_forum("보관-자료-resources", category=staff)
        new_resources = await guild.create_text_channel("자료-resources", category=community)
        await store.set(guild.id, "channel:resources", new_resources.id)
        unrelated = await guild.create_text_channel("내-작업자료", category=staff)
        guide_channel = await self.channel("guide")
        await guide_channel.edit(type=discord.ChannelType.text)

        await cosmetic_layout(guild, store, apply=True)

        self.assertEqual((await self.channel("ideas")).id, original_idea.id)
        self.assertEqual(original_idea.category_id, community.id)
        self.assertEqual(original_idea.name, "아이디어-ideas")
        self.assertTrue(original_idea.permissions_for(self.member).send_messages)
        self.assertEqual(replacement.category_id, staff.id)
        self.assertNotIn(old_resources, guild.channels)
        self.assertNotIn(new_resources, guild.channels)
        self.assertIn(unrelated, guild.channels)
        self.assertEqual(guide_channel.type, discord.ChannelType.text)

    async def test_member_screening_account_age_and_manual_exception(self):
        self.visitor.pending = True
        with self.assertRaises(UserError):
            await verify_member(self.bot, self.guild, self.visitor.id, reviewer=self.staff)
        self.visitor.pending = False
        self.visitor.created_at = datetime.now(timezone.utc) - timedelta(days=1)
        with self.assertRaises(UserError):
            await verify_member(self.bot, self.guild, self.visitor.id)
        self.visitor.add_roles.assert_not_called()
        self.assertTrue(await verify_member(self.bot, self.guild, self.visitor.id, reviewer=self.staff))
        self.assertIn(self.roles["member"], self.visitor.roles)
        self.assertFalse(await verify_member(self.bot, self.guild, self.visitor.id))
        self.assertIn("수동 인증", (await self.channel("audit")).messages[-1].embeds[0].description)

    async def test_member_events_queue_while_log_permissions_are_unsafe(self):
        audit = await self.channel("audit")
        self.assertTrue(audit.permissions_for(self.staff).view_channel)
        self.assertFalse(audit.permissions_for(self.staff).send_messages)
        self.assertFalse(audit.permissions_for(self.staff).manage_messages)
        self.assertFalse(audit.permissions_for(self.member).view_channel)
        original = audit.overwrites
        exposed = dict(original)
        exposed[self.guild.default_role] = discord.PermissionOverwrite(view_channel=True)
        await audit.edit(overwrites=exposed)
        await self.bot.on_member_join(self.visitor)
        with patch.object(self.bot, "get_guild", return_value=self.guild):
            await self.bot.on_raw_member_remove(SimpleNamespace(guild_id=self.guild.id, user=self.visitor))
        self.assertFalse(audit.messages)
        self.assertEqual(len(await self.bot.store.pending_events(self.guild.id, "audit")), 2)
        self.assertTrue(any("채널 권한 불일치 · 로그-logs" in item for item in await inspect_layout(self.guild, self.bot.store)))
        await audit.edit(overwrites=original)
        await self.bot.operations.flush(self.guild)
        self.assertIn("입장", audit.messages[-2].embeds[0].description)
        self.assertIn("퇴장", audit.messages[-1].embeds[0].description)
        self.assertFalse(await self.bot.store.pending_events(self.guild.id, "audit"))

    async def test_approval_allows_basic_member_permissions_but_rejects_admin(self):
        self.roles["member"]._permissions = discord.Permissions(
            view_channel=True, send_messages=True, use_application_commands=True,
        ).value
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", self.payload())
        self.assertEqual(await self.bot.tickets.review(
            self.guild, channel, self.staff, True, "승인",
        ), "승인")
        self.assertIn(self.roles["developer"], self.member.roles)
        other = self.guild.member(877, [self.roles["member"]])
        channel = await self.bot.tickets.create(self.guild, other, "developer", self.payload())
        self.roles["developer"]._permissions = discord.Permissions(manage_roles=True).value
        with self.assertRaises(UserError):
            await self.bot.tickets.review(self.guild, channel, self.staff, True, "거부될 권한")
        other.add_roles.assert_not_awaited()

    async def test_owner_customizations_do_not_trigger_template_drift(self):
        await self.guild.create_text_channel("인증-verify")
        await apply_visibility(self.bot, self.guild, apply=True)
        channel = await self.channel("general")
        original = dict(channel.overwrites)
        changed = dict(original)
        changed[self.roles["member"]] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
        await channel.edit(overwrites=changed, name="소유자의-채팅")
        self.roles["member"]._permissions = discord.Permissions(use_application_commands=True).value
        self.roles["staff"]._permissions = discord.Permissions(administrator=True).value
        warnings = await inspect_layout(self.guild, self.bot.store)
        self.assertFalse(any("불일치" in item or "공개 채널" in item or "운영자 역할 과도한" in item for item in warnings))
        self.assertEqual(channel.overwrites, changed)
        exposed = dict(changed)
        exposed[self.guild.default_role] = discord.PermissionOverwrite(view_channel=True)
        await channel.edit(overwrites=exposed)
        self.assertIn("미인증자 공개 채널 확인 · 소유자의-채팅", await inspect_layout(self.guild, self.bot.store))
        self.assertEqual(channel.overwrites, exposed)

    async def test_diagnostics_detect_custom_role_bypass_without_mutation(self):
        await self.guild.create_text_channel("인증-verify")
        await apply_visibility(self.bot, self.guild, apply=True)
        role = self.guild.make_role("외부 역할")
        channel = await self.channel("general")
        changed = dict(channel.overwrites)
        changed[role] = discord.PermissionOverwrite(view_channel=True)
        await channel.edit(overwrites=changed)
        self.assertTrue(any("미인증 추가 역할 접근 확인" in item for item in
                            await inspect_layout(self.guild, self.bot.store)))
        self.assertEqual(channel.overwrites, changed)

    async def test_audit_names_and_permission_changes_are_readable(self):
        entry = SimpleNamespace(
            guild=self.guild, id=991, user_id=self.staff.id, user=self.staff,
            action=discord.AuditLogAction.role_update,
            target=self.roles["member"], created_at=datetime.now(timezone.utc),
            before=SimpleNamespace(permissions=discord.Permissions(send_messages=True)),
            after=SimpleNamespace(permissions=discord.Permissions(manage_roles=True)),
        )
        await self.bot.operations.audit(entry)
        text = (await self.channel("security_log")).messages[-1].embeds[0].description
        self.assertIn(self.staff.name, text)
        self.assertIn(self.roles["member"].name, text)
        self.assertIn("추가: 역할 관리", text)
        self.assertIn("제거: 메시지 보내기", text)

    async def test_all_market_access_after_verification_gate(self):
        await self.guild.create_text_channel("인증-verify")
        await apply_visibility(self.bot, self.guild, apply=True)
        developer = self.guild.member(898, [self.roles["member"], self.roles["developer"]])
        for key in ("hiring", "portfolio"):
            channel = await self.channel(key)
            self.assertFalse(channel.permissions_for(self.visitor).view_channel)
            for person in (self.member, developer):
                self.assertTrue(channel.permissions_for(person).view_channel)
                self.assertTrue(channel.permissions_for(person).send_messages_in_threads)
                self.assertEqual(channel.permissions_for(person).send_messages,
                                 key != "portfolio" or person is developer)

    async def test_audit_event_is_deduplicated_across_gateway_and_poll(self):
        entry = SimpleNamespace(guild=self.guild, id=901, user_id=self.staff.id,
                                action=discord.AuditLogAction.channel_delete,
                                target=discord.Object(id=902), created_at=datetime.now(timezone.utc))
        await self.bot.on_audit_log_entry_create(entry)
        async def history(**kwargs):
            yield entry
        self.guild.audit_logs = history
        await self.bot.operations.catch_up(self.guild)
        await self.bot.operations.flush(self.guild)
        self.assertEqual(await self.bot.store.get(self.guild.id, "audit:cursor"), entry.id)
        log_channel = await self.channel("security_log")
        self.assertEqual(len(log_channel.messages), 1)
        self.assertIn("채널 삭제", log_channel.messages[0].embeds[0].description)

    async def test_existing_ticket_blocks_resending_without_overriding_owner_permissions(self):
        payload = self.payload()
        channel = await self.bot.tickets.create(self.guild, self.member, "developer", payload)
        await channel.edit(overwrites={self.guild.default_role: discord.PermissionOverwrite(view_channel=True)})
        with self.assertRaises(UserError):
            await self.bot.tickets.create(self.guild, self.member, "developer", payload)
        self.assertTrue(channel.permissions_for(self.visitor).view_channel)

    async def test_backup_can_restore_records(self):
        await self.bot.store.reserve(self.guild.id, 77, "feedback", {"제목": "sample", "내용": "record"})
        path = await backup(self.settings.database)
        with sqlite3.connect(path) as restored:
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(restored.execute("SELECT owner_id FROM tickets").fetchone()[0], 77)

    async def test_activity_access_matrix_and_no_automatic_restore(self):
        await self.guild.create_text_channel("인증-verify")
        for key in FORUM_KEYS:
            await (await self.channel(key)).edit(overwrites={self.guild.default_role: discord.PermissionOverwrite(view_channel=False)})
        before = {c.id: c.overwrites for c in self.guild.channels}
        await repair_activity(self.bot, self.guild)
        self.assertEqual(before, {c.id: c.overwrites for c in self.guild.channels})
        await repair_activity(self.bot, self.guild, apply=True)
        developer = self.guild.member(801, [self.roles["member"], self.roles["developer"]])
        field_member = self.guild.member(802, [self.roles["member"], self.roles["field:gfx"]])
        unverified_dev = self.guild.member(803, [self.roles["developer"]])
        for key in FORUM_KEYS:
            channel = await self.channel(key)
            self.assertIsInstance(channel, discord.ForumChannel)
            self.assertEqual(channel.slowmode_delay, 0)
            self.assertEqual(channel.default_thread_slowmode_delay, 0)
            for member in (self.member, developer, field_member):
                effective = channel.permissions_for(member)
                self.assertTrue(effective.view_channel)
                self.assertTrue(effective.send_messages_in_threads)
                thread_permissions = discord.Thread.permissions_for(SimpleNamespace(parent=channel), member)
                self.assertTrue(thread_permissions.attach_files)
                self.assertTrue(thread_permissions.embed_links)
                self.assertEqual(effective.send_messages, key != "portfolio" or member is not self.member)
            self.assertFalse(channel.permissions_for(self.visitor).view_channel)
            self.assertFalse(channel.permissions_for(unverified_dev).view_channel)
        portfolio = await self.channel("portfolio")
        self.assertNotEqual(portfolio.category_id, (await self.channel("hiring")).category_id)
        self.assertTrue((await self.channel("general")).permissions_for(self.member).send_messages)
        self.assertTrue((await self.channel("lounge")).permissions_for(self.member).connect)
        self.assertFalse((await self.channel("announcements")).permissions_for(self.member).send_messages)
        self.assertFalse((await self.channel("audit")).permissions_for(self.member).view_channel)
        counts = len(self.guild.channels)
        await repair_activity(self.bot, self.guild, apply=True)
        self.assertEqual(counts, len(self.guild.channels))
        await portfolio.edit(name="소유자-포폴")
        with patch.object(self.bot, "get_guild", return_value=self.guild), patch("ddh.bot.publish_release", new_callable=AsyncMock):
            await self.bot.on_ready()
        self.assertEqual(portfolio.name, "소유자-포폴")

    async def test_activity_converts_text_without_losing_history_and_recovers(self):
        await self.guild.create_text_channel("인증-verify")
        old_forum = await self.channel("pictures")
        self.guild.channels.remove(old_forum)
        old = await self.guild.create_text_channel("사진-pics", category=self.guild.get_channel(old_forum.category_id))
        message = await old.send(content="기존 작품 글")
        await self.bot.store.set(self.guild.id, "channel:pictures", old.id)
        original = self.bot.store.set
        async def fail_once(guild_id, key, value):
            if key == "channel:pictures":
                raise RuntimeError("interrupted before channel ID saved")
            return await original(guild_id, key, value)
        with patch.object(self.bot.store, "set", side_effect=fail_once), self.assertRaises(RuntimeError):
            await repair_activity(self.bot, self.guild, apply=True)
        count = len(self.guild.channels)
        await repair_activity(self.bot, self.guild, apply=True)
        self.assertEqual(count, len(self.guild.channels))
        self.assertIsInstance(await self.channel("pictures"), discord.ForumChannel)
        self.assertIn(old, self.guild.channels)
        self.assertEqual(old.messages[0], message)
        self.assertFalse(old.permissions_for(self.member).send_messages)
        self.assertTrue(old.permissions_for(self.member).view_channel)

    async def test_activity_removes_privileged_member_grants_only(self):
        await self.guild.create_text_channel("인증-verify")
        self.roles["member"]._permissions = discord.Permissions(manage_roles=True, send_messages=True).value
        self.roles["staff"]._permissions = discord.Permissions(administrator=True).value
        await repair_activity(self.bot, self.guild, apply=True)
        self.assertFalse(self.roles["member"].permissions.manage_roles)
        self.assertTrue(self.roles["member"].permissions.send_messages)
        self.assertTrue(self.roles["staff"].permissions.administrator)

    async def test_activity_preflight_refuses_missing_tracked_channel(self):
        await self.guild.create_text_channel("인증-verify")
        self.guild.channels.remove(await self.channel("ideas"))
        before = {c.id: c.overwrites for c in self.guild.channels}
        with self.assertRaises(UserError):
            await repair_activity(self.bot, self.guild, apply=True)
        self.assertEqual(before, {c.id: c.overwrites for c in self.guild.channels})

    async def test_status_shows_version_and_private_revision(self):
        interaction = SimpleNamespace(guild=self.guild, user=SimpleNamespace(id=self.guild.owner_id))
        self.bot.release_sha = "a" * 40
        group = DDHCommands(self.bot)
        with patch("ddh.bot.reply", new_callable=AsyncMock) as reply:
            await group.status.callback(group, interaction)
            self.assertIn(__version__, reply.call_args.args[1])
            self.assertIn("a" * 12, reply.call_args.args[1])
            interaction.user = self.member
            await group.status.callback(group, interaction)
            self.assertNotIn("a" * 12, reply.call_args.args[1])

    async def test_slash_command_payloads_are_valid(self):
        group = DDHCommands(self.bot)
        public, management = split_commands(group)
        self.assertEqual({c.name for c in public.commands}, PUBLIC)
        self.assertEqual(len(PUBLIC), 11)
        self.assertEqual({c.name for c in management.commands}, {"weekly", "studio", "setup", "panels", "notices", "updates",
            "security", "check", "verify", "visibility", "activity", "commissions", "reviews", "logs"})
        for part in (public, management):
            self.assertLess(len(json.dumps(part.to_dict(self.bot.tree))), 10000)
            self.assertTrue(all(c.binding is group and c.parent is part for c in part.commands))


class PureTests(unittest.TestCase):
    def test_release_embed_has_no_source_account_link_or_commit_hash(self):
        revision = "2" * 40
        with patch("ddh.updates._git", return_value="ddh/updates.py"):
            card = release_embed("1" * 40, revision)
        visible = json.dumps(card.to_dict(), ensure_ascii=False).lower()
        self.assertNotIn("github", visible)
        self.assertNotIn("rho12435678", visible)
        self.assertNotIn("https://", visible)
        self.assertNotIn(revision, visible)
        self.assertIn("애니메이션", visible)

    def test_release_notes_never_repeat_untrusted_commit_messages(self):
        revision = "4" * 40
        source = "account-name : @everyone https://github.com/example"
        with patch("ddh.updates._git", return_value=source):
            card = release_embed("3" * 40, revision)
        self.assertNotIn("account-name", card.fields[0].value)
        self.assertNotIn("@everyone", card.fields[0].value)
        self.assertNotIn("github", card.fields[0].value.lower())

    def test_security_rules_are_scoped_and_non_destructive(self):
        rules = specifications()
        self.assertEqual(len(rules), 3)
        self.assertTrue(all(name.startswith("DDH |") for name, _, _ in rules))
        invite_rule = rules[0][1]
        self.assertEqual(invite_rule.type, discord.AutoModRuleTriggerType.keyword)
        self.assertIn("*discord.gg/*", invite_rule.keyword_filter)
        self.assertNotIn("github.com/", invite_rule.keyword_filter)
        self.assertEqual(rules[1][1].type, discord.AutoModRuleTriggerType.spam)
        self.assertEqual(rules[2][1].mention_limit, 5)

    def test_kst_schedule_handles_day_boundaries_and_interval(self):
        self.assertIsNone(due_date(datetime(2026, 11, 12, 8, 59, tzinfo=timezone.utc), date(2026, 11, 12), 18, 2))
        self.assertEqual(due_date(datetime(2026, 11, 12, 9, tzinfo=timezone.utc), date(2026, 11, 12), 18, 2), date(2026, 11, 12))
        self.assertIsNone(due_date(datetime(2026, 11, 13, 10, tzinfo=timezone.utc), date(2026, 11, 12), 18, 2))

    def test_bad_payloads_cannot_inject_roles(self):
        with self.assertRaises(UserError):
            validate_payload("payment", {})
        with self.assertRaises(UserError):
            validate_payload("developer", {"_fields": ["staff"], "Roblox 사용자명·프로필": "x",
                                           "포트폴리오 링크": "https://example.com", "경력·도구·본인 담당 부분": "x"})
        self.assertEqual(set(FIELDS), {"gfx", "animation", "modeling"})

    def test_config_fails_closed_without_new_guild(self):
        with patch.dict(os.environ, {"TOKEN": "test"}, clear=True), patch("config.load_dotenv"):
            with self.assertRaisesRegex(ValueError, "DDH_GUILD_ID"):
                Settings.from_env()
        with patch.dict(os.environ, {"TOKEN": "test", "DDH_GUILD_ID": "123456789012345678"}, clear=True), patch("config.load_dotenv"):
            settings = Settings.from_env()
            self.assertEqual(settings.database, Path("data/ddh.db"))
            self.assertEqual(settings.notice_hour, 18)

    def test_overwrites_cannot_accidentally_leak_private_category(self):
        guild = Guild()
        staff = guild.make_role("staff")
        admin = guild.make_role("admin")
        policy = overwrites(guild, {"staff": staff, "admin": admin}, "private")
        self.assertFalse(policy[guild.default_role].view_channel)
        self.assertEqual(set(policy), {guild.default_role, guild.me, staff, admin})
