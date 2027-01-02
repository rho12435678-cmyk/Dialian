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

from ddh import permalink
from ddh.blueprint import MODELING_KEY, STUDIO_KEY
from ddh.showcase import KEY as SHOWCASE_KEY, CHANNEL as SHOWCASE_CHANNEL
from ddh.server import UserError, channel_for, require_guild, roles_for

log = logging.getLogger(__name__)
REPOSITORY = Path(__file__).resolve().parents[1]
SHA = re.compile(r"[0-9a-f]{40}\Z")
# Editorial editions are independent of commits and maintenance versions.
RELEASE_ID = "2.3.2"
RELEASE_TITLE = "🧊 모델링 커미션 도입 및 판매 쇼케이스 신설"
# Dial requested this edition. Do not automatically authorize later editions.
APPROVED_EDITION = "2.3.2"
RELEASE_NOTICES_KEY = f"release:{RELEASE_ID}:enabled"
RELEASE_SENT_KEY = f"release:{RELEASE_ID}:sent"
RELEASE_ERROR = f"release:{RELEASE_ID}:error"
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


def release_enabled(state):
    return release_announcements_allowed() and state.get(RELEASE_NOTICES_KEY, RELEASE_ID == APPROVED_EDITION)


def release_status(guild, state, *, check_sent=True):
    """Check prerequisites without modifying roles, channels, or any prior release."""
    if check_sent and state.get(RELEASE_SENT_KEY):
        return "게시 완료"
    if not release_enabled(state):
        return "꺼짐"
    if not state.get("setup_complete") or not state.get(STUDIO_KEY):
        return "서버 개편 대기"
    if not state.get(MODELING_KEY) or not guild.get_role(state.get("role:field:modeling") or 0):
        return "모델링 적용 대기"
    if not state.get(SHOWCASE_KEY) and not state.get(SHOWCASE_KEY + ":error"):
        return "쇼케이스 적용 대기"
    member = guild.get_role(state.get("role:member") or 0)
    if not member or member.managed or member.is_default():
        return "멤버 역할 확인 필요"
    for key, kind, label in (
        (SHOWCASE_CHANNEL, discord.ForumChannel, "모델 쇼케이스"),
        ("channel:commission_panel", discord.TextChannel, "의뢰안내"),
        ("channel:support_panel", discord.TextChannel, "문의·신청"),
    ):
        if key == SHOWCASE_CHANNEL and not state.get(SHOWCASE_KEY):
            continue
        target = guild.get_channel(state.get(key) or 0)
        if not isinstance(target, kind) or not target.permissions_for(member).view_channel:
            return f"{label} 연결·열람 권한 확인 필요"
    return "게시 대기"


def add_change(card, heading, *, before, after, action):
    """One mobile-friendly section per member-visible change."""
    card.add_field(name=heading, inline=False,
                   value=f"**이전**  {before}\n**변경**  {after}\n**이용 방법**  {action}")


def release_embed(previous=None, revision=None, *, marker=None, links=None, showcase=True):
    """Use reviewed copy only. Keep technical version information in the footer."""
    def link(key, fallback):
        return (links or {}).get(key, fallback)

    card = discord.Embed(
        title=RELEASE_TITLE,
        description="DDH에서 이제 **GFX · 애니메이션 · 모델링** 세 분야를 다룹니다. "
                    "원하는 모델을 새로 의뢰하거나, 개발자가 완성한 모델을 가격과 함께 둘러보세요.",
        colour=0xF4AE42, timestamp=datetime.now(timezone.utc),
    )
    add_change(
        card, "📩  원하는 모델을 새로 의뢰하려면",
        before="의뢰서에서 GFX와 애니메이션만 선택할 수 있었습니다.",
        after="모델러를 직접 선택하고 용도, 스타일, 폴리곤 수, 파일 형식을 한 번에 전달할 수 있습니다.",
        action=f"{link('commission_panel', '의뢰안내')} → **작품 의뢰 시작** → **모델링**",
    )
    if showcase:
        add_change(
            card, "🛍️  완성된 모델을 구매하려면",
            before="판매 중인 모델과 가격을 한곳에서 비교할 전용 공간이 없었습니다.",
            after="대표 이미지와 판매가를 함께 보고, 여러 명에게 판매하는 **비독점** 작품과 한 구매자에게만 판매하는 **독점** 작품을 구분할 수 있습니다.",
            action=f"{link('model_showcase', '모델 쇼케이스')} → **판매중** 태그 → 작품 댓글로 문의",
        )
    else:
        card.title = "🧊 모델링 커미션 도입 및 모델러 지원 확대"
        card.description = ("기존 GFX와 애니메이션에 **모델링**이 추가됐습니다. "
                            "차량이나 소품처럼 게임에 필요한 3D 모델을 의뢰해 보세요.")
        card.add_field(name="🛍️  모델 쇼케이스는 준비 중입니다", inline=False,
                       value="완성 모델과 판매가를 모아 볼 공간을 준비하고 있습니다. "
                             "현재는 의뢰안내에서 맞춤 제작을 신청할 수 있습니다.")
    add_change(
        card, "🛠️  개발자로 활동하려면",
        before="개발자 신청에 모델링 항목이 없어 모델러로 등록할 수 없었습니다.",
        after="애니메이션과 모델링을 함께 신청하면 승인 후 두 분야 모두 의뢰를 받을 수 있습니다.",
        action=f"{link('support_panel', '문의·신청')} → **개발자 신청** → 활동할 분야 모두 선택",
    )
    if showcase:
        card.add_field(name="🏷️  판매 글 작성 안내", inline=False, value=(
            "**DDH 승인 개발자**만 직접 만든 모델을 등록할 수 있습니다.\n"
            "제목 예시  **로우폴리 차량 6종 세트 | 30,000원**\n"
            "본문에는 구성과 사용 범위를 적고, 판매가 끝나면 **판매종료**로 바꿔 주세요."
        ))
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


def intro_status(guild, state):
    if state.get(permalink.SENT):
        return "게시 완료"
    if not release_enabled(state):
        return "꺼짐"
    if not state.get(RELEASE_SENT_KEY):
        return state.get(permalink.ERROR) or "업데이트 공지 대기"
    ready = release_status(guild, state, check_sent=False)
    return (state.get(permalink.ERROR) or ready) if ready == "게시 대기" else ready


async def publish_release(bot, guild):
    """Post the update and the matching introduction once each, in that order."""
    require_guild(guild, bot.settings)
    async with bot.update_lock:
        state = await bot.store.settings(guild.id)
        if not release_enabled(state):
            return False
        # The maintenance task can run before on_ready has retried a stale
        # forum error. Only use the fallback after this process has checked.
        if not state.get(SHOWCASE_KEY) and not bot.showcase_checked:
            return False
        if state.get(RELEASE_SENT_KEY) and state.get(permalink.SENT):
            return False
        if release_status(guild, state, check_sent=False) != "게시 대기":
            return False
        sent = False
        stage = permalink.ERROR
        try:
            promo = None
            if RELEASE_ID == permalink.EDITION and not state.get(permalink.SENT):
                promo = await permalink.prepare_intro(bot, guild, state)
                if state.get(permalink.ERROR):
                    await bot.store.set(guild.id, permalink.ERROR, None)
            if not state.get(RELEASE_SENT_KEY):
                stage = RELEASE_ERROR
                sent = await _post_update(bot, guild, state)
                state = await bot.store.settings(guild.id)
            if not promo or not state.get(RELEASE_SENT_KEY):
                return sent
            stage = permalink.ERROR
            posted = await permalink.post_intro(bot, guild, state, promo, showcase=bool(state.get(SHOWCASE_KEY)))
            return sent or posted
        except (UserError, discord.HTTPException) as exc:
            label = "영구링크" if stage == permalink.ERROR else "업데이트"
            error = str(exc) if isinstance(exc, UserError) else f"{label} 공지 전송 오류 · Discord HTTP {exc.status} · {exc.code}"
            if state.get(stage) != error:
                await bot.store.set(guild.id, stage, error)
            if stage == RELEASE_ERROR:
                raise
            return sent


async def _post_update(bot, guild, state):
    try:
        channel = await channel_for(guild, bot.store, 'updates')
    except UserError as exc:
        raise UserError("업데이트 공지 채널 연결을 확인해 주세요.") from exc
    if not isinstance(channel, discord.TextChannel):
        raise UserError("업데이트 공지 채널 연결을 확인해 주세요.")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.read_message_history
            and permissions.send_messages and permissions.embed_links):
        raise UserError("업데이트 채널에서 Dialian의 보기·기록 읽기·메시지 전송·임베드 권한을 확인해 주세요.")
    pending_key = f'release:{RELEASE_ID}:started'
    started = await bot.store.get(guild.id, pending_key)
    if not started:
        started = datetime.now(timezone.utc).isoformat()
        await bot.store.set(guild.id, pending_key, started)
    marker = f'Dial Dev Hub · Dialian v{RELEASE_ID}'
    async for message in channel.history(limit=None, after=datetime.fromisoformat(started)):
        if message.author.id == guild.me.id and any(card.footer.text == marker for card in message.embeds):
            await bot.store.set(guild.id, RELEASE_SENT_KEY, message.id)
            return False
    member = (await roles_for(guild, bot.store, keys=('member',)))['member']
    if member.is_default() or member.managed:
        raise UserError('업데이트를 받을 멤버 역할 설정을 확인해 주세요.')
    if not channel.permissions_for(member).view_channel:
        raise UserError("멤버 역할이 업데이트 채널을 볼 수 없습니다. 기존 권한을 확인해 주세요.")
    links = {}
    showcase = bool(state.get(SHOWCASE_KEY))
    for key in ("model_showcase", "commission_panel", "support_panel"):
        if key == "model_showcase" and not showcase:
            continue
        target = guild.get_channel(state["channel:" + key])
        if not target or not target.permissions_for(member).view_channel:
            return False
        links[key] = target.mention
    message = await channel.send(silent=True,
        embed=release_embed(marker=marker, links=links, showcase=showcase),
        allowed_mentions=discord.AllowedMentions.none())
    await bot.store.set(guild.id, RELEASE_SENT_KEY, message.id)
    log.info('DDH release %s sent to updates channel', RELEASE_ID)
    return True
