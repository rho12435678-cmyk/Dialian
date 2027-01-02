"""One owner-requested gallery for finished DDH models, separate from commissions."""
from copy import deepcopy

import discord

from ddh.channels import fetch_supported_channels
from ddh.server import UserError, require_guild, unsafe_role_permissions

CHANNEL = "channel:model_showcase"
KEY = "owner:studio:model-showcase:v1"
NAME = "🛍️・모델-쇼케이스"
TAGS = ("판매중", "판매종료", "비독점", "독점", "단품", "세트", "차량", "소품", "건축물", "캐릭터", "기타")
TOPIC = (
    "🛍️ DDH 모델 쇼케이스  |  완성한 Roblox 모델을 판매하는 곳이에요.\n"
    "DDH 개발자만 등록할 수 있어요. 구매 문의는 작품 아래 댓글로 남겨 주세요.\n\n"
    "제목 예시  ·  로우폴리 차량 6종 세트 | 30,000원\n"
    "첫 이미지에 대표 사진을 넣고 아래 내용을 복사해 작성해 주세요.\n\n"
    "작품명 / 구성과 수량\n"
    "판매가 / 통화 / 개당 또는 세트 기준\n"
    "파일 형식 / 폴리곤 수 / 텍스처 포함 여부\n"
    "사용 범위 / 수정·재판매 허용 여부\n"
    "전달 방법 / 문의 방법\n\n"
    "여러 명에게 판매하면 ‘비독점’, 한 구매자에게만 판매하면 ‘독점’을 선택해 주세요. "
    "판매가 끝나면 ‘판매중’을 ‘판매종료’로 바꿔 주세요.\n"
    "직접 만든 작품만 올려 주세요. 원본 파일과 결제 정보는 공개 댓글에 남기지 마세요."
)


ROLE_LABELS = {"member": "멤버", "developer": "개발자", "staff": "운영자", "admin": "관리자"}


def showcase_roles(guild, state):
    # This forum does not grant or modify guild roles. Validate the identities
    # and the one permission which bypasses channel overwrites.
    roles = {}
    for key, label in ROLE_LABELS.items():
        role = guild.get_role(state.get("role:" + key) or 0)
        if not role:
            raise UserError(f"{label} 역할 연결 ID 확인 필요 · 역할을 찾을 수 없습니다.")
        if role.is_default():
            raise UserError(f"{label} 역할에 서버 기본 역할이 연결되어 있습니다.")
        if role.managed:
            raise UserError(f"{label} 역할(ID {role.id})이 Discord 관리형 역할입니다.")
        if key in ("member", "developer") and role.permissions.administrator:
            raise UserError(f"{label} 역할(ID {role.id})에 Administrator 권한이 있어 게시 범위를 제한할 수 없습니다.")
        for previous, other in roles.items():
            # Staff and admin have the same moderation policy on this board.
            if role.id == other.id and previous in ("member", "developer"):
                raise UserError(f"{ROLE_LABELS[previous]}·{label} 역할이 같은 ID({role.id})에 연결되어 있습니다.")
        roles[key] = role
    if guild.default_role.permissions.administrator:
        raise UserError("서버 기본 역할의 Administrator 권한으로 게시 범위를 제한할 수 없습니다.")
    return roles


def permissions(guild, roles):
    # In a forum Send Messages creates posts. Replies use Send Messages in Threads.
    member = roles["member"]
    developer = roles["developer"]
    # Discord only allows administrators to set MANAGE_ROLES overwrites on
    # creation. Omit unnecessary bits the bot cannot set, never elevate it.
    bot_perms = guild.me.guild_permissions
    optional = {
        "manage_roles": bot_perms.administrator,
        "manage_webhooks": bot_perms.manage_webhooks,
        "mention_everyone": bot_perms.mention_everyone,
    }
    for bit, supported in optional.items():
        if not supported:
            for role, label in ((guild.default_role, "서버 기본"), (member, "멤버"), (developer, "개발자")):
                if getattr(role.permissions, bit):
                    raise UserError(f"{label} 역할의 {bit} 권한을 쇼케이스에서 제한할 수 없습니다.")
    rules = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=False, send_messages=False, send_messages_in_threads=False,
            create_public_threads=False, create_private_threads=False, mention_everyone=False,
            attach_files=False, embed_links=False, manage_threads=False, manage_messages=False,
            manage_channels=False, manage_roles=False, manage_webhooks=False),
        member: discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=False,
            send_messages_in_threads=True, add_reactions=True),
        # Developer by itself must never bypass verification.
        developer: discord.PermissionOverwrite(send_messages=True, attach_files=True, embed_links=True),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, manage_channels=True, manage_roles=True,
            send_messages=True, send_messages_in_threads=True, manage_threads=True),
    }
    for role in (roles["staff"], roles["admin"]):
        rules[role] = discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=False,
            send_messages_in_threads=True, manage_messages=True, manage_threads=True,
            manage_channels=role.permissions.manage_channels, manage_roles=role.permissions.manage_roles)
    for bit, supported in optional.items():
        if not supported:
            for overwrite in rules.values():
                setattr(overwrite, bit, None)
    return rules


def add_link(card, forum):
    if not isinstance(forum, discord.ForumChannel) or forum.mention in str(card.to_dict()):
        return False
    for i, field in enumerate(card.fields):
        if field.name == "🤝 협업과 커미션":
            value = field.value + f"\n완성 모델·판매가 보기 → {forum.mention}"
            if len(value) <= 1024 and len(card) + len(value) - len(field.value) <= 6000:
                card.set_field_at(i, name=field.name, value=value, inline=field.inline)
                return True
    return False


async def link_guide(guild, state, channels, forum):
    guide = channels.get(state.get("channel:guide"))
    mid = state.get("message:guide")
    if not isinstance(guide, discord.TextChannel) or not mid:
        return
    try:
        msg = await guide.fetch_message(mid)
    except discord.NotFound:
        return
    if (msg.author.id != guild.me.id or len(msg.embeds) != 1
            or msg.embeds[0].footer.text != "DDH:guide:v1"):
        return
    card = discord.Embed.from_dict(deepcopy(msg.embeds[0].to_dict()))
    if add_link(card, forum):
        await msg.edit(embed=card, allowed_mentions=discord.AllowedMentions.none())


async def install_showcase(bot, guild):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        state = await bot.store.settings(guild.id)
        if not state.get("setup_complete") or state.get(KEY):
            return
        channels = {c.id: c for c in await fetch_supported_channels(guild)}
        forum = channels.get(state.get(CHANNEL))
        if state.get(CHANNEL):
            if not isinstance(forum, discord.ForumChannel):
                raise UserError("기록된 쇼케이스 연결 확인 필요 · 재생성하지 않음")
        else:
            parent = channels.get(state.get("category:creators"))
            portfolio = channels.get(state.get("channel:portfolio"))
            if (not isinstance(parent, discord.CategoryChannel)
                    or not isinstance(portfolio, discord.ForumChannel) or portfolio.category_id != parent.id):
                raise UserError("작품집 카테고리와 포트폴리오 연결 확인 필요")
            roles = showcase_roles(guild, state)
            rules = permissions(guild, roles)
            matches = [c for c in channels.values() if c.name == NAME or getattr(c, "topic", None) == TOPIC]
            if matches:
                # Only recover our own interrupted creation. Do not adopt a user's forum by name.
                forum = matches[0]
                if (len(matches) != 1 or not state.get(KEY + ":creating")
                        or not isinstance(forum, discord.ForumChannel) or forum.category_id != parent.id
                        or forum.topic != TOPIC or forum.name != NAME
                        or any(forum.overwrites_for(target) != policy for target, policy in rules.items())
                        or any(forum.id == v for k, v in state.items() if k.startswith("channel:"))):
                    raise UserError("동일한 쇼케이스가 있어 중단 · 기존 채널 유지")
            else:
                if "COMMUNITY" not in guild.features:
                    raise UserError("포럼을 위한 커뮤니티 기능 확인 필요")
                perms = parent.permissions_for(guild.me)
                if not (perms.manage_channels and perms.manage_roles and perms.manage_threads):
                    raise UserError("작품집의 채널·역할·스레드 관리 권한 확인 필요")
                await bot.store.set(guild.id, KEY + ":creating", True)
                forum = await guild.create_forum(
                    NAME, category=parent, topic=TOPIC, overwrites=rules,
                    available_tags=[discord.ForumTag(name=t) for t in TAGS],
                    default_layout=discord.ForumLayoutType.gallery_view,
                    default_sort_order=discord.ForumOrderType.creation_date,
                    reason="DDH 소유자 요청 · 완성 모델 판매 쇼케이스")
            await bot.store.set(guild.id, CHANNEL, forum.id)
        await link_guide(guild, state, channels, forum)
        await bot.store.set(guild.id, KEY, True)
        if state.get(KEY + ":error"):
            await bot.store.set(guild.id, KEY + ":error", None)


async def showcase_status(guild, store):
    state = await store.settings(guild.id)
    forum = guild.get_channel(state.get(CHANNEL, 0))
    if state.get(KEY):
        if not isinstance(forum, discord.ForumChannel):
            return "채널 연결 확인 필요"
        # Preserve the separate safeguards used when granting a role.
        warnings = []
        for key in ("member", "developer"):
            role = guild.get_role(state.get("role:" + key) or 0)
            risks = unsafe_role_permissions(role) if role else []
            if risks:
                warnings.append(f"{ROLE_LABELS[key]} 자동 지급 제한 ({', '.join(risks)})")
        return " · ".join([forum.mention, *warnings])
    return state.get(KEY + ":error") or "준비 중"
