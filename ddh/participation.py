"""Owner-requested activity sample. No message contents or identities are persisted."""
from datetime import timedelta

import discord

from ddh.blueprint import FIELDS
from ddh.commissions import eligible_developer


async def report(guild, state, roles, members):
    now = discord.utils.utcnow()
    since = now - timedelta(days=7)
    member_role = roles.get(state.get("role:member"))
    if member_role is None or member_role.is_default() or member_role.managed:
        return "멤버 역할 연결 확인 필요 · 활동 집계 생략"
    users = {m.id: m for m in members if not m.bot}
    joined = {i for i, m in users.items() if m.joined_at and m.joined_at >= since}
    verified = {i for i, m in users.items() if member_role in m.roles}
    counts = []
    for field, label in FIELDS.items():
        key = f"field:{field}"
        role = roles.get(state.get("role:" + key))
        eligible = {"member": member_role, key: role}
        n = sum(eligible_developer(m, eligible, field) for m in users.values()) if role else None
        counts.append(f"{label} {n}명" if role else f"{label} 역할 미연결")
    active, days, warnings = set(), {}, set()

    async def sample(channel, limit):
        participants = set()
        n = 0
        async for msg in channel.history(limit=limit, after=since, oldest_first=False):
            n += 1
            if msg.author.id in users and not msg.webhook_id and not msg.is_system():
                participants.add(msg.author.id)
                days.setdefault(msg.author.id, set()).add((msg.created_at + timedelta(hours=9)).date())
        active.update(participants)
        if n == limit:
            warnings.add("메시지 표본 한도")
        return participants

    def readable(channel):
        return (channel and channel.permissions_for(member_role).view_channel
                and channel.permissions_for(guild.me).read_message_history)

    def channel(key):
        return guild.get_channel(state.get("channel:" + key, 0))

    results = []
    try:
        chat = channel("general")
        if isinstance(chat, discord.TextChannel) and readable(chat):
            await sample(chat, 500)
        else:
            warnings.add("채팅 조회 불가")
    except discord.HTTPException:
        warnings.add("채팅 조회 실패")
    try:
        threads = await guild.active_threads()
        for key, title in (("questions", "질문"), ("pictures", "작품")):
            forum = channel(key)
            if not isinstance(forum, discord.ForumChannel) or not readable(forum):
                warnings.add(title + " 조회 불가")
                continue
            posts = {t.id: t for t in threads if t.parent_id == forum.id and t.created_at >= since}
            try:
                archived = 0
                async for t in forum.archived_threads(limit=26, before=now):
                    archived += 1
                    if archived == 26:
                        warnings.add(title + " 보관 글 표본 한도")
                    if t.archive_timestamp and t.archive_timestamp < since:
                        break
                    if t.created_at >= since:
                        posts[t.id] = t
                if len(posts) > 25:
                    warnings.add(title + " 최근 25건만")
                checked = unanswered = 0
                for t in sorted(posts.values(), key=lambda x: x.id, reverse=True)[:25]:
                    if t.owner_id not in users:
                        continue
                    others = await sample(t, 100) - {t.owner_id}
                    checked += 1
                    unanswered += not others
                results.append(f"{title} {checked}건 중 다른 멤버의 답글 미확인 {unanswered}건")
            except discord.HTTPException:
                warnings.add(title + " 일부 조회 실패")
    except (discord.HTTPException, discord.ClientException):
        warnings.add("포럼 조회 실패")
    lines = ["**최근 7일 · 현재 남아 있는 일반 사용자 기준**",
             f"현재 {len(users)}명 · 인증 {len(verified)}명 · 신규 {len(joined)}명 중 참여 {len(joined & active)}명",
             f"참여 {len(active)}명 · 이틀 이상 참여 {sum(len(v) >= 2 for v in days.values())}명",
             *results, "배정 자격 · " + " / ".join(counts),
             "채팅 최근 500건과 질문·작품 새 글 각 25개(글당 최근 100건) 기준. 음성·비공개 티켓 제외."]
    if warnings:
        lines.append("부분 집계 · " + ", ".join(sorted(warnings)))
    return "\n".join(lines)
