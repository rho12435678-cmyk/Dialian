"""Apply the owner's modeling expansion once to an existing DDH studio."""
from copy import deepcopy

import discord

from ddh.blueprint import (CHANNELS, DESCRIPTION, LEGACY_DESCRIPTION, MODELING_KEY, ROLES, STUDIO_KEY,
                           TWO_FIELD_DESCRIPTION)
from ddh.channels import fetch_supported_channels
from ddh.content import GUIDE_INTRO
from ddh.focus import PANELS, modeling_tags
from ddh.store import utcnow
from ddh.server import UserError, normalize_name, require_guild, unsafe_permissions, unsafe_role_permissions

KEY = MODELING_KEY
ROLE = "role:field:modeling"
REASON = "DDH · 모델링 분야 추가"
FORMER_TOPICS = {
    "guide": "Roblox GFX · 애니메이션 시작 가이드 | 학습 · 작품 공유 · 작가 신청 · 의뢰",
    "support_panel": "GFX 디자이너 · 애니메이터 신청 | 파트너 · 피드백 · 신고",
    "commission_panel": "GFX · 애니메이션 의뢰 | 포트폴리오 확인 → 작가 선택 → 비공개 상담",
    "general": "Roblox GFX · 애니메이션 작업 이야기와 질문을 편하게 나누세요.",
    "pictures": "GFX 렌더와 애니메이션 영상을 공유하세요. 제작 과정과 피드백을 원하는 부분을 적어 주세요.",
    "questions": "GFX 조명·구도·렌더링, 애니메이션 리깅·포즈·타이밍을 함께 배워요. 사용 도구와 시도한 방법을 알려 주세요. 개인정보는 가려 주세요.",
    "ideas": "GFX 장면과 애니메이션 연출 아이디어 · 함께 해 볼 작업을 제안해 주세요.",
    "hiring": "GFX 디자이너 · 애니메이터 구인 | 프로젝트 / 역할 / 예산·보상 / 기간 / 연락 방법",
    "portfolio": "GFX · 애니메이션 포트폴리오 | 승인된 개발자는 분야 태그, 본인 작품, 의뢰 가능 여부와 연락 방법을 올려 주세요. 멤버는 댓글로 문의할 수 있습니다.",
    "commission_reviews": "Roblox GFX · 애니메이션 | 납품 후 신청자가 작성한 별점과 후기",
}
TOPICS = {spec.key: spec.topic for spec in CHANNELS}
TOPICS["commission_reviews"] = "Roblox GFX · 애니메이션 · 모델링 | 납품 후 신청자가 작성한 별점과 후기"
TEXT = {
    TWO_FIELD_DESCRIPTION: DESCRIPTION,
    LEGACY_DESCRIPTION: DESCRIPTION,
    "Roblox **GFX · 애니메이션**을 함께 배워요.": GUIDE_INTRO,
    "GFX와 애니메이션 중 한 분야 또는 두 분야를 선택한 후": "GFX·애니메이션·모델링 중 지원할 분야를 모두 선택한 후",
    "GFX 디자이너 · 애니메이터": "GFX 디자이너 · 애니메이터 · 모델러",
    "Roblox GFX · 애니메이션": "Roblox GFX · 애니메이션 · 모델링",
}


async def link_modeler(guild, store, state, channels):
    name, colour = ROLES["field:modeling"]
    archived = "보관・" + name
    names = {name, archived, "모델러", "모델링"}
    live = await guild.fetch_roles()
    matches = [r for r in live if r.id == state.get(ROLE) or normalize_name(r.name) in names]
    if len(matches) > 1:
        raise UserError("모델러 역할 이름 또는 연결 ID 중복")
    if not guild.me.guild_permissions.manage_roles:
        raise UserError("Dialian 역할 관리 권한 필요")
    if matches:
        role = matches[0]
        if role.id != state.get(ROLE) and normalize_name(role.name) not in (name, archived):
            raise UserError("기존 역할 확인 필요 · 담당자 전용 역할이면 모델러・Modeler로 변경 후 재시작")
        if (role.is_default() or role.managed or role >= guild.me.top_role or unsafe_role_permissions(role)
                or normalize_name(role.name) not in names
                or any(k.startswith("role:") and k != ROLE and v == role.id for k, v in state.items())):
            raise UserError("모델러 역할 이름·연결·권한·순서 확인 필요")
        for channel in channels.values():
            allow, _ = channel.overwrites_for(role).pair()
            if unsafe_permissions(allow) or (allow.view_channel and not channel.overwrites_for(guild.default_role).view_channel):
                raise UserError("모델러 역할의 별도 채널 접근 권한 확인 필요")
        if normalize_name(role.name) == archived:
            await role.edit(name=name, reason=REASON)
    else:
        role = await guild.create_role(name=name, permissions=discord.Permissions.none(),
                                       colour=discord.Colour(colour), mentionable=False, reason=REASON)
    await store.set(guild.id, ROLE, role.id)


async def patch_panel(guild, channel, panel, mid):
    if not isinstance(channel, discord.TextChannel) or not mid:
        return
    try:
        msg = await channel.fetch_message(mid)
    except discord.NotFound:
        return
    if (msg.author.id != guild.me.id or len(msg.embeds) != 1
            or msg.embeds[0].footer.text != f"DDH:{panel}:v1"):
        return
    before = msg.embeds[0].to_dict()
    data = deepcopy(before)
    for item, key in [(data, "description"), *((f, "value") for f in data.get("fields", []))]:
        if not item.get(key):
            continue
        for old, new in TEXT.items():
            if new not in item[key]:
                item[key] = item[key].replace(old, new)
    if data != before:
        await msg.edit(embed=discord.Embed.from_dict(data), allowed_mentions=discord.AllowedMentions.none())


async def upgrade_modeling(bot, guild):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        state = await bot.store.settings(guild.id)
        if not state.get("setup_complete") or not state.get(STUDIO_KEY) or state.get(KEY):
            return
        channels = {c.id: c for c in await fetch_supported_channels(guild)}
        for k in FORMER_TOPICS.keys() | PANELS.keys():
            cid = state.get("channel:" + k)
            if cid and sum(v == cid for s, v in state.items() if s.startswith("channel:")) > 1:
                raise UserError(f"{k} 채널 연결 ID 중복")
        if not state.get(KEY + ":role"):
            await link_modeler(guild, bot.store, state, channels)
            await bot.store.set(guild.id, KEY + ":role", utcnow())
        pending = []
        if not state.get(KEY + ":intro"):
            live = await bot.fetch_guild(guild.id)
            if live.description in (LEGACY_DESCRIPTION, TWO_FIELD_DESCRIPTION):
                try:
                    await guild.edit(description=DESCRIPTION, reason=REASON)
                except discord.HTTPException:
                    pending.append("서버 소개 변경 권한")
            if not pending:
                await bot.store.set(guild.id, KEY + ":intro", True)
        for key in dict.fromkeys([*FORMER_TOPICS, *PANELS]):
            marker = KEY + ":channel:" + key
            channel = channels.get(state.get("channel:" + key))
            if state.get(marker) or not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                continue
            params = {}
            topic, sep, suffix = (channel.topic or "").partition("\n이전 대화 기록: ")
            if key in FORMER_TOPICS and topic == FORMER_TOPICS[key]:
                params["topic"] = TOPICS[key] + sep + suffix
            if key in ("questions", "pictures", "hiring", "portfolio") and isinstance(channel, discord.ForumChannel):
                try:
                    tags = modeling_tags(channel)
                except UserError as exc:
                    pending.append(f"{key} · {exc}")
                    continue
                if tags:
                    params["available_tags"] = tags
            try:
                if params:
                    await channel.edit(**params, reason=REASON)
                if key in PANELS:
                    panel = PANELS[key]
                    await patch_panel(guild, channel, panel, state.get("message:" + panel))
            except discord.HTTPException:
                pending.append(f"{key} 채널·안내 권한")
                continue
            await bot.store.set(guild.id, marker, True)
        if pending:
            raise UserError("일부 미적용 · " + " / ".join(pending))
        await bot.store.set(guild.id, KEY, True)


async def modeling_status(guild, store):
    state = await store.settings(guild.id)
    if state.get(KEY):
        return "완료" if guild.get_role(state.get(ROLE) or 0) else "모델러 역할 연결 확인 필요"
    return state.get(KEY + ":error") or "준비 중"
