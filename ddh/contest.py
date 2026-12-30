"""Automatic, weekly showcase contest for a single Dialian process."""
import asyncio
import time
from collections import Counter
from datetime import datetime, timezone

import discord

from ddh.blueprint import FIELDS
from ddh.server import UserError, channel_for, require_guild

KEY = "contest:weekly"
DAY = 86400
WEEK = 7 * DAY
THEMES = ("비 오는 퇴근길", "첫 비행", "옥상에서 본 노을", "마지막 열차", "멈춰 버린 시간", "뜻밖의 만남",
          "네온 골목", "눈 내리는 아침")


def new_round(previous, start, step=1):
    return dict(active=True, start=start, number=previous.get("number", 0) + step,
                serial=previous.get("serial", 0), entries={}, votes={}, sent=[])


def phase(state, now):
    age = now - state["start"]
    return "end" if age >= WEEK else "vote" if age >= 5 * DAY else "open"


def heading(state):
    return f'제{state["number"]}회 · {THEMES[(state["number"] - 1) % len(THEMES)]}'


def link(guild, item, label):
    return f'[{label}](https://discord.com/channels/{guild.id}/{item["thread"]})'


def change(state, now, uid, action, *, field=None, thread=None, entry=None):
    stage = phase(state, now)
    items = state["entries"]
    if action in ("GFX 출품", "애니메이션 출품", "출품 취소"):
        if stage != "open":
            raise UserError("출품 기간이 끝났어요.")
        if action == "출품 취소":
            if entry not in items or items[entry]["author"] != uid:
                raise UserError("내 출품 번호를 확인해 주세요.")
            del items[entry]
            return "출품을 취소했어요. 원본 글은 유지됩니다."
        if any(x["thread"] == thread or (x["author"] == uid and x["field"] == field)
               for x in items.values()):
            raise UserError("한 작품은 한 분야에만, 분야별 1인 1작품까지 가능해요. 변경하려면 먼저 취소해 주세요.")
        state["serial"] += 1
        items[str(state["serial"])] = dict(author=uid, field=field, thread=thread)
        return f'#{state["serial"]} · {FIELDS[field]} 출품 완료!'
    if stage != "vote":
        raise UserError("투표 기간에만 가능해요.")
    if entry not in items:
        raise UserError("목록에서 이번 주 작품 번호를 확인해 주세요.")
    item = items[entry]
    key = f'{uid}:{item["field"]}'
    if action == "투표 취소":
        if state["votes"].get(key) != entry:
            raise UserError("내가 투표한 번호를 확인해 주세요.")
        del state["votes"][key]
        return "투표를 취소했어요."
    if action != "투표" or item["author"] == uid:
        raise UserError("자신의 작품에는 투표할 수 없어요.")
    state["votes"][key] = entry
    return f'{FIELDS[item["field"]]} #{entry}에 투표했어요. 마감 전 다른 작품에 투표하면 표가 이동해요.'


def results(state, guild, valid):
    counts = Counter(state["votes"].values())
    lines = []
    for field, label in FIELDS.items():
        pool = [k for k, v in state["entries"].items() if v["field"] == field and k in valid]
        best = max((counts[k] for k in pool), default=0)
        if not best:
            lines.append(f'{label} · ' + ("득표작 없음" if pool else "출품작 없음"))
            continue
        winners = [k for k in pool if counts[k] == best]
        lines.append(f'🏆 **{label}** · {best}표' + (" · 공동 수상" if len(winners) > 1 else ""))
        for k in winners:
            item = state["entries"][k]
            lines.append(f'<@{item["author"]}>  ' + link(guild, item, f"작품 #{k}"))
    return lines


def listing(state, guild, now, page):
    stage = phase(state, now)
    end = state["start"] + (5 * DAY if stage == "open" else WEEK)
    titles = {"open": "접수 마감", "vote": "투표 마감", "end": "마감 · 결과 집계 중"}
    entries = list(state["entries"].items())
    pages = max(1, (len(entries) + 9) // 10)
    if not 1 <= page <= pages:
        raise UserError(f"1~{pages}페이지 중 선택해 주세요.")
    rows = [f'**{heading(state)}** · {titles[stage]} <t:{end}:f>']
    for k, item in entries[10*(page-1):10*page]:
        rows.append(f'#{k}  {FIELDS[item["field"]]} · ' + link(guild, item, "작품 보기"))
    rows.append(f'총 {len(entries)}작품 · {page}/{pages}페이지')
    rows.append("본인의 작품공유 글에서 /ddh contest → 분야별 출품" if stage == "open" else
                "마감 후 결과는 채팅에서 확인하세요." if stage == "end" else
                "/ddh contest → 투표 → number에 작품 번호 입력 · 분야별 1표")
    return "\n".join(rows)


class Contest:
    def __init__(self, bot):
        self.bot = bot
        self.store = bot.store
        self.lock = asyncio.Lock()

    async def channels(self, guild):
        chat = await channel_for(guild, self.store, "general")
        forum = await channel_for(guild, self.store, "pictures")
        if not isinstance(chat, discord.TextChannel) or not isinstance(forum, discord.ForumChannel):
            raise UserError("기존 채팅 채널과 작품공유 포럼 연결을 확인해 주세요.")
        perms = chat.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.read_message_history
                and forum.permissions_for(guild.me).view_channel):
            raise UserError("채팅의 봇 게시·기록 읽기 권한과 작품공유 열람 권한을 확인해 주세요.")
        return chat, forum

    async def manage(self, guild, action):
        async with self.lock:
            state = await self.store.get(guild.id, KEY, {})
            if action == "중지":
                await self.store.set(guild.id, KEY, dict(active=False, number=state.get("number", 0),
                                                         serial=state.get("serial", 0)))
                return "중지했어요. 이번 회차의 출품·투표 등록을 종료하고 원본 작품은 유지합니다."
            if state.get("active"):
                return listing(state, guild, int(time.time()), 1)
            if action != "시작":
                return ("중지됨 · 시작을 선택하면 새 회차가 열립니다." if state else
                        "자동 개최 대기 중 · 채팅과 작품공유 권한 확인 후 접수 5일, 투표 2일을 반복합니다.")
            if not await self.store.get(guild.id, "setup_complete", False):
                raise UserError("서버 설정을 먼저 완료해 주세요.")
            chat, forum = await self.channels(guild)
            state = new_round(state, int(time.time()))
            await self.store.set(guild.id, KEY, state)
            await self.publish(guild, chat, forum, state, "open")
            return "주간 콘테스트를 시작했어요.\n" + listing(state, guild, int(time.time()), 1)

    async def member(self, interaction, action, number, page):
        g, user = interaction.guild, interaction.user
        require_guild(g, self.bot.settings)
        async with self.lock:
            state = await self.store.get(g.id, KEY, {})
            if not state.get("active"):
                raise UserError("진행 중인 콘테스트가 없어요.")
            role = g.get_role(await self.store.get(g.id, "role:member", 0))
            forum = await channel_for(g, self.store, "pictures")
            if (user.bot or not role or role.is_default() or role.managed or
                    (role not in user.roles and user.id != g.owner_id) or
                    not forum.permissions_for(user).view_channel):
                raise UserError("작품공유를 볼 수 있는 인증 멤버만 참여할 수 있어요.")
            if action == "목록":
                return listing(state, g, int(time.time()), page)
            thread = interaction.channel
            field = {"GFX 출품": "gfx", "애니메이션 출품": "animation"}.get(action)
            if field:
                if (not isinstance(thread, discord.Thread) or thread.parent_id != forum.id
                        or thread.owner_id != user.id or thread.locked or thread.is_private()
                        or thread.created_at.timestamp() < state["start"]):
                    raise UserError(f"{forum.mention}에서 이번 회차 시작 후 직접 작성한 새 작품 글 안에서 출품해 주세요.")
            elif number is None:
                raise UserError("목록에 표시된 작품 번호를 number에 입력해 주세요.")
            message = change(state, int(time.time()), user.id, action, field=field,
                             thread=thread.id if field else None, entry=str(number))
            await self.store.set(g.id, KEY, state)
            return message

    async def valid_entries(self, guild, forum, state):
        valid = set()
        for key, item in state["entries"].items():
            try:
                thread = await guild.fetch_channel(item["thread"])
            except discord.NotFound:
                continue
            if (isinstance(thread, discord.Thread) and thread.parent_id == forum.id
                    and not thread.is_private() and thread.owner_id == item["author"]):
                valid.add(key)
        return valid

    async def publish(self, guild, chat, forum, state, stage):
        start = state["start"]
        title = heading(state)
        if stage == "open":
            lines = [f"**{title}**", f"{forum.mention}에 주제에 맞는 내 작품을 올리고 글 안에서",
                     "`/ddh contest` → GFX 출품 또는 애니메이션 출품",
                     f"분야별 1인 1작품 · 접수 마감 <t:{start+5*DAY}:f>", "이후 이틀간 멤버 투표로 분야별 수상작을 뽑아요."]
            title = "🎨 DDH 주간 콘테스트  ·  참가 모집"
        elif stage == "vote":
            lines = [f"**{title}** · {len(state['entries'])}작품", "`/ddh contest` → 목록에서 작품을 감상하세요.",
                     "투표를 선택하고 number에 작품 번호를 입력하세요.",
                     f"분야별 1표 · 본인 작품 제외 · 마감 <t:{start+WEEK}:f>"]
            title = "🗳️ DDH 주간 콘테스트  ·  투표 시작"
        else:
            lines = results(state, guild, await self.valid_entries(guild, forum, state))
            title = "🏆 " + title + "  ·  결과"
        # Split large ties without truncating names. Record each sent page.
        for offset in range(0, len(lines), 30):
            tag = f"DDH · {state['number']}회 · {stage} · {offset//30+1}"
            if tag in state["sent"]:
                continue
            card = discord.Embed(title=title, description="\n".join(lines[offset:offset+30]),
                                 colour=0xFFC857 if stage == "end" else 0x7767E6)
            card.set_footer(text=tag)
            after = datetime.fromtimestamp(start-5, timezone.utc)
            if state.get("pending") == tag:
                async for msg in chat.history(after=after, limit=None):
                    if msg.author.id == guild.me.id and any(e.footer.text == tag for e in msg.embeds):
                        break
                else:
                    await chat.send(embed=card, allowed_mentions=discord.AllowedMentions.none())
            else:
                state["pending"] = tag
                await self.store.set(guild.id, KEY, state)
                await chat.send(embed=card, allowed_mentions=discord.AllowedMentions.none())
            state["sent"].append(tag)
            state.pop("pending", None)
            await self.store.set(guild.id, KEY, state)

    async def tick(self, guild):
        async with self.lock:
            require_guild(guild, self.bot.settings)
            state = await self.store.get(guild.id, KEY)
            if state is None:
                # Only a missing state starts automatically. A saved stop always wins.
                if not await self.store.get(guild.id, "setup_complete", False):
                    return
                chat, forum = await self.channels(guild)
                state = new_round({}, int(time.time()))
                await self.store.set(guild.id, KEY, state)
                await self.publish(guild, chat, forum, state, "open")
                return
            if not state.get("active"):
                return
            now = int(time.time())
            stage = phase(state, now)
            if stage == "vote" and not state["entries"]:
                return
            if any(f" · {stage} · " in tag for tag in state["sent"]) and stage != "end":
                return
            chat, forum = await self.channels(guild)
            if stage == "end":
                if state["entries"]:
                    await self.publish(guild, chat, forum, state, "end")
                step = (now-state["start"]) // WEEK
                state = new_round(state, state["start"] + step * WEEK, step)
                await self.store.set(guild.id, KEY, state)
                stage = phase(state, now)
                if stage != "open":
                    return
            await self.publish(guild, chat, forum, state, stage)
