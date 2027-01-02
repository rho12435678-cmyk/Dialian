"""DDH 2.1 owner-only preview. No background rename, deletion or publication."""
import json
import unicodedata
from dataclasses import dataclass, field

import discord

from ddh.blueprint import (CHANNELS, CHANNEL_ICONS, DESCRIPTION, ICONS_KEY, LEGACY_DESCRIPTION,
                           ORIGINAL_FIELD_ROLES, RETIRED_FIELDS)
from ddh.channels import fetch_supported_channels
from ddh.commission_views import CommissionActions
from ddh.commissions import ensure_private, status_panel
from ddh.content import add_starter, publish_guide
from ddh.invite_event import KEY as INVITE_KEY
from ddh.participation import report
from ddh.requester import BUTTON as REQUESTER_BUTTON
from ddh.reviews import send_once
from ddh.server import UserError, channel_for, require_guild, roles_for
from ddh.store import utcnow
from ddh.tickets import ticket_icon
from ddh.views import GuardedView, reply

REASON = "DDH 소유자 확인 · 작업실 채널과 종료 분야 정리"
BUTTON = "ddh:commission:reassign:v1"


@dataclass
class Plan:
    # Only the approved objects and existing names may be changed.
    renames: dict = field(default_factory=dict)
    remove: dict = field(default_factory=dict)
    held: list = field(default_factory=list)
    panels: dict = field(default_factory=dict)
    intro: dict = field(default_factory=dict)
    description: bool = False

    def summary(self):
        lines = [f"**채널 이름 앞에 이모지 추가 · {len(self.renames)}개**",
                 "  ".join(name for _, name in self.renames.values()) or "변경 없음",
                 f"진행 중 의뢰 버튼 확인 {len(self.panels)}개 · 새 티켓에도 분야별 이모지 사용",
                 "서버 소개 변경" if self.description else "서버 소개 유지",
                 "안내 확인 · " + (" / ".join(self.intro) or "연결 없음")]
        if self.description:
            lines.append(DESCRIPTION)
        if self.held:
            lines.append("**그대로 유지**\n" + "\n".join(self.held))
        lines.append("**영구 삭제할 이전 분야 역할**")
        for rid, (key, name, holders) in self.remove.items():
            lines.append(f"• {name} · 보유 {len(holders)}명 · ID {rid}")
        lines.append("삭제하면 모든 보유자에게서 사라지며 같은 ID로 복구할 수 없습니다."
                     if self.remove else "삭제 대상 없음")
        return "\n".join(lines)


def prefix(plan, channels, channel, icon):
    name = channel.name
    if (not name or any(unicodedata.category(c) in {"So", "Sk"} for c in name[:3])
            or name.startswith(("보관-", "종료-"))):
        return
    target = icon + "・" + name
    if len(target) > 100 or any(c.name == target for c in channels.values()):
        plan.held.append(f"{channel.mention} · 이름 길이 또는 중복")
    elif not channel.permissions_for(channel.guild.me).manage_channels:
        plan.held.append(f"{channel.mention} · 채널 관리 권한 부족")
    else:
        plan.renames[channel.id] = (name, target)


def role_plan(plan, guild, state, roles, channels, members, tickets):
    busy = set()
    for ticket in tickets:
        fields = json.loads(ticket["fields"])
        if ticket["kind"] == "commission":
            busy.add(fields.get("_field"))
        if ticket["kind"] == "developer" and ticket.get("decision") in ("approving", "pending"):
            busy.update(fields.get("_fields", []))
    for key in RETIRED_FIELDS:
        rid = state.get(f"role:field:{key}")
        original = ORIGINAL_FIELD_ROLES[key]
        role = roles.get(rid)
        if not role:
            if any(r.name in (original, "보관・" + original) for r in roles.values()):
                plan.held.append(f"{original} · 저장된 ID 불일치")
            continue
        if key in busy:
            why = "진행 중인 의뢰·신청"
        elif (role.is_default() or role.managed or role.name not in (original, "보관・" + original)
              or sum(v == rid for k, v in state.items() if k.startswith("role:")) != 1):
            why = "직접 변경한 역할 또는 ID 충돌"
        elif role >= guild.me.top_role or not guild.me.guild_permissions.manage_roles:
            why = "역할 순서 또는 관리 권한"
        elif role.permissions.value or any(
                c.overwrites_for(role) not in (discord.PermissionOverwrite(), c.overwrites_for(guild.default_role))
                for c in channels.values()):
            why = "별도 서버·채널 권한"
        else:
            plan.remove[rid] = (key, role.name, frozenset(m.id for m in members if role in m.roles))
            continue
        plan.held.append(f"{original} · {why}")


async def inspect_studio(bot, guild, actor_id):
    require_guild(guild, bot.settings)
    if actor_id != guild.owner_id:
        raise UserError("서버 소유자만 사용할 수 있습니다.")
    live = await bot.fetch_guild(guild.id)
    if actor_id != live.owner_id:
        raise UserError("현재 서버 소유자를 확인해 주세요.")
    await bot.tickets.ready(guild)
    state = await bot.store.settings(guild.id)
    channels = {c.id: c for c in await fetch_supported_channels(guild)}
    roles = {r.id: r for r in await guild.fetch_roles()}
    members = [m async for m in guild.fetch_members(limit=None)]
    opened = await bot.store.tickets(guild.id, "open")
    creating = await bot.store.tickets(guild.id, "creating")
    plan = Plan(description=live.description in (None, "", LEGACY_DESCRIPTION))
    role_plan(plan, guild, state, roles, channels, members, opened + creating)
    specs = {c.key: c for c in CHANNELS}
    for key, icon in CHANNEL_ICONS.items():
        identifier = INVITE_KEY + ":board" if key == "invite_board" else "channel:" + key
        cid = state.get(identifier)
        channel = channels.get(cid)
        spec = specs.get(key)
        kind = discord.ForumChannel if spec and spec.forum else (
            discord.VoiceChannel if spec and spec.voice else discord.TextChannel)
        if not channel:
            if spec or cid:
                plan.held.append(f"{spec.name if spec else key} · 연결 없음")
            continue
        if (not isinstance(channel, kind)
                or any(k.startswith("channel:") and k != identifier and v == cid for k, v in state.items())
                or any(t["channel_id"] == cid for t in opened + creating)):
            plan.held.append(f"{channel.mention} · 연결 충돌")
            continue
        prefix(plan, channels, channel, icon)
        if key == "guide" or key == "verification":
            plan.intro[key] = (cid, state.get("message:" + key))
    # Custom channels are in scope only within an already connected DDH category.
    known = {v for k, v in state.items() if k.startswith("channel:") and type(v) is int}
    known.update(t["channel_id"] for t in opened + creating)
    known.add(state.get(INVITE_KEY + ":board"))
    categories = {v for k, v in state.items() if k.startswith("category:") and type(v) is int}
    for channel in channels.values():
        if (channel.id in known or not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel))
                or channel.category_id not in categories or (getattr(channel, "topic", "") or "").startswith("DDH ticket:")):
            continue
        fallback = "🎙️" if isinstance(channel, discord.VoiceChannel) else (
            "🗃️" if isinstance(channel, discord.ForumChannel) else "💬")
        icon = next((emoji for keyword, emoji in (
            ("후기", "⭐"), ("공지", "📢"), ("규칙", "📜"), ("인증", "✅"), ("강좌", "📚"),
            ("의뢰", "📩"), ("커미션", "📩"), ("작품", "🖼️"), ("피드백", "📝"), ("질문", "💡"),
            ("애니", "🎞️"), ("animation", "🎞️"), ("gfx", "🎨"), ("모델", "🧊"), ("model", "🧊"), ("이벤트", "🎉"),
            ("자료", "📂"), ("홍보", "📣"), ("로그", "🗂️")) if keyword in channel.name.lower()), fallback)
        prefix(plan, channels, channel, icon)
    for ticket in opened:
        channel = channels.get(ticket["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            continue
        prefix(plan, channels, channel, ticket_icon(ticket))
        if ticket["kind"] == "commission" and ticket["stage"] != "delivered":
            plan.panels[ticket["id"]] = (channel.id, state.get(f"message:commission:{ticket['id']}"))
    return plan, state, roles, channels, members


async def refresh_intro(bot, guild, key, channel, mid):
    message = None
    if mid:
        try:
            message = await channel.fetch_message(mid)
        except discord.NotFound:
            pass
    if not message:
        if key == "guide":
            await publish_guide(bot, guild)
            return
        raise UserError("기존 인증 안내 연결 없음")
    if (message.author.id != guild.me.id or len(message.embeds) != 1
            or message.embeds[0].footer.text != f"DDH:{key}:v1"):
        raise UserError("봇의 기존 안내가 아님")
    original = message.embeds[0]
    card = discord.Embed.from_dict(original.to_dict())
    if card.description:
        card.description = card.description.replace(LEGACY_DESCRIPTION, DESCRIPTION)
    if key == "guide":
        add_starter(card)
    if original.to_dict() != card.to_dict():
        await message.edit(embed=card, allowed_mentions=discord.AllowedMentions.none())


async def refresh_actions(bot, guild, channel, tid, mid):
    ticket = await bot.tickets.current(guild, channel.id)
    if ticket["id"] != tid or ticket["kind"] != "commission":
        raise UserError("의뢰 연결 불일치")
    await ensure_private(bot, guild, channel, ticket)
    if mid:
        try:
            msg = await channel.fetch_message(mid)
        except discord.NotFound:
            pass
        else:
            if (msg.author.id != guild.me.id or len(msg.embeds) != 1
                    or msg.embeds[0].footer.text != f"DDH:commission:{tid}:v1"):
                raise UserError("기존 패널 표식 확인 필요")
            if not {BUTTON, REQUESTER_BUTTON} <= {getattr(item, "custom_id", None) for row in msg.components for item in row.children}:
                await msg.edit(view=CommissionActions(bot), allowed_mentions=discord.AllowedMentions.none())
            return
    await status_panel(bot, guild, channel, ticket)


async def apply_studio(bot, guild, actor_id, approved):
    async with bot.mutation_lock:
        plan, _, roles, channels, _ = await inspect_studio(bot, guild, actor_id)
        if plan != approved:
            raise UserError("미리보기 이후 변경 대상이 달라졌습니다. /운영 studio로 다시 확인해 주세요.")
        done, failed = [], []

        async def apply(label, action):
            try:
                await action
            except (discord.HTTPException, UserError) as error:
                reason = str(error) if isinstance(error, UserError) else f"Discord {error.status}"
                failed.append(f"{label} · {reason}")
                return False
            done.append(label)
            return True

        await bot.store.set(guild.id, ICONS_KEY, True)
        if plan.description:
            await apply("서버 소개", guild.edit(description=DESCRIPTION, reason=REASON))
        for key, (cid, mid) in plan.intro.items():
            await apply(key, refresh_intro(bot, guild, key, channels[cid], mid))
        for tid, (cid, mid) in plan.panels.items():
            await apply(f"의뢰 #{tid}", refresh_actions(bot, guild, channels[cid], tid, mid))
        for cid, (_, name) in plan.renames.items():
            await apply(name, channels[cid].edit(name=name, reason=REASON))
        if plan.remove:
            # A rate-limited rename can take time. Recheck authority, dependencies and role holders.
            fresh, _, roles, _, _ = await inspect_studio(bot, guild, actor_id)
            for rid, expected in plan.remove.items():
                key, name, _ = expected
                if fresh.remove.get(rid) != expected:
                    failed.append(f"{name} · 삭제 직전 상태 변경")
                    continue
                if await apply("역할 삭제 " + name, roles[rid].delete(reason=REASON)):
                    await bot.store.set(guild.id, "role:field:" + key, None)
        lines = [f"**DDH 작업실 · 처리 {len(done)}건**", " · ".join(done), "새 티켓 이모지와 인증 직후 안내 적용"]
        if failed:
            lines.append("**미적용 · 확인 후 /운영 studio에서 재시도**\n" + "\n".join(failed))
        if plan.held:
            lines.append("보존 · " + " / ".join(plan.held))
        return "\n".join(lines)


class StudioConfirm(GuardedView):
    def __init__(self, bot, actor_id, plan):
        super().__init__(bot, timeout=300)
        self.actor_id, self.plan = actor_id, plan
        if plan.remove:
            self.apply.label = f"적용 및 이전 역할 {len(plan.remove)}개 영구 삭제"
            self.apply.style = discord.ButtonStyle.danger

    @discord.ui.button(label="채널·안내 적용", style=discord.ButtonStyle.primary)
    async def apply(self, interaction, button):
        if interaction.user.id != self.actor_id:
            raise UserError("미리보기를 요청한 서버 소유자만 적용할 수 있습니다.")
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await apply_studio(self.bot, interaction.guild, interaction.user.id, self.plan)
        self.stop()
        for start in range(0, len(result), 1850):
            await reply(interaction, result[start:start + 1850])
        await offer_welcome(self.bot, interaction)


async def show_studio(bot, interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    plan, state, roles, _, members = await inspect_studio(bot, guild, interaction.user.id)
    stats = await report(guild, state, roles, members)
    if interaction.user.id != (await bot.fetch_guild(guild.id)).owner_id:
        raise UserError("소유자가 변경되어 미리보기를 중단했습니다.")
    text = stats + "\n\n**적용 전 미리보기 · 5분간 유효**\n" + plan.summary()
    for start in range(0, len(text), 1850):
        extra = {}
        if start + 1850 >= len(text):
            extra["view"] = StudioConfirm(bot, interaction.user.id, plan)
        await interaction.followup.send(text[start:start + 1850], ephemeral=True, **extra,
                                        allowed_mentions=discord.AllowedMentions.none())
    if state.get(ICONS_KEY):
        await offer_welcome(bot, interaction)


WELCOME = "studio:welcome:2.1"


async def welcome(bot, guild):
    member = (await roles_for(guild, bot.store, keys=("member",)))["member"]
    news = await channel_for(guild, bot.store, "announcements")
    if not isinstance(news, discord.TextChannel) or not news.permissions_for(member).view_channel:
        raise UserError("멤버가 볼 수 있는 공지 채널을 확인해 주세요.")
    card = discord.Embed(title="🎬 DDH 작업실 · GFX · 애니메이션 · 모델링",
                         description=DESCRIPTION, colour=0x42C6DB)
    for key, title, text in (
        ("pictures", "연습작도 환영해요", "이번 주 주제는 **착지**입니다. 캐릭터가 땅에 닿는 순간을 한 장의 GFX나 3초 동작으로 표현하거나, 착지할 발판을 모델링해 보세요. 이전에 만든 작업도 좋아요."),
        ("questions", "함께 배우기", "그림자가 너무 진한가요? 발이 미끄러져 보이나요? 막힌 지점을 하나만 질문해 주세요. 다른 분의 글에는 좋은 점 하나와 다음에 시도할 점 하나를 남겨 주세요."),
        ("commission_panel", "제작 의뢰", "GFX·애니메이션·모델링 중 원하는 분야와 작가를 선택하고 비공개 티켓에서 일정과 조건을 상의하세요."),
    ):
        target = await channel_for(guild, bot.store, key)
        if not target.permissions_for(member).view_channel:
            raise UserError(f"멤버의 {title} 채널 접근 권한을 먼저 확인해 주세요.")
        card.add_field(name=title, value=f"{target.mention} · {text}", inline=False)
    return news, card


async def offer_welcome(bot, interaction):
    guild = interaction.guild
    if await bot.store.get(guild.id, WELCOME):
        return
    try:
        news, card = await welcome(bot, guild)
    except UserError as error:
        await reply(interaction, f"소개 공지 보류 · {error}")
        return
    await interaction.followup.send(f"선택 사항 · {news.mention}에 멘션 없이 한 번만 게시합니다.",
                                    embed=card, view=WelcomeConfirm(bot, news.id, card), ephemeral=True,
                                    allowed_mentions=discord.AllowedMentions.none())


class WelcomeConfirm(GuardedView):
    def __init__(self, bot, channel_id, card):
        super().__init__(bot, timeout=300)
        self.channel_id, self.card = channel_id, card.to_dict()

    @discord.ui.button(label="소개 공지 1회 게시", style=discord.ButtonStyle.primary)
    async def publish(self, interaction, button):
        guild = interaction.guild
        require_guild(guild, self.bot.settings)
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.bot.mutation_lock:
            if (interaction.user.id != (await self.bot.fetch_guild(guild.id)).owner_id
                    or not await self.bot.store.get(guild.id, ICONS_KEY)):
                raise UserError("적용 후 현재 서버 소유자만 공지할 수 있습니다.")
            if await self.bot.store.get(guild.id, WELCOME):
                raise UserError("이미 게시한 소개 공지입니다.")
            news, card = await welcome(self.bot, guild)
            if news.id != self.channel_id or card.to_dict() != self.card:
                raise UserError("채널 연결이 바뀌었습니다. 미리보기를 다시 확인해 주세요.")
            if not news.permissions_for(guild.me).read_message_history:
                raise UserError("중복 방지를 위해 공지 채널의 메시지 기록 읽기 권한이 필요합니다.")
            started = await self.bot.store.get(guild.id, WELCOME + ":started") or utcnow()
            await self.bot.store.set(guild.id, WELCOME + ":started", started)
            msg = await send_once(self.bot, news, WELCOME, card, started)
            await self.bot.store.set(guild.id, WELCOME, msg.id)
        self.stop()
        await reply(interaction, f"{news.mention}에 작업실 소개를 게시했습니다.")
