"""One explicit, owner-only transition of the existing DDH surfaces."""
import re
from copy import copy, deepcopy

import discord
from discord import app_commands

from ddh.blueprint import (CHANNELS, DESCRIPTION, FIELD_COLOURS, FIELD_ROLE_NAMES, FIELDS,
                           ORIGINAL_FIELD_ROLES, STUDIO_CATEGORIES, STUDIO_KEY)
from ddh.channels import fetch_supported_channels
from ddh.commissions import eligible_developer
from ddh.server import UserError, require_guild
from ddh.updates import RELEASE_NOTICES_KEY, RELEASE_SENT_KEY, publish_release
from ddh.views import reply

KEY = STUDIO_KEY
PRIOR = "owner:gfx-animation:v1"
REASON = "DDH 소유자 요청 · Roblox GFX·애니메이션·모델링 분야 개편"
OLD_TOPICS = {
    "general": "Dial Dev Hub · Roblox 개발자 커뮤니티",
    "ideas": "게임과 커뮤니티 아이디어: 제안 / 기대 효과 / 필요한 작업",
    "updates": "DDH 새 버전 배포 시 자동 공지 · 멤버 역할 멘션",
    "guide": "DDH 소개 · 규칙 동의 · 개발자 등록 · 협업 안내",
    "support_panel": "Dial Dev Hub · Roblox 개발자 커뮤니티",
    "commission_panel": "작품 의뢰 신청 방법 · 가격 안내 · 개발자 선택 · 비공개 의뢰 접수",
    "pictures": "Roblox 작업 이미지·영상·제작 과정 공유",
    "questions": "개발 질문: 환경 / 기대 동작 / 오류 / 시도한 방법. 토큰과 개인정보는 지워 주세요.",
    "hiring": "팀원 모집: 프로젝트 / 역할 / 예산·보상 / 기간 / 연락 방법",
    "portfolio": "개발자 전용 포트폴리오: 분야 태그 / 본인 작업 / 가격·의뢰 가능 여부 / 연락 방법. 회원은 댓글과 DM으로 문의 가능합니다.",
}
PANELS = {
    "rules": "rules", "guide": "guide", "support_panel": "support",
    "commission_panel": "commission-hub", "verification": "verification",
}


def modeling_tags(channel, *, append=True):
    tags = list(channel.available_tags)
    if any(tag.name == "모델링" for tag in tags):
        return None
    archived = [t for t in tags if t.name == "보관·모델링"]
    if len(archived) > 1:
        raise UserError("모델링 보관 태그 중복")
    if archived:
        original = archived[0]
        restored = copy(original)
        restored.name = "모델링"
        if original.moderated and not original.emoji:
            restored.moderated = False
        tags[tags.index(original)] = restored
        return tags
    if not append:
        return None
    if len(tags) >= 20:
        raise UserError("태그 공간 부족")
    return [*tags, discord.ForumTag(name="모델링")]


def focused_tags(channel, key):
    """Keep IDs on historical posts and never evict user-defined tags."""
    old = {"portfolio": {"UI", "복장", "VFX", "빌딩", "스크립팅"},
           "questions": {"스크립팅"}}.get(key, set())
    restored = modeling_tags(channel, append=False)
    tags = restored or list(channel.available_tags)
    names = {tag.name for tag in tags}
    changed = restored is not None
    for i, tag in enumerate(tags):
        if tag.name in old and not tag.emoji and not tag.moderated:
            if "보관·" + tag.name in names:
                raise UserError("보관 태그 중복")
            archived = copy(tag)
            archived.name = "보관·" + tag.name
            archived.moderated = True
            tags[i] = archived
            changed = True
    for name in FIELDS.values():
        if name not in names:
            tags.append(discord.ForumTag(name=name))
            changed = True
    if len(tags) > 20:
        raise UserError("태그 공간 부족")
    return tags if changed else None


def focused_embed(card, pictures, panel=None):
    """Edit only known old text. Keep live links, rules, buttons and footer."""
    replacements = {
        "Roblox 개발자가 작품을 공유하고, 게임 제작자가 필요한 개발자와 협업 파트너를 찾는 커뮤니티입니다.": DESCRIPTION,
        "DDH는 Roblox 개발자와 게임 제작자를 연결하는 커뮤니티입니다.": DESCRIPTION,
        "GFX·UI·복장·스크립팅·VFX·빌딩·모델링·애니메이션": "GFX 디자이너 · 애니메이터 · 모델러",
        "GFX · UI · 복장 · 스크립팅 · VFX · 빌딩 · 모델링 · 애니메이션": "Roblox GFX · 애니메이션 · 모델링",
        "② 개발자 찾기 · 작품 알리기": "② 작가 찾기 · 작품 알리기",
        " · 개발 질문 ": " · 배움과 질문 ",
        "**개발자 신청** — 분야 선택 후": "**개발자 신청** — GFX·애니메이션·모델링 중 지원할 분야를 모두 선택한 후",
    }

    def updated(text):
        for old, new in replacements.items():
            text = text.replace(old, new)
        if panel in ("verification", "rules"):
            text = re.sub(r"계정 생성 후 [0-9]+일 이상", "계정 생성 후 5분 이상", text)
            text = text.replace("**인증 전 확인**", "**규칙에 동의하면 아래 인증 버튼을 한 번 눌러 주세요.**")
            text = text.replace("위 내용에 동의하면 아래 버튼을 눌러 주세요. 인증 후", "인증 후")
        return text

    data = deepcopy(card.to_dict())
    if data.get("description"):
        data["description"] = updated(data["description"])
    for field in data.get("fields", []):
        field["name"] = updated(field["name"])
        field["value"] = updated(field["value"])
        if pictures and " · 배움과 질문 " in field["value"] and pictures.mention not in field["value"]:
            field["value"] += f" · 작품 공유 {pictures.mention}"
    return discord.Embed.from_dict(data)


async def roster_summary(guild, roles, state):
    """Count verified creators using the same rules as the commission picker."""
    keys = ["member", *(f"field:{field}" for field in FIELDS)]
    linked = {key: roles.get(state.get(f"role:{key}")) for key in keys}
    if not all(linked.values()):
        return "의뢰 담당자 집계 보류 · 멤버 또는 분야 역할 연결 확인"
    counts = dict.fromkeys(FIELDS, 0)
    try:
        async for member in guild.fetch_members(limit=None):
            for field in FIELDS:
                if eligible_developer(member, linked, field):
                    counts[field] += 1
    except (discord.ClientException, discord.HTTPException):
        return "담당자 수 조회 불가 · 멤버 인텐트와 Discord 연결 확인"
    return "의뢰 담당 가능 · " + " · ".join(f"{FIELDS[k]} {n}명" for k, n in counts.items())


async def plan_focus(bot, guild, actor_id, *, apply=False):
    require_guild(guild, bot.settings)
    if actor_id != guild.owner_id:
        raise UserError("Discord 서버 소유자만 분야 개편을 실행할 수 있습니다.")
    state = await bot.store.settings(guild.id)
    if not state.get("setup_complete"):
        raise UserError("기존 DDH 구성과 데이터베이스 연결을 확인해 주세요.")
    if apply and state.get(KEY):
        return "분야 개편을 이미 적용했습니다. 이후 직접 수정한 설정은 유지합니다."

    # Read a fresh snapshot before the first edit. Never adopt a similarly named
    # channel or role or call general provisioning/permission repair here.
    live = await bot.fetch_guild(guild.id)
    if live.owner_id != actor_id:
        raise UserError("현재 Discord 소유자 정보를 다시 확인해 주세요.")
    channels = {c.id: c for c in await fetch_supported_channels(guild)}
    roles = {r.id: r for r in await guild.fetch_roles()}
    open_count = len(await bot.store.tickets(guild.id, "open"))
    summary = [f"확인한 채널 {len(channels)}개 · 역할 {len(roles)}개 · 열린 티켓 {open_count}개",
               await roster_summary(guild, roles, state)]
    if state.get(KEY):
        return "\n".join(["이미 적용된 개편입니다. 이후 수동 설정은 유지합니다.", *summary])
    changes, skipped, blocked = [], [], []

    def tracked(prefix, key):
        value = state.get(prefix + key)
        if value and sum(v == value for k, v in state.items() if k.startswith(prefix)) > 1:
            raise UserError(f"{key} 연결 ID가 중복되어 중단했습니다. 변경한 항목이 없습니다.")
        return value

    def queue(key, label, obj, **params):
        if params and not state.get(f"{KEY}:{key}"):
            changes.append((key, label, obj, params))

    if live.description != DESCRIPTION and not state.get(KEY + ":description") and not state.get(PRIOR) and not state.get(PRIOR + ":description"):
        if guild.me.guild_permissions.manage_guild:
            queue("description", "서버 소개", guild, description=DESCRIPTION)
        else:
            blocked.append("서버 관리 권한")

    if live.verification_level != discord.VerificationLevel.medium:
        if state.get(KEY + ":moderate"):
            blocked.append("인증 수준이 적용 후 변경됨 · 수동 설정 유지")
        elif not guild.me.guild_permissions.manage_guild:
            blocked.append("인증 수준 변경 권한")
        else:
            queue("moderate", "Discord 인증 수준 → Medium", guild, verification_level=discord.VerificationLevel.medium)

    for key, (old, name) in STUDIO_CATEGORIES.items():
        category = channels.get(tracked("category:", key))
        if not isinstance(category, discord.CategoryChannel) or category.name == name:
            continue
        if category.name != old or any(c.name == name for c in channels.values()):
            skipped.append(f"{key} 카테고리 이름")
        elif not category.permissions_for(guild.me).manage_channels:
            blocked.append(f"{key} 카테고리 관리")
        else:
            queue("category:" + key, f"{old} → {name}", category, name=name)

    for field, old_name in ORIGINAL_FIELD_ROLES.items():
        role = roles.get(tracked("role:", f"field:{field}"))
        target = FIELD_ROLE_NAMES.get(field, "보관・" + old_name)
        if not role:
            if field in FIELDS:
                blocked.append(f"{field} 역할 연결")
            continue
        if state.get(f"{KEY}:{field}"):
            continue
        if role.name not in (old_name, target):
            skipped.append(f"{field} 역할 이름·색상")
            continue
        params = {}
        if role.name == old_name and target != old_name and not (state.get(PRIOR) or state.get(f"{PRIOR}:{field}")):
            params["name"] = target
        if field in FIELD_COLOURS and role.colour.value == 0xF1C40F:
            params["colour"] = discord.Colour(FIELD_COLOURS[field])
        if not params:
            continue
        if (role.managed or role.is_default() or role >= guild.me.top_role
                or not guild.me.guild_permissions.manage_roles
                or any(r.id != role.id and r.name == target for r in roles.values())):
            blocked.append(f"{field} 역할 권한·중복")
        else:
            label = f"{role.name} → {target}" if "name" in params else role.name
            queue(field, label + (" · 색상" if "colour" in params else ""), role, **params)

    review = channels.get(tracked("channel:", "commission_reviews"))
    if isinstance(review, discord.TextChannel) and review.topic == "완료된 의뢰의 신청자가 남긴 별점 후기 · 티켓의 후기 버튼 이용":
        queue("review-topic", f"{review.mention} 후기 안내", review,
              topic="Roblox GFX · 애니메이션 · 모델링 | 납품 후 신청자가 작성한 별점과 후기")

    for spec in CHANNELS:
        if spec.key not in OLD_TOPICS or state.get(f"{KEY}:{spec.key}"):
            continue
        channel = channels.get(tracked("channel:", spec.key))
        if not isinstance(channel, discord.ForumChannel if spec.forum else discord.TextChannel):
            skipped.append(f"{spec.name} 연결·유형")
            continue
        params = {}
        topic, sep, suffix = (channel.topic or "").partition("\n이전 대화 기록: ")
        if topic == OLD_TOPICS[spec.key]:
            params["topic"] = spec.topic + sep + suffix
        elif topic != spec.topic:
            skipped.append(f"{spec.name} 주제")
        if spec.key == "questions" and channel.name == "질문-question":
            if not any(c.name == spec.name for c in channels.values()):
                params["name"] = spec.name
            else:
                skipped.append("학습 채널 이름 중복")
        if spec.forum and spec.key != "ideas":
            try:
                tags = focused_tags(channel, spec.key)
            except UserError as exc:
                skipped.append(f"{spec.name} {exc}")
            else:
                if tags:
                    params["available_tags"] = tags
        if params:
            if not channel.permissions_for(guild.me).manage_channels:
                blocked.append(f"{spec.name} 채널 관리")
            else:
                labels = {"name": spec.name, "topic": "주제", "available_tags": "태그"}
                queue(spec.key, f"{channel.mention} {' · '.join(labels[k] for k in params)}", channel, **params)

    for key, panel in PANELS.items():
        if state.get(f"{KEY}:panel:{panel}"):
            continue
        channel = channels.get(tracked("channel:", key))
        mid = state.get(f"message:{panel}")
        if not isinstance(channel, discord.TextChannel) or not mid:
            skipped.append(f"{panel} 패널 미연결")
            continue
        try:
            message = await channel.fetch_message(mid)
        except discord.NotFound:
            skipped.append(f"{panel} 패널 없음")
            continue
        except discord.Forbidden:
            blocked.append(f"{panel} 읽기 권한")
            continue
        if (message.author.id != guild.me.id or len(message.embeds) != 1
                or message.embeds[0].footer.text != f"DDH:{panel}:v1"):
            skipped.append(f"{panel} 작성자·표식")
            continue
        old = message.embeds[0]
        card = focused_embed(old, channels.get(state.get("channel:pictures")), panel)
        if old.to_dict() != card.to_dict():
            queue("panel:" + panel, f"{channel.mention} 안내문", message, embed=card,
                  allowed_mentions=discord.AllowedMentions.none())

    lines = [f"**DDH · {'적용 결과' if apply else '미리보기'}**",
             *summary,
             "Discord 인증 Medium · 계정 생성 5분 후 버튼 인증 · 적용 완료 시 멤버 역할 공지 1회",
             "GFX · 애니메이션 · 모델링 신규 의뢰와 후기 | 기존 역할 보유자·권한·글·티켓 유지",
             "종료 분야의 기본 포럼 태그는 ID를 보존하고 ‘보관’으로 표시해 운영진만 붙일 수 있습니다."]
    if any(key == "description" for key, *_ in changes):
        lines.extend([f"현재 소개  {(live.description or '없음')[:160]}", f"새 소개  {DESCRIPTION}"])
    if apply:
        for key, label, obj, params in changes:
            try:
                if key.startswith("panel:"):
                    await obj.edit(**params)
                else:
                    result = await obj.edit(reason=REASON, **params)
                    if key == "moderate" and result.verification_level != discord.VerificationLevel.medium:
                        blocked.append("Discord 인증 수준 확인 실패")
                        continue
            except discord.HTTPException as exc:
                blocked.append(f"{label} (Discord {exc.status})")
                continue
            await bot.store.set(guild.id, f"{KEY}:{key}", True)
            lines.append("✓ " + label)
        if not blocked:
            # A single durable owner request. Publication is gated on the final
            # completion marker so a partially applied migration cannot ping.
            await bot.store.set(guild.id, RELEASE_NOTICES_KEY, True)
            await bot.store.set(guild.id, KEY, True)
            lines.append("개편 완료 · 직접 바꾼 설정을 자동으로 복원하지 않습니다.")
    else:
        lines.extend("• " + label for _, label, *_ in changes)
        lines.append("적용하려면 `/분야개편 apply:True`를 실행하세요.")
    if skipped:
        lines.append("그대로 유지 · " + ", ".join(skipped))
    if blocked:
        lines.append("미적용 · " + ", ".join(blocked) + "\n확인 후 다시 실행하세요. 완료한 항목은 건너뜁니다.")
    return "\n".join(lines)


@app_commands.command(name="분야개편", description="DDH 소유자 전용 · GFX·애니메이션·모델링 개편 미리보기 및 한 번 적용")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.describe(apply="True면 서버 개편·인증 Medium 적용 후 멤버 역할 공지 1회")
async def reform(interaction: discord.Interaction, apply: bool = False):
    bot = interaction.client
    await interaction.response.defer(ephemeral=True, thinking=True)
    async with bot.mutation_lock:
        report = await plan_focus(bot, interaction.guild, interaction.user.id, apply=apply)
    if apply and await bot.store.get(interaction.guild.id, KEY):
        try:
            await publish_release(bot, interaction.guild)
        except (UserError, discord.HTTPException) as exc:
            reason = str(exc) if isinstance(exc, UserError) else f"Discord HTTP {exc.status}"
            report += f"\n공지 대기 · {reason} · 전송을 재시도합니다."
        else:
            sent = await bot.store.get(interaction.guild.id, RELEASE_SENT_KEY)
            report += "\n멤버 공지 게시 완료 · 재전송하지 않습니다." if sent else "\n개편 공지 꺼짐"
    for start in range(0, len(report), 1900):
        await reply(interaction, report[start:start + 1900])
