"""Discord-only DDH release notifications.

Source control is used privately for detecting a new deployment. Public Discord
messages never include the repository owner, URL, commit hash, author, or
unreviewed Git commit subjects.
"""
import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import discord

from ddh.contest import KEY as CONTEST_KEY, heading
from ddh.blueprint import STUDIO_KEY
from ddh.server import UserError, channel_for, require_guild, roles_for

log = logging.getLogger(__name__)
REPOSITORY = Path(__file__).resolve().parents[1]
SHA = re.compile(r"[0-9a-f]{40}\Z")
# Keep the original 2.0 announcement and deduplication key across maintenance releases.
RELEASE_ID = "2.0.0"
RELEASE_NOTICES_KEY = f"release:{RELEASE_ID}:enabled"
RELEASE_SENT_KEY = f"release:{RELEASE_ID}:sent"
# Only the two requested editions share the owner-controlled announcement switch.
RELEASE_ANNOUNCEMENTS_ALLOWED = True


def release_announcements_allowed():
    return RELEASE_ANNOUNCEMENTS_ALLOWED


def _git(*args):
    try:
        output = subprocess.run(
            ["git", "-C", str(REPOSITORY), *args],
            check=True, capture_output=True, text=True, timeout=5,
        )
        return output.stdout.strip()
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return ""


def deployed_revision():
    """Private revision used solely to tell whether new code was deployed."""
    revision = _git("rev-parse", "--verify", "HEAD")
    return revision if SHA.fullmatch(revision) else None


def release_embed(previous=None, revision=None, *, marker=None, links=None):
    """This edition announces the completed studio transition only."""
    def link(key, fallback):
        return (links or {}).get(key, fallback)

    card = discord.Embed(
        title="DDH 2.0  ·  Roblox GFX와 애니메이션에 집중합니다",
        description="안녕하세요, DDH 운영자 Dial입니다.\n\n"
            "여러 개발 분야를 동시에 운영하려면 분야마다 담당자를 모집하고 작업을 관리해야 합니다. "
            "지금은 두 분야에서 서로 배우고, 완성한 작품을 보여 주고, 의뢰까지 이어 갈 수 있도록 DDH의 방향을 바꿉니다.",
        colour=0x7767E6, timestamp=datetime.now(timezone.utc),
    )
    sections = (
        ("01  ┃  작업 이야기와 질문",
         f"{link('general', '채팅')}에서 작업 중인 장면과 아이디어를 나눠 주세요. "
         f"{link('questions', '배움과 질문')}에서는 GFX의 조명·카메라 구도·렌더링, 애니메이션의 리깅·포즈·타이밍을 함께 배웁니다. "
         "사용한 도구와 막힌 부분을 이미지나 짧은 영상으로 보여 주시면 답하기 쉬워요."),
        ("02  ┃  작품 공유와 포트폴리오",
         f"연습작과 작업 과정은 {link('pictures', '작품 공유')}에 올리고 원하는 피드백을 적어 주세요. "
         f"{link('portfolio', '포트폴리오')}에는 승인된 개발자가 대표작과 의뢰 가능 여부를 올립니다. 멤버는 댓글로 문의할 수 있어요."),
        ("03  ┃  작가 신청과 협업",
         f"{link('support_panel', '문의')}에서 **개발자 신청**을 누르고 GFX 또는 애니메이션을 선택하세요. "
         "두 분야 모두 지원할 수 있습니다. 본인 작업과 맡은 부분을 함께 보내 주세요. "
         f"협업 제안은 {link('hiring', '구인')}에 작업 범위·일정·보상을 적어 주세요."),
        ("04  ┃  커미션 접수",
         f"{link('commission_panel', '의뢰안내')}에서 **작품 의뢰 시작 → 분야 → 담당 작가 → 신청서** 순으로 진행합니다. "
         "GFX는 장면·분위기·해상도를, 애니메이션은 동작·길이·리그를 알려 주세요. "
         "가격과 납기, 수정 범위는 비공개 티켓에서 합의합니다."),
        ("05  ┃  납품과 후기",
         f"새 의뢰와 후기는 **GFX와 애니메이션**만 받습니다. 납품 후 신청자가 티켓의 후기 버튼이나 `/ddh review`로 "
         f"별점 1~5점과 후기를 한 번 남기면 {link('commission_reviews', '후기 채널')}에 공개됩니다. 글은 생략해도 됩니다. "
         "이전 분야의 진행 중인 의뢰는 원래 티켓에서 마무리할 수 있고, 이미 올라온 후기는 남습니다."),
        ("06  ┃  더 간단해진 인증",
         f"Discord 인증 수준을 **중간(Medium)**으로 맞췄습니다. Discord에서 요구하는 절차를 마친 뒤 "
         f"{link('verification', '인증 채널')}에서 규칙에 동의하고 버튼을 한 번 눌러 주세요. "
         "봇의 계정 생성 후 대기 기준은 5분입니다. 기존 멤버는 다시 인증할 필요가 없습니다."),
        ("07  ┃  내 명령어 찾기",
         "**`/명령어`**를 입력하면 역할에 맞는 명령어가 본인에게만 보입니다. "
         "기존 `/의뢰도움`을 이 목록으로 통합했습니다. 의뢰와 후기는 `/ddh`에, 서버 설정은 `/운영`에 따로 모았습니다."),
        ("08  ┃  그대로 이어지는 것",
         "기존 역할 보유 내역, 작품과 대화, 초대 집계 기록은 유지합니다. "
         "파트너 문의·서버 피드백·거래 및 도용 신고도 기존 문의 버튼으로 보내 주세요. "
         "앞으로도 여러분의 작업을 기대하겠습니다. 감사합니다."),
    )
    for name, value in sections:
        card.add_field(name=name, value=value, inline=False)
    card.set_footer(text=marker or f"Dial Dev Hub · Dialian v{RELEASE_ID}")
    return card


async def redact_legacy_release_links(bot, guild):
    """Replace only old bot release embeds that exposed source information.

    Previously published commit links/hashes cannot be unseen, but editing
    their Discord messages prevents continued exposure to new visitors.
    """
    require_guild(guild, bot.settings)
    if await bot.store.get(guild.id, "release:legacy_redacted", False):
        return 0
    channel = await channel_for(guild, bot.store, "updates")
    count = 0
    for message in [item async for item in channel.history(limit=500)]:
        if message.author.id != guild.me.id:
            continue
        old_revisions = [
            card.footer.text.removeprefix("DDH:release:")
            for card in message.embeds
            if isinstance(card.footer.text, str) and card.footer.text.startswith("DDH:release:")
        ]
        if not any(SHA.fullmatch(value) for value in old_revisions):
            continue

        card = discord.Embed(
            title="🚀 DDH · 이전 서버 업데이트",
            description="**Dial Dev Hub 개선 사항이 적용된 기록입니다.**",
            colour=0xF39C12,
            timestamp=getattr(message, "created_at", None),
        )
        card.add_field(
            name="✅ 적용 상태",
            value="서버 업데이트 완료 · 상세 소스 정보 비공개",
            inline=False,
        )
        card.set_footer(text="Dial Dev Hub · 이전 공식 공지")
        await message.edit(embed=card, allowed_mentions=discord.AllowedMentions.none())
        count += 1
        if bot.release_sha in old_revisions and not await bot.store.get(
            guild.id, "release:last_revision"
        ):
            await bot.store.set(guild.id, "release:last_revision", bot.release_sha)
    await bot.store.set(guild.id, "release:legacy_redacted", True)
    return count


WEEKLY_EDITION = "2.2.1"


def weekly_embed(state, links, marker):
    forum = links.get("pictures", "작품공유 포럼")
    chat = links.get("general", "채팅")
    card = discord.Embed(title="🏆 DDH 주간 작품 콘테스트가 열렸어요!",
        description=f"**{heading(state)}**\n이번 주 주제를 Roblox GFX 한 장이나 짧은 애니메이션으로 표현해 보세요. 연습작도 환영해요!",
        colour=0x7767E6, timestamp=datetime.now(timezone.utc))
    card.add_field(name="🎨 출품 · 5일", inline=False,
        value=f"{forum}에 이번 회차가 시작된 뒤 만든 새 글을 열고 `/ddh contest`에서 **GFX 출품** 또는 **애니메이션 출품**을 선택하세요.\n인증 멤버 누구나 분야별 1작품까지 참여할 수 있어요.")
    card.add_field(name="🗳️ 투표 · 2일", inline=False,
        value="`/ddh contest` → **목록**에서 작품을 감상하고 **투표**를 선택한 뒤 `number`에 작품 번호를 입력하세요.\n본인 작품을 제외하고 분야별 1표씩, 마감 전까지 변경할 수 있어요.")
    card.add_field(name="🏅 결과와 다음 주제", inline=False,
        value=f"{chat}에서 마감 시간과 결과를 확인하세요. 분야별 최다 득표작이 수상하고 동점이면 함께 수상해요. 매주 새 주제로 다시 만나요!")
    card.add_field(name="💬 안내와 커미션 후기", inline=False,
        value="가이드는 목적별로 짧게 정리했어요. 격일 안내는 한 번에 한 주제씩, 새 커미션 후기는 분야별 색상과 별점, 의뢰자의 평가를 먼저 보여 드려요.")
    card.set_footer(text=marker)
    return card


async def publish_weekly_update(bot, guild):
    # Serialize against a stop or rollover. A failed opening must not trigger a ping.
    async with bot.contest.lock:
        state = await bot.store.get(guild.id, CONTEST_KEY, {})
        if not state.get("active") or not any(" · open · " in tag for tag in state["sent"]):
            return False
        return await publish_release(bot, guild, weekly=state)


async def publish_release(bot, guild, *, weekly=None):
    """Post this owner-authorized edition once, notifying only the verified member role."""
    edition = WEEKLY_EDITION if weekly else RELEASE_ID
    sent_key = f"release:{edition}:sent"
    require_guild(guild, bot.settings)
    if not release_announcements_allowed() or not await bot.store.get(guild.id, 'setup_complete', False):
        return False
    if not await bot.store.get(guild.id, STUDIO_KEY, False):
        return False
    async with bot.update_lock:
        if not await bot.store.get(guild.id, RELEASE_NOTICES_KEY, False):
            return False
        if await bot.store.get(guild.id, sent_key, False):
            return False
        channel = await channel_for(guild, bot.store, 'updates')
        if not isinstance(channel, discord.TextChannel):
            raise UserError("업데이트 공지 채널 연결을 확인해 주세요.")
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.read_message_history
                and permissions.send_messages and permissions.embed_links):
            raise UserError("업데이트 채널에서 Dialian의 보기·기록 읽기·메시지 전송·임베드·멘션 권한을 확인해 주세요.")
        pending_key = f'release:{edition}:started'
        started = await bot.store.get(guild.id, pending_key)
        if not started:
            started = datetime.now(timezone.utc).isoformat()
            await bot.store.set(guild.id, pending_key, started)
        marker = f'Dial Dev Hub · Dialian v{edition}'
        async for message in channel.history(limit=None, after=datetime.fromisoformat(started)):
            if message.author.id == guild.me.id and any(card.footer.text == marker for card in message.embeds):
                await bot.store.set(guild.id, sent_key, message.id)
                return False
        member = (await roles_for(guild, bot.store, keys=('member',)))['member']
        if member.is_default() or member.managed:
            raise UserError('업데이트를 받을 멤버 역할 설정을 확인해 주세요.')
        if not channel.permissions_for(member).view_channel:
            raise UserError("멤버 역할이 업데이트 채널을 볼 수 없습니다. 기존 권한을 확인해 주세요.")
        if not (member.mentionable or permissions.mention_everyone):
            raise UserError('업데이트 채널에서 Dialian에 멤버 역할 멘션 권한이 필요합니다.')
        links = {}
        for key in ("general", "questions", "pictures", "portfolio", "support_panel", "hiring",
                    "commission_panel", "commission_reviews", "verification"):
            target = guild.get_channel(await bot.store.get(guild.id, "channel:" + key, 0))
            if target and target.permissions_for(member).view_channel:
                links[key] = target.mention
        message = await channel.send(content=member.mention,
            embed=weekly_embed(weekly, links, marker) if weekly else release_embed(marker=marker, links=links),
            allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[member], replied_user=False))
        await bot.store.set(guild.id, sent_key, message.id)
        log.info('DDH release %s sent to updates channel', edition)
        return True
