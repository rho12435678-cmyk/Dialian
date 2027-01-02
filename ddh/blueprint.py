"""Declarative server layout and permission policy."""
from dataclasses import dataclass

import discord

MODELING_KEY = "owner:studio:modeling:v1"
STUDIO_KEY = "owner:gfx-animation:v2"
FIELD_COLOURS = {"gfx": 0x42C6DB, "animation": 0xA98BFF, "modeling": 0xF4AE42}
STUDIO_CATEGORIES = {
    "community": ("💬 커뮤니티・Chat", "🎬 작업실・Studio"),
    "jobs": ("💼 거래・Market", "🤝 협업・Collab"),
    "creators": ("🎨 개발자 포트폴리오", "🖼 작품집・Portfolio"),
    "commissions": ("🛒 제작 의뢰・Commissions", "📩 제작 의뢰・Commissions"),
}
LEGACY_DESCRIPTION = (
    "DDH는 Roblox GFX와 애니메이션을 함께 배우는 커뮤니티입니다. "
    "작품을 공유하고 피드백을 나누세요. 포트폴리오에서 원하는 작가를 찾아 비공개로 제작을 의뢰할 수 있습니다."
)
TWO_FIELD_DESCRIPTION = (
    "DDH는 Roblox GFX와 애니메이션 두 분야에 집중합니다. 조명과 구도부터 포즈와 타이밍까지 함께 배우고, "
    "막힌 부분을 질문하고, 서로의 연습작에 피드백을 남겨요. 작품 의뢰도 GFX와 애니메이션만 받습니다."
)
DESCRIPTION = (
    "DDH는 Roblox GFX·애니메이션·모델링을 함께 배우는 커뮤니티입니다. "
    "작품을 공유하고 피드백을 나누거나, 포트폴리오에서 작가를 골라 비공개로 제작을 의뢰하세요."
)
ICONS_KEY = "owner:studio:icons"
CHANNEL_ICONS = {
    "announcements": "📢", "updates": "🆕", "rules": "📜", "guide": "🧭",
    "support_panel": "🎫", "commission_panel": "📩", "partners": "🤝",
    "general": "💬", "pictures": "🖼️", "questions": "💡", "ideas": "🧠",
    "hiring": "📋", "portfolio": "🎨", "lounge": "🔊", "workroom": "🎧",
    "staff_chat": "🔑", "audit": "🗂️", "security_log": "🛡️",
    "verification": "✅", "commission_reviews": "⭐", "invite_board": "🏆",
}
FIELDS = {"gfx": "GFX", "animation": "애니메이션", "modeling": "모델링"}
# Historical tickets and reviews keep their original field IDs.
RETIRED_FIELDS = {
    "ui": "UI", "clothing": "복장", "scripting": "스크립터",
    "vfx": "VFX", "building": "빌더",
}
ALL_FIELDS = {**FIELDS, **RETIRED_FIELDS}
KINDS = {"partner": "파트너 문의", "feedback": "서버 피드백", "developer": "개발자 신청", "commission": "작품 제작 의뢰"}
LAYOUT_VERSION = "2026-11-owner-controlled-v4"

# Preserve field-specific verification and ticket approvals, but expose just
# one portfolio board with field tags to reduce the visible channel list.
ORIGINAL_FIELD_ROLES = {
    "gfx": "GFX・그래픽",
    "ui": "UI・인터페이스",
    "clothing": "복장・Clothing",
    "scripting": "스크립터・Scripter",
    "vfx": "VFX・이펙트",
    "building": "빌더・Builder",
    "modeling": "모델러・Modeler",
    "animation": "애니메이터・Animator",
}
FIELD_ROLE_NAMES = {"gfx": "GFX・Designer", "animation": "애니메이션・Animator", "modeling": "모델러・Modeler"}
ROLES = {
    "staff": ("운영자", 0xE67E22),
    "admin": ("관리자・Admin", 0xD35400),
    "developer": ("개발자・Developer", 0x3498DB),
    "partner": ("파트너・Partner", 0x9B59B6),
    "member": ("멤버・Member", 0x95A5A6),
    **{f"field:{key}": (FIELD_ROLE_NAMES[key], FIELD_COLOURS[key]) for key in FIELDS},
}

# Only used when the tracked role ID is unavailable (for old DDH installs).
ROLE_ALIASES = {
    "staff": ("운영자", "운영자・Operator"),
    "admin": ("관리자", "Admin"),
    "developer": ("개발자",),
    "partner": ("파트너",),
    "member": ("멤버",),
    **{f"field:{key}": (name, ORIGINAL_FIELD_ROLES[key]) for key, name in FIELDS.items()},
}


@dataclass(frozen=True)
class Category:
    key: str
    name: str
    private: bool = False
    aliases: tuple[str, ...] = ()


# Five public sections; ticket and staff areas remain private.
CATEGORIES = (
    Category("info", "📌 안내・Info", aliases=("📌 안내", "Information", "📌 안내 • Info")),
    Category("support", "📨 문의・Support", aliases=("📨 문의", "📨 문의 • Support")),
    Category("community", STUDIO_CATEGORIES["community"][1], aliases=(STUDIO_CATEGORIES["community"][0], "💬 커뮤니티", "Text Channels", "💬 커뮤니티 • Chat")),
    Category("jobs", STUDIO_CATEGORIES["jobs"][1], aliases=(STUDIO_CATEGORIES["jobs"][0], "🤝 구인·구직", "💼 거래 • Market")),
    Category("commissions", STUDIO_CATEGORIES["commissions"][1], aliases=(STUDIO_CATEGORIES["commissions"][0],)),
    Category("creators", STUDIO_CATEGORIES["creators"][1], aliases=(STUDIO_CATEGORIES["creators"][0],)),
    Category("voice", "🔊 음성・Voice", aliases=("🔊 음성 채널", "Voice Channels", "🔊 음성 • Voice")),
    Category("ops", "🔒 운영・Staff", True, aliases=("🛠 운영", "🔒 운영 • Staff")),
)


@dataclass(frozen=True)
class Channel:
    key: str
    name: str
    category: str
    policy: str = "member"
    voice: bool = False
    aliases: tuple[str, ...] = ()
    topic: str = ""
    forum: bool = False
    news: bool = False


CHANNELS = (
    # News channels are the first visible items in the Info category.
    Channel("announcements", "공지-news", "info", "readonly",
            aliases=("공지사항", "announcements"), news=True),
    Channel("updates", "업데이트-updates", "info", "readonly",
            aliases=("업데이트-공지", "업데이트 공지", "update-announcements", "updates"),
            topic="DDH 업데이트 · 운영자가 승인한 기능과 이용 안내", news=True),
    Channel("rules", "규칙-rules", "info", "readonly",
            aliases=("시작·규칙", "welcome-and-rules")),
    Channel("guide", "가이드-guide", "info", "readonly",
            aliases=("가이드", "이용안내", "guide"),
            topic="Roblox GFX · 애니메이션 · 모델링 시작 가이드 | 학습 · 작품 공유 · 작가 신청 · 의뢰", news=True),

    # Announcement channels with permanent bot buttons, no regular user posts.
    Channel("support_panel", "문의-support", "support", "readonly",
            aliases=("문의·신청",), topic="GFX 디자이너 · 애니메이터 · 모델러 신청 | 파트너 · 피드백 · 신고", news=True),
    Channel("commission_panel", "의뢰안내-commission", "commissions", "readonly",
            topic="GFX · 애니메이션 · 모델링 의뢰 | 포트폴리오 확인 → 작가 선택 → 비공개 상담"),
    Channel("partners", "파트너-partners", "support", "readonly",
            aliases=("파트너-소개",), news=True),

    Channel("general", "채팅-chat", "community",
            aliases=("자유채팅", "general"), topic="Roblox GFX · 애니메이션 · 모델링 작업 이야기와 질문을 편하게 나누세요."),
    Channel("pictures", "작품공유-showcase", "community", forum=True,
            aliases=("사진-pics", "작품공유", "작품-공유"), topic="GFX 렌더, 애니메이션 영상, 3D 모델을 공유하세요. 제작 과정과 피드백을 원하는 부분을 적어 주세요."),
    Channel("questions", "배움과질문-learning", "community", forum=True,
            aliases=("개발질문", "질문-help", "질문-question"),
            topic="GFX 조명·구도·렌더링, 애니메이션 리깅·포즈·타이밍, 모델링 토폴로지·UV·텍스처를 함께 배워요. 사용 도구와 시도한 방법을 알려 주세요. 개인정보는 가려 주세요."),
    Channel("ideas", "아이디어-ideas", "community", forum=True,
            topic="GFX 장면, 애니메이션 연출, 모델링 소품 아이디어 · 함께 해 볼 작업을 제안해 주세요."),

    Channel("hiring", "구인-hiring", "jobs", forum=True,
            aliases=("구인",),
            topic="GFX 디자이너 · 애니메이터 · 모델러 구인 | 프로젝트 / 역할 / 예산·보상 / 기간 / 연락 방법"),
    Channel("portfolio", "포트폴리오-portfolio", "creators", "developer", forum=True,
            aliases=("포트폴리오",),
            topic="GFX · 애니메이션 · 모델링 포트폴리오 | 승인된 개발자는 분야 태그, 본인 작품, 의뢰 가능 여부와 연락 방법을 올려 주세요. 멤버는 댓글로 문의할 수 있습니다."),

    Channel("lounge", "라운지-voice", "voice", voice=True, aliases=("라운지", "Lounge")),
    Channel("workroom", "작업-work", "voice", voice=True, aliases=("공동작업실",)),

    Channel("staff_chat", "운영진-chat", "ops", "private",
            aliases=("운영진-대화",)),
    Channel("audit", "로그-logs", "ops", "log", aliases=("운영-로그",)),
    Channel("security_log", "보안-security", "ops", "log",
            topic="AutoMod 및 권한·변경량 점검 알림"),
)

def role_permissions(key):
    if key == "admin":
        # Dedicated management role, but no dangerous global Administrator
        # bypass. The server owner must assign it manually.
        return discord.Permissions(
            manage_guild=True, manage_channels=True, manage_roles=True,
            manage_messages=True, manage_threads=True, view_audit_log=True,
            kick_members=True, ban_members=True, moderate_members=True,
            mute_members=True, deafen_members=True, move_members=True,
        )
    if key == "staff":
        return discord.Permissions(manage_messages=True, moderate_members=True,
                                   mute_members=True, deafen_members=True, move_members=True)
    return discord.Permissions.none()


def access(*, write=True, voice=False):
    return discord.PermissionOverwrite(
        view_channel=True, read_message_history=True, send_messages=write,
        attach_files=write, embed_links=write, add_reactions=write,
        create_public_threads=False, create_private_threads=False,
        send_messages_in_threads=write, mention_everyone=False,
        connect=voice, speak=voice, stream=voice, use_voice_activation=voice,
    )


def overwrites(guild, roles, policy="member", *, voice=False, owner=None, closed=False):
    private = policy in ("private", "log")
    result = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=not private, read_message_history=not private,
            send_messages=False, send_messages_in_threads=False, add_reactions=False,
            create_public_threads=False, create_private_threads=False,
            connect=False, speak=False, mention_everyone=False,
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True,
            embed_links=True, attach_files=True, manage_channels=True, manage_messages=True,
            connect=True, speak=True,
        ),
        roles["staff"]: access(voice=voice),
        roles["admin"]: access(voice=voice),
    }
    if policy == "log":
        for key in ("staff", "admin"):
            result[roles[key]] = access(write=False)
            result[roles[key]].manage_messages = False
            result[roles[key]].manage_threads = False
            result[roles[key]].manage_channels = False
            result[roles[key]].manage_webhooks = False
    writer = roles.get(policy)
    if writer:
        result[writer] = access(voice=voice)
    if owner is not None:
        result[owner] = access(write=not closed)
    return result


def commission_hub_overwrites(guild, roles):
    result = {target: discord.PermissionOverwrite.from_pair(*value.pair())
              for target, value in strict_readonly_overwrites(guild, roles).items()}
    trusted = {roles["member"].id, roles["staff"].id, roles["admin"].id, guild.me.id}
    for target, overwrite in result.items():
        overwrite.view_channel = target.id in trusted
    return result


# Public read-only channels are hardened independently of the category.
# Discord combines role overwrites: @everyone denying Send Messages is NOT
# sufficient if another public role explicitly grants it.
READONLY_CHANNEL_KEYS = (
    "announcements", "updates", "rules", "guide", "support_panel", "partners",
)


def strict_readonly_overwrites(guild, roles, *, updates=False):
    """Keep public notices readable but writable only by trusted staff/bot.

    Explicit denials apply to all other roles, including custom public roles.
    Replacing the channel's overwrites also removes any stale per-user write
    grants. The server owner and members with Administrator permission remain
    outside channel-level restrictions by Discord's design.
    """
    result = overwrites(guild, roles, "readonly")
    blocked = discord.PermissionOverwrite(
        view_channel=True, read_message_history=True,
        send_messages=False, send_messages_in_threads=False,
        create_public_threads=False, create_private_threads=False,
        attach_files=False, embed_links=False, add_reactions=False,
        create_polls=False, manage_threads=False, manage_webhooks=False,
        mention_everyone=False,
    )
    # Do not exceed the Discord API limit of 100 permission overwrites.
    # @everyone, operator, admin and bot are included in this count.
    result[guild.default_role] = blocked
    protected = {guild.default_role.id, roles["staff"].id, roles["admin"].id}
    for role in guild.roles:
        if role.id not in protected:
            result[role] = blocked
    if len(result) > 100:
        raise ValueError(
            "공지 채널 역할별 권한 덮어쓰기 100개 제한 초과: "
            "일반 역할을 줄이거나 관리자에게 권한 정책을 점검받아야 합니다."
        )
    for key in ("staff", "admin"):
        result[roles[key]] = access()
        result[roles[key]].manage_threads = True
    result[guild.me].mention_everyone = updates
    return result


def layout_summary():
    lines = ["**Dial Dev Hub 서버 구성**", "역할: " + ", ".join(v[0] for v in ROLES.values())]
    for category in CATEGORIES:
        names = [c.name for c in CHANNELS if c.category == category.key]
        lines.append(f"• {category.name}: {', '.join(names) or '비공개 티켓 자동 생성'}")
    lines.append("\n초기 구성은 없는 항목만 만듭니다. 기존 DDH는 `/분야개편`으로 점검하세요.")
    return "\n".join(lines)
