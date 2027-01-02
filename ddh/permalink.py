"""One public, copyable DDH introduction accompanying the modeling release."""
import re
from datetime import datetime, timedelta, timezone

import discord

from ddh.server import UserError, require_guild

EDITION = "2.3.2"
PREFIX = f"release:{EDITION}:permalink"
SENT = PREFIX + ":sent"
ERROR = PREFIX + ":error"
INVITE = "epdYCYteGj"
SHOWCASE_LINE = "🛍️ **모델 쇼케이스**  ·  DDH 승인 개발자가 직접 만든 모델의 이미지와 판매가를 보고 댓글로 문의하세요."
INTRO = (
    "@everyone\n\n"
    "# 🎬 DDH | Dial Dev Hub\n"
    "**Roblox GFX · Animation · Modeling Studio**\n\n"
    "로블록스에서 직접 만든 모델에 움직임을 입히고, 한 장의 멋진 썸네일로 완성해 보고 싶으신가요?\n"
    "DDH는 첫 작품을 만드는 입문자부터 숙련된 개발자까지 함께 배우고, 작품을 공유하며 피드백을 나누는 커뮤니티입니다.\n\n"
    "> 🎨 **GFX**  ┃ 썸네일, 게임 아이콘, 캐릭터 렌더링\n"
    "> 🎞️ **Animation**  ┃ 캐릭터 동작, 전투 애니메이션, 장면 연출\n"
    "> 🧊 **Modeling**  ┃ 차량, 건축물, 소품 등 Roblox용 3D 모델 제작\n\n"
    "💬 **배움과 협업**  ·  작업 중 막힌 부분을 질문하고 함께할 개발자를 찾아보세요.\n"
    "📩 **커미션**  ·  포트폴리오에서 작가를 골라 세 분야의 맞춤 제작을 의뢰하세요.\n"
    f"{SHOWCASE_LINE}\n\n"
    "디자이너, 애니메이터, 모델러로 활동하고 싶다면 **개발자 신청**에서 여러 분야에 함께 지원할 수 있어요.\n\n"
    "🌐 **Join Dial Dev Hub**\n"
    f"🔗 https://discord.gg/{INVITE}"
)


# Keep the partner copy usable while the sales forum is still being set up.
INTRO_WITHOUT_FORUM = INTRO.replace(SHOWCASE_LINE + "\n", "")


def destination(guild, state):
    # Match the owner's exact bilingual name, tolerating decorative punctuation.
    matches = [c for c in guild.channels if isinstance(c, discord.TextChannel)
               and re.sub(r"[\W_]+", "", c.name.casefold()) == "영구링크permalink"]
    if len(matches) != 1:
        raise UserError("영구링크-permalink 채널 이름·중복 확인 필요")
    channel = matches[0]
    if any(k.startswith("channel:") and v == channel.id and k != "channel:permalink" for k, v in state.items()):
        raise UserError("영구링크 채널이 다른 용도로 연결되어 있습니다.")
    pending = state.get(PREFIX + ":pending")
    if pending and pending["channel"] != channel.id:
        raise UserError("전송 도중 영구링크 채널이 변경되었습니다. 중복 방지를 위해 중지했습니다.")
    return channel


async def prepare_intro(bot, guild, state):
    """Check the second destination before announcing in either channel."""
    require_guild(guild, bot.settings)
    if state.get(SENT):
        return False
    channel = destination(guild, state)
    member = guild.get_role(state.get("role:member") or 0)
    if not member or member.managed or member.is_default() or not channel.permissions_for(member).view_channel:
        raise UserError("영구링크 채널의 멤버 열람 권한 확인 필요")
    permissions = channel.permissions_for(guild.me)
    if not (permissions.view_channel and permissions.read_message_history and permissions.send_messages):
        raise UserError("영구링크 채널의 봇 보기·기록 읽기·메시지 전송 권한 확인 필요")
    pending = state.get(PREFIX + ":pending")
    if pending:
        after = datetime.fromisoformat(pending["start"])
        async for msg in channel.history(limit=None, after=after):
            if msg.author.id == guild.me.id and msg.content in (INTRO, INTRO_WITHOUT_FORUM):
                await bot.store.set(guild.id, SENT, msg.id)
                return False
    if not permissions.mention_everyone:
        raise UserError("영구링크 채널의 Dialian 전체 멘션 권한 확인 필요")
    try:
        invite = await bot.fetch_invite(INVITE, with_counts=False)
    except discord.NotFound as exc:
        raise UserError("기존 DDH 초대 링크가 만료되었거나 삭제되었습니다.") from exc
    if not invite.guild or invite.guild.id != guild.id or invite.code != INVITE:
        raise UserError("초대 링크의 대상이 DDH와 일치하지 않습니다.")
    return channel


async def post_intro(bot, guild, state, channel, *, showcase):
    """Must be called under update_lock after the release post is confirmed."""
    require_guild(guild, bot.settings)
    if state.get(SENT) or not channel:
        return False
    if destination(guild, state).id != channel.id:
        raise UserError("영구링크 채널이 변경되어 전송을 보류했습니다.")
    if not state.get(PREFIX + ":pending"):
        start = datetime.now(timezone.utc) - timedelta(minutes=1)
        await bot.store.set(guild.id, PREFIX + ":pending", {"channel": channel.id, "start": start.isoformat()})
    message = await channel.send(
        content=INTRO if showcase else INTRO_WITHOUT_FORUM,
        allowed_mentions=discord.AllowedMentions(everyone=True, users=False, roles=False, replied_user=False),
    )
    await bot.store.set(guild.id, SENT, message.id)
    return True
