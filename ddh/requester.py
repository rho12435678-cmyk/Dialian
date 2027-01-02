"""Staff-confirmed requester handover inside one private commission."""
import json

import discord
from discord import app_commands

from ddh.blueprint import FIELDS, access
from ddh.commissions import STAGES, ensure_private, visibility_plan
from ddh.content import embed, upsert_panel
from ddh.server import UserError, is_staff, require_guild, roles_for
from ddh.views import GuardedView

BUTTON = "ddh:commission:requester:v1"
PREFIX = "commission:requester:"
STEPS = {"received", "assigned", "quoted", "working", "revision"}


def supported(ticket):
    return (ticket["kind"] == "commission" and ticket["state"] == "open"
            and ticket["stage"] in STEPS and json.loads(ticket["fields"]).get("_field") in FIELDS)


def snapshot(ticket):
    return tuple(ticket[k] for k in ("id", "channel_id", "owner_id", "assigned_id", "stage", "updated_at"))


async def context(bot, guild, channel_id, actor_id, target_id=None):
    require_guild(guild, bot.settings)
    actor = await guild.fetch_member(actor_id)
    if not await is_staff(actor, bot.store):
        raise UserError("운영진만 의뢰 신청자를 교체할 수 있습니다.")
    ticket = await bot.tickets.current(guild, channel_id, requester_change=True)
    if ticket["kind"] != "commission" or json.loads(ticket["fields"]).get("_field") not in FIELDS:
        raise UserError("GFX·애니메이션·모델링 의뢰에서만 신청자를 변경할 수 있습니다.")
    row = await bot.store.commission_review(guild.id, ticket["id"])
    if row and (row["rating"] is not None or row["submitted_at"] or row["published_at"]):
        raise UserError("이미 후기가 제출되어 신청자를 변경할 수 없습니다.")
    if ticket["stage"] == "delivered":
        if actor.id != guild.owner_id or actor.id != (await bot.fetch_guild(guild.id)).owner_id:
            raise UserError("납품 후 신청자 기록 정정은 서버 소유자만 할 수 있습니다.")
        if not ticket.get("assigned_id"):
            raise UserError("납품한 담당 작가 기록을 먼저 확인해 주세요.")
    elif not supported(ticket):
        raise UserError("진행 중인 GFX·애니메이션·모델링 의뢰에서만 신청자를 변경할 수 있습니다.")
    pending = await bot.store.get(guild.id, PREFIX + str(ticket["id"]))
    if pending and target_id is not None and pending["target"] != target_id:
        raise UserError(f"중단된 교체가 있습니다. 같은 대상 <@{pending['target']}>으로 다시 시도해 주세요.")
    channel = await guild.fetch_channel(channel_id)
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild.id:
        raise UserError("원래 의뢰 채널을 확인해 주세요.")
    # The picker is ephemeral and cannot change the ticket. A member who
    # already has a direct allow may be the intended new requester.
    target = None
    if target_id is not None:
        if target_id == ticket["assigned_id"] or (target_id == ticket["owner_id"] and not pending):
            raise UserError("기존 신청자와 담당 작가를 제외한 멤버를 선택해 주세요.")
        try:
            target = await guild.fetch_member(target_id)
        except discord.NotFound as error:
            raise UserError("새 신청자가 서버에 없습니다.") from error
        role = (await roles_for(guild, bot.store, keys=("member",)))["member"]
        if (target.bot or target.pending or target.is_timed_out() or role.is_default()
                or role.managed or role not in target.roles):
            raise UserError("인증된 멤버만 새 신청자가 될 수 있습니다.")
        active = await bot.store.active(guild.id, target.id, "commission")
        if active and active["id"] != ticket["id"]:
            raise UserError("새 신청자에게 이미 진행 중인 의뢰가 있습니다.")
        await bot.tickets.check_requester_pending(guild.id, target.id, except_ticket=ticket["id"])
        changes = await visibility_plan(bot, guild, channel, ticket)
        changes.pop(target.id, None)
        if pending:
            changes.pop(pending["previous"], None)
        if changes and actor.id != guild.owner_id:
            raise UserError("이 티켓에 추가 열람 권한이 있습니다. 서버 소유자가 /신청자교체로 대상과 권한을 확인해 주세요.")
        ticket["_visibility"] = changes
    return ticket, channel, pending, target


async def retire_payment(bot, channel, ticket):
    # Never copy the original amount, bank data or terms to the new requester.
    for part in ("quote", "payment"):
        key = f"{part}:{ticket['id']}"
        if (await bot.store.get(channel.guild.id, "message:" + key)
                or (part == "quote" and ticket["stage"] == "quoted")
                or (part == "payment" and await bot.store.get(channel.guild.id, "commission:" + key))):
            await upsert_panel(channel, bot.store, key, embed("신청자 교체 · 이전 안내 중지",
                "기존 입금 내역은 자동 이전되지 않습니다. 담당 작가·운영진과 정산을 확인한 뒤 진행해 주세요."))


async def requester_policy(bot, guild, channel, ticket, actor_id, target, old, approved):
    """Build one channel edit. Never remove an unreviewed grant."""
    if ticket["_visibility"] != approved:
        raise UserError("열람 권한이 바뀌었습니다. /신청자교체로 다시 확인해 주세요.")
    policy = {m: ow for m, ow in channel.overwrites.items() if m.id not in (old, target.id)}
    if approved:
        if actor_id != (await bot.fetch_guild(guild.id)).owner_id:
            raise UserError("추가 열람 권한 정리는 현재 서버 소유자만 확정할 수 있습니다.")
        policy.setdefault(guild.default_role, discord.PermissionOverwrite()).view_channel = False
        for member, overwrite in policy.items():
            if member.id in approved and member.id != guild.id:
                overwrite.view_channel = None
        # Public legacy tickets may depend on inherited access. Keep the
        # assigned artist, staff and bot able to see the now-private channel.
        roles = await roles_for(guild, bot.store, keys=("staff", "admin"))
        keep = [guild.me, *roles.values()]
        if ticket["assigned_id"]:
            keep.append(discord.Object(id=ticket["assigned_id"], type=discord.User))
        for participant in keep:
            existing = next((m for m in policy if m.id == participant.id), participant)
            policy.setdefault(existing, discord.PermissionOverwrite()).view_channel = True
    policy[target] = access()
    return policy


async def replace_requester(bot, guild, channel_id, actor_id, target_id, expected, approved):
    async with bot.mutation_lock:
        ticket, channel, pending, target = await context(bot, guild, channel_id, actor_id, target_id)
        if snapshot(ticket) != expected:
            raise UserError("신청자 또는 진행 상태가 변경됐습니다. 다시 확인해 주세요.")
        tid = ticket["id"]
        key = PREFIX + str(tid)
        old = pending["previous"] if pending else ticket["owner_id"]
        policy = await requester_policy(bot, guild, channel, ticket, actor_id, target, old, approved)
        if not pending:
            await bot.store.set(guild.id, key, {"previous": old, "target": target.id})
        # Keep both applicants reserved until the channel, database and panels agree.
        try:
            if ticket["owner_id"] != target.id:
                await retire_payment(bot, channel, ticket)
            # Also reconcile the channel on retries after a successful DB write.
            if (ticket["owner_id"] != target.id or approved or channel.overwrites_for(target).view_channel is not True
                    or any(member.id == old for member in channel.overwrites)):
                edits = {}
                if channel.topic == f"DDH ticket:{tid} owner:{old} kind:commission":
                    edits["topic"] = f"DDH ticket:{tid} owner:{target.id} kind:commission"
                await channel.edit(overwrites=policy, **edits, reason=f"DDH 의뢰 #{tid} 신청자 교체 · {actor_id}")
                channel = await guild.fetch_channel(channel_id)
            updated = dict(ticket, owner_id=target.id)
            await ensure_private(bot, guild, channel, updated)
            if channel.overwrites_for(target).view_channel is not True:
                raise UserError("새 신청자의 채널 접근 권한을 확인해 주세요.")
            if ticket["owner_id"] != target.id:
                await bot.store.replace_requester(guild.id, ticket, target.id)
                ticket["owner_id"] = target.id
            await bot.tickets.publish_ticket(guild, channel, ticket)
            await bot.tickets.audit(guild, f"**신청자 교체 · #{tid}**\n<@{old}> → <@{target.id}> · 처리자 <@{actor_id}> · {channel.mention}",
                                    key=f"requester:{tid}:{ticket['updated_at']}:{target.id}")
            await bot.store.set(guild.id, key, None)
        except (discord.HTTPException, UserError) as error:
            raise UserError(f"교체가 중단됐습니다. 권한을 확인하고 /신청자교체 대상 <@{target.id}>으로 재시도해 주세요.") from error
        if ticket["stage"] == "delivered":
            from ddh.reviews import request_review
            await request_review(bot, guild, channel, ticket)
            return (f"의뢰 #{tid} · 신청자를 <@{target.id}>로 정정했습니다. 납품 완료 상태를 유지합니다. "
                    "정정된 신청자가 이 티켓에서 `/ddh review`로 작성할 수 있습니다.")
        return f"의뢰 #{tid} 신청자 교체 완료 · <@{old}> → <@{target.id}> · {STAGES[ticket['stage']]} 유지"


class ConfirmRequester(GuardedView):
    def __init__(self, bot, actor_id, ticket, target, pending):
        super().__init__(bot, timeout=180)
        self.actor_id = actor_id
        self.target_id = target.id
        self.expected = snapshot(ticket)
        old = pending["previous"] if pending else ticket["owner_id"]
        self.prompt = (f"**의뢰 #{ticket['id']} · {STAGES[ticket['stage']]}**\n"
                       f"기존 신청자 <@{old}> (`{old}`) → 새 신청자 <@{target.id}> (`{target.id}`)\n\n"
                       "새 신청자가 **이전 대화·신청서·첨부 파일**을 읽고 납품 후 후기를 작성할 수 있습니다. "
                       "공유 동의와 개인정보를 확인한 뒤 확정하세요. 이전 신청자의 개별 접근은 제거되지만 운영진 권한은 별개입니다.\n"
                       "작가와 작업 단계는 유지합니다. 봇의 이전 견적·계좌 안내를 중지하며 입금 내역은 자동 이전되지 않습니다.")
        if ticket["stage"] == "delivered":
            self.confirm.label = "납품 후 신청자 정정 확정"
            self.prompt = ("**납품 완료 · 후기 작성자 정정**\n실제 의뢰인인지 확인하세요. "
                           "기존 신청자의 후기 작성 권한이 사라지고 새 신청자에게 후기 버튼을 보냅니다.\n\n" + self.prompt)
        self.changes = dict(ticket["_visibility"])
        if self.changes:
            targets = ", ".join(self.changes.values())
            if len(targets) > 1250:
                raise UserError("추가 열람 대상이 많습니다. 이 티켓의 채널 권한을 먼저 점검해 주세요.")
            self.prompt = (f"⚠️ **소유자 확인 · 이 티켓의 열람 권한 정리**\n대상 · {targets}\n"
                           "@everyone 보기를 차단하고 위 추가 대상의 직접 보기 허용을 해제합니다. "
                           "운영진·봇·담당 작가와 새 신청자는 볼 수 있습니다. "
                           "계속 열람해야 하는 대상이 있다면 확정하지 마세요.\n\n" + self.prompt)
            self.confirm.label = "비공개 정리 후 신청자 교체"
        elif pending:
            self.confirm.label = "중단된 교체 마무리"

    @discord.ui.button(label="신청자 교체 확정", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if interaction.user.id != self.actor_id or interaction.channel_id != self.expected[1]:
            raise UserError("요청한 운영진이 해당 티켓에서만 확정할 수 있습니다.")
        await interaction.response.defer()
        result = await replace_requester(self.bot, interaction.guild, interaction.channel_id,
                                         self.actor_id, self.target_id, self.expected, self.changes)
        await interaction.edit_original_response(content=result, view=None, allowed_mentions=discord.AllowedMentions.none())
        self.stop()


class PickRequester(GuardedView):
    def __init__(self, bot, actor_id, ticket):
        super().__init__(bot, timeout=180)
        self.actor_id = actor_id
        self.expected = snapshot(ticket)

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="새 신청자 검색", min_values=1, max_values=1)
    async def pick(self, interaction, select):
        if interaction.user.id != self.actor_id or interaction.channel_id != self.expected[1]:
            raise UserError("원래 티켓에서 다시 시작해 주세요.")
        await interaction.response.defer()
        ticket, _, pending, target = await context(self.bot, interaction.guild, interaction.channel_id,
                                                    self.actor_id, select.values[0].id)
        if self.expected != snapshot(ticket):
            raise UserError("티켓이 변경됐습니다. 다시 확인해 주세요.")
        view = ConfirmRequester(self.bot, self.actor_id, ticket, target, pending)
        await interaction.edit_original_response(content=view.prompt, view=view, allowed_mentions=discord.AllowedMentions.none())
        self.stop()


async def open_requester(bot, interaction, member=None):
    await interaction.response.defer(ephemeral=True, thinking=True)
    uid = interaction.user.id
    ticket, _, pending, target = await context(bot, interaction.guild, interaction.channel_id,
                                               uid, member.id if member else None)
    if target:
        view = ConfirmRequester(bot, uid, ticket, target, pending)
        message = view.prompt
    else:
        view = PickRequester(bot, uid, ticket)
        message = (f"중단된 교체 대상 <@{pending['target']}>을 선택해 주세요." if pending else
                   f"의뢰 #{ticket['id']} · 현재 신청자 <@{ticket['owner_id']}>를 대신할 멤버를 선택하세요.")
    await interaction.followup.send(message, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@app_commands.command(name="신청자교체", description="운영진 신청자 교체 · 납품 후에는 후기 제출 전 서버 소유자만 정정")
@app_commands.guild_only()
@app_commands.describe(대상="새 신청자 (생략하면 멤버 검색)")
async def requester_command(interaction: discord.Interaction, 대상: discord.Member | None = None):
    await open_requester(interaction.client, interaction, 대상)


async def upgrade_requester_buttons(bot, guild):
    """Once per installation, extend only recognized active status panels in place."""
    from ddh.commission_views import CommissionActions
    require_guild(guild, bot.settings)
    key = "migration:requester-button:v1"
    if await bot.store.get(guild.id, key):
        return
    async with bot.mutation_lock:
        controls = CommissionActions(bot)
        old_ids = {item.custom_id for item in controls.children} - {BUTTON}
        for ticket in await bot.store.tickets(guild.id, "open"):
            if not supported(ticket):
                continue
            marker = f"commission:{ticket['id']}"
            mid = await bot.store.get(guild.id, "message:" + marker)
            if not mid:
                continue
            try:
                channel = await guild.fetch_channel(ticket["channel_id"])
                await ensure_private(bot, guild, channel, ticket)
                msg = await channel.fetch_message(mid)
                if (msg.author.id != guild.me.id or len(msg.embeds) != 1
                        or msg.embeds[0].footer.text != f"DDH:{marker}:v1"):
                    continue
                ids = {getattr(item, "custom_id", None) for row in msg.components for item in row.children}
                if ids == old_ids:
                    await msg.edit(view=CommissionActions(bot), allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.NotFound, UserError):
                # Keep missing, manually changed or inaccessible panels untouched.
                continue
        await bot.store.set(guild.id, key, True)
