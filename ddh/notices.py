"""KST reminders with a durable ledger and Discord-side crash recovery."""
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import discord

from ddh.blueprint import FIELD_COLOURS
from ddh.content import guide, guide_link
from ddh.server import channel_for, require_guild

KST = ZoneInfo("Asia/Seoul")
CHAT_GUIDE_KEY = "owner:chat_guide_enabled"
OWNER_NOTICES_KEY = "owner:notices_enabled"
CHAT_START = date(2026, 11, 22)
CHAT_INTERVAL = 2


async def chat_tip(guild, store, day):
    """One activity per scheduled day, selected without another counter."""
    prompts = (
        ("🎨 GFX · 조명 피드백", "“얼굴에 그림자가 너무 진한가요?”",
         "렌더 한 장 올리기", "pictures", FIELD_COLOURS["gfx"]),
        ("🎬 애니메이션 · 동작 피드백", "“착지할 때 발이 미끄러져 보이나요?”",
         "3초 영상 올리기", "pictures", FIELD_COLOURS["animation"]),
        ("💡 어디서 막혔나요?", "사용한 도구와 시도해 본 방법을 알려 주세요.",
         "질문 남기기", "questions", 0x5865F2),
        ("📩 GFX · 애니메이션 · 모델링 의뢰", "원하는 작업과 마감일을 준비해 주세요.",
         "비공개 상담 시작", "commission_panel", 0xF39C12),
        ("🧊 모델링 · 형태 피드백", "“이 소품을 멀리서 봐도 형태가 잘 보이나요?”",
         "모델 스크린샷 올리기", "pictures", FIELD_COLOURS["modeling"]),
    )
    index = (day - CHAT_START).days // CHAT_INTERVAL
    title, prompt, action, key, colour = prompts[index % len(prompts)]
    target = await guide_link(guild, store, key)
    more = await guide_link(guild, store, "guide")
    return discord.Embed(title=title, colour=colour,
                         description=f"{prompt}\n{action} → {target}\n\nDDH 이용 안내 → {more}")


def due_date(now, setup_date, hour, interval):
    local = now.astimezone(KST)
    days = (local.date() - setup_date).days
    if days < 0 or days % interval or local.hour < hour:
        return None
    return local.date()


async def publish_due(bot, guild, now=None, *, chat=False):
    require_guild(guild, bot.settings)
    if not await bot.store.get(guild.id, "setup_complete", False):
        return False
    now = now or datetime.now(timezone.utc)
    if chat:
        if not await bot.store.get(guild.id, CHAT_GUIDE_KEY, True):
            return False
        day = due_date(now, CHAT_START, 18, CHAT_INTERVAL)
    else:
        if not await bot.store.get(guild.id, OWNER_NOTICES_KEY, False):
            return False
        started = await bot.store.get(guild.id, "setup_at")
        if not started:
            return False
        day = due_date(now, datetime.fromisoformat(started).astimezone(KST).date(),
                       bot.settings.notice_hour, bot.settings.notice_interval_days)
    if day is None:
        return False
    async with bot.mutation_lock:
        key = f"chat-guide:{day.isoformat()}" if chat else f"notice:{day.isoformat()}"
        if await bot.store.get(guild.id, key):
            return False
        channel = await channel_for(guild, bot.store, "general" if chat else "announcements")
        legacy_marker = f"DDH:{key}:v1"
        marker = f"DDH 작업실  ·  {day:%Y.%m.%d}" if chat else legacy_marker
        # A send may have succeeded just before the process/DB failed.
        async for message in channel.history(limit=None, after=datetime.combine(day, time.min, KST)):
            if message.author.id == guild.me.id and any(e.footer.text in (marker, legacy_marker) for e in message.embeds):
                await bot.store.set(guild.id, key, message.id)
                return False
        card = await chat_tip(guild, bot.store, day) if chat else await guide(guild, bot.store)
        card.set_footer(text=marker)
        message = await channel.send(embed=card, allowed_mentions=discord.AllowedMentions.none())
        await bot.store.set(guild.id, key, message.id)
        return True
