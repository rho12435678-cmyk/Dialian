"""Private field-specific commissions, owner-installed and staff-assigned."""
import json
import re

import discord

from ddh.blueprint import ALL_FIELDS, FIELDS, RETIRED_FIELDS, access, overwrites
from ddh.content import embed, upsert_panel
from ddh.operations import person, private_channel
from ddh.server import UserError, channel_for, is_staff, require_guild, roles_for

# Three short inputs per field; references may be attached after opening the ticket.
BRIEFS = {
    "gfx": ("장면·인물·분위기", "해상도·사용처·참고 이미지"),
    "animation": ("동작 목록·길이·루프 여부", "R6·R15·리그·참고 영상"),
    "modeling": ("모델 종류·용도·스타일", "폴리곤 수·텍스처·파일 형식·참고 자료"),
}
STAGES = {"received": "접수·담당자 대기", "assigned": "담당자 배정", "quoted": "견적 안내",
          "working": "제작 중", "revision": "검수·수정", "delivered": "납품·완료 확인"}


def form_labels(field):
    if not isinstance(field, str) or field not in FIELDS:
        raise UserError("지원하는 개발 분야를 선택해 주세요.")
    return ("프로젝트·의뢰 제목", *BRIEFS[field])


def validate_commission(fields):
    labels = form_labels(fields.get("_field"))
    if set(fields) - {"_field", "_developer", *labels} or not {"_field", *labels} <= set(fields) or any(not isinstance(fields[label], str) or not fields[label].strip() for label in labels[:-1]):
        raise UserError("의뢰 제목과 원하는 작업 내용을 작성해 주세요.")
    selected = fields.get("_developer")
    if selected is not None and (type(selected) is not int or selected <= 0):
        raise UserError("목록에서 담당 개발자를 선택해 주세요.")
    if any(len(str(value)) > 1000 for value in fields.values()):
        raise UserError("입력 내용이 너무 깁니다.")


def eligible_developer(member, roles, field=None):
    has_field = roles.get(f"field:{field}") in member.roles if field else (
        roles["developer"] in member.roles or any(roles[f"field:{key}"] in member.roles for key in ALL_FIELDS if f"field:{key}" in roles))
    return (not member.bot and not member.pending and not member.is_timed_out()
            and roles["member"] in member.roles and has_field)


async def available_developers(bot, guild, field, *, requester_id):
    require_guild(guild, bot.settings)
    form_labels(field)
    roles = await roles_for(guild, bot.store)
    if f"field:{field}" not in roles:
        raise UserError("분야 역할 연결을 확인 중이에요. 운영진에게 /ddh status 확인을 요청해 주세요.")
    # Member cache is intentionally disabled in this bot. Fetch the full REST
    # roster, including offline developers, rather than using Role.members.
    try:
        candidates = [member async for member in guild.fetch_members(limit=None)
                      if member.id != requester_id and eligible_developer(member, roles, field)]
    except discord.ClientException as error:
        raise UserError("개발자 목록 조회에 Server Members Intent가 필요합니다. 운영진에게 확인을 요청해 주세요.") from error
    except discord.HTTPException as error:
        raise UserError("개발자 목록을 불러오지 못했습니다. 잠시 후 분야를 다시 선택해 주세요.") from error
    return sorted(candidates, key=lambda member: (member.display_name.casefold(), member.id))


async def developer_member(bot, guild, user_id, field=None):
    require_guild(guild, bot.settings)
    try:
        member = await guild.fetch_member(user_id)
    except discord.NotFound as error:
        raise UserError("선택한 개발자가 서버에 없습니다. 분야와 개발자를 다시 선택해 주세요.") from error
    roles = await roles_for(guild, bot.store)
    # Archived field roles are optional for unrelated work. Only their tracked
    # identity can authorize an existing ticket or account.
    for key in RETIRED_FIELDS:
        if field is None or field == key:
            role = guild.get_role(await bot.store.get(guild.id, f"role:field:{key}", 0))
            if role and not role.is_default() and not role.managed:
                roles[f"field:{key}"] = role
    if field is not None and f"field:{field}" not in roles:
        raise UserError("기존 의뢰의 분야 역할 연결을 확인해 주세요.")
    if not eligible_developer(member, roles, field):
        raise UserError("인증을 완료한 해당 분야 개발자만 사용할 수 있습니다.")
    return member


async def manager(bot, guild, actor, ticket):
    actor = await guild.fetch_member(actor.id)
    if await is_staff(actor, bot.store):
        return actor
    if ticket["kind"] != "commission" or ticket.get("assigned_id") != actor.id:
        raise UserError("운영진 또는 이 의뢰의 담당 개발자만 처리할 수 있습니다.")
    return await developer_member(bot, guild, actor.id, json.loads(ticket["fields"])["_field"])


async def account_actor(bot, guild, actor, developer_id=None):
    require_guild(guild, bot.settings)
    actor = await guild.fetch_member(actor.id)
    target_id = actor.id if developer_id is None else developer_id
    if target_id != actor.id and not await is_staff(actor, bot.store):
        raise UserError("다른 개발자의 계좌는 운영진만 대신 관리할 수 있습니다.")
    return actor, target_id


async def save_account(bot, guild, actor, bank, account, holder, *, developer_id=None):
    actor, target_id = await account_actor(bot, guild, actor, developer_id)
    developer = await developer_member(bot, guild, target_id)
    bank, account, holder = bank.strip(), account.strip(), holder.strip()
    if not bank or not holder or max(len(bank), len(holder)) > 60 or not re.fullmatch(r"[0-9][0-9 -]{4,38}[0-9]", account):
        raise UserError("은행·예금주를 입력하고 계좌번호는 숫자·공백·하이픈으로 6~40자 입력해 주세요.")
    await bot.store.save_account(guild.id, target_id, bank, account, holder)
    await bot.operations.record(guild, f"**개발자 계좌 등록·변경**\n처리자: {person(actor)}\n계좌 대상: {person(developer)}\n계좌 내용은 비공개로 저장되었습니다.")


async def remove_account(bot, guild, actor, *, developer_id=None):
    actor, target_id = await account_actor(bot, guild, actor, developer_id)
    # A developer who lost their field role must still be able to erase their account.
    await bot.store.delete_account(guild.id, target_id)
    await bot.operations.record(guild, f"**개발자 계좌 삭제**\n처리자: {person(actor)}\n계좌 대상: <@{target_id}>")


async def send_account(bot, guild, channel, actor):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        ticket = await bot.tickets.current(guild, channel.id)
        if ticket['kind'] != 'commission' or not ticket.get('assigned_id'):
            raise UserError("담당 개발자가 배정된 작품 의뢰 티켓에서 실행해 주세요.")
        actor = await manager(bot, guild, actor, ticket)
        developer = await developer_member(bot, guild, ticket['assigned_id'], json.loads(ticket['fields'])['_field'])
        await ensure_private(bot, guild, channel, ticket)
        account = await bot.store.account(guild.id, developer.id)
        if not account:
            raise UserError("담당 개발자의 계좌가 없습니다. 개발자는 /ddh account, 운영진은 /ddh account developer:대상으로 등록해 주세요.")
        card = embed(f"의뢰 #{ticket['id']} · 담당 개발자 입금 계좌",
            f"**담당 개발자:** {person(developer)}\n**전송 요청자:** {person(actor)}\n\n"
            f"**은행:** {discord.utils.escape_markdown(account['bank'])}\n"
            f"**계좌번호:** {account['account']}\n**예금주:** {discord.utils.escape_markdown(account['holder'])}\n\n"
            "금액·작업 조건은 담당 개발자와 합의한 내용을 확인해 주세요. 입금 여부는 담당자가 직접 확인합니다.")
        await bot.store.set(guild.id, f"commission:payment:{ticket['id']}", True)
        await upsert_panel(channel, bot.store, f"payment:{ticket['id']}", card)
        await bot.operations.record(guild, f"**의뢰 계좌 안내 · #{ticket['id']}**\n처리자: {person(actor)}\n담당 개발자: {person(developer)}\n{channel.mention} · 계좌 내용은 비공개 티켓에만 표시")


async def ensure_private(bot, guild, channel, ticket, *, extra_ids=()):
    roles = await roles_for(guild, bot.store)
    permitted = {roles['staff'].id, roles['admin'].id, guild.me.id, ticket['owner_id'], ticket.get('assigned_id'), *extra_ids}
    if not private_channel(channel, guild, permitted):
        raise UserError("티켓이 외부에 공개될 수 있어 중단했습니다. 운영진이 비공개 권한을 확인해 주세요.")
    return roles


def transfer_snapshot(ticket):
    return (ticket['id'], ticket['assigned_id'], ticket['stage'], ticket['updated_at'])


def check_transfer(ticket):
    if ticket['kind'] != 'commission' or not ticket.get('assigned_id'):
        raise UserError("담당자가 있는 의뢰에서만 교체할 수 있습니다. 최초 배정은 /ddh assign을 사용하세요.")
    if ticket['stage'] not in ('assigned', 'quoted', 'working', 'revision'):
        raise UserError("납품 전 진행 중인 의뢰만 교체할 수 있습니다.")


async def transfer_context(bot, guild, channel, actor):
    require_guild(guild, bot.settings)
    actor = await guild.fetch_member(actor.id)
    if not await is_staff(actor, bot.store):
        raise UserError("운영진만 담당자를 교체할 수 있습니다.")
    ticket = await bot.tickets.current(guild, channel.id)
    check_transfer(ticket)
    # Interaction payloads can lack overwrites. Read the actual channel and
    # defer the decision until the incoming artist has been identified.
    fresh = await guild.fetch_channel(channel.id)
    ticket["_visibility"] = await visibility_plan(bot, guild, fresh, ticket)
    return ticket


async def visibility_plan(bot, guild, channel, ticket):
    if not isinstance(channel, discord.TextChannel) or channel.id != ticket['channel_id'] or channel.guild.id != guild.id:
        raise UserError("원래 의뢰 티켓에서 실행해 주세요.")
    roles = await roles_for(guild, bot.store)
    trusted = {roles["staff"].id, roles["admin"].id, guild.me.id, ticket["owner_id"], ticket["assigned_id"]}
    changes = {}
    if channel.overwrites_for(guild.default_role).view_channel is not False:
        changes[guild.id] = "@everyone"
    for target, rule in channel.overwrites.items():
        if rule.view_channel is True and target.id not in trusted and target.id != guild.id:
            changes[target.id] = f"<@&{target.id}>" if isinstance(target, discord.Role) else f"<@{target.id}>"
    return changes


async def repair_visibility(bot, guild, channel, ticket, actor, developer, approved):
    changes = await visibility_plan(bot, guild, channel, ticket)
    changes.pop(developer.id, None)
    if changes != approved:
        raise UserError("티켓 열람 권한이 바뀌었습니다. /ddh reassign으로 다시 확인해 주세요.")
    if not changes:
        return channel
    if actor.id != (await bot.fetch_guild(guild.id)).owner_id:
        raise UserError("추가 열람 권한 정리는 서버 소유자만 확정할 수 있습니다.")
    policy = channel.overwrites
    policy.setdefault(guild.default_role, discord.PermissionOverwrite()).view_channel = False
    for target, rule in policy.items():
        if target.id in changes and target.id != guild.id:
            rule.view_channel = None
    # If a ticket inherited public permissions, keep its participants able to see it.
    roles = await roles_for(guild, bot.store, keys=("staff", "admin"))
    for target in (guild.me, *roles.values(), discord.Object(id=ticket["owner_id"], type=discord.User)):
        existing = next((k for k in policy if k.id == target.id), target)
        policy.setdefault(existing, discord.PermissionOverwrite()).view_channel = True
    await channel.edit(overwrites=policy, reason=f"DDH 소유자 확인 · 의뢰 #{ticket['id']} 열람 범위 정리")
    return await guild.fetch_channel(channel.id)


async def assign(bot, guild, channel, actor, developer, *, expected=None, initial_only=False, approved=None):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        actor = await guild.fetch_member(actor.id)
        if not await is_staff(actor, bot.store):
            raise UserError("운영진만 담당 개발자를 배정할 수 있습니다.")
        ticket = await bot.tickets.current(guild, channel.id, repairing=True)
        if ticket['kind'] != 'commission':
            raise UserError("작품 의뢰 티켓 안에서 실행해 주세요.")
        key = f"commission:assignment:{ticket['id']}"
        pending = await bot.store.get(guild.id, key)
        if pending and pending['target'] != developer.id:
            raise UserError(f"이전 작업을 먼저 마쳐 주세요. /ddh assign 대상 ID {pending['target']}")
        previous = pending['previous'] if pending else ticket.get('assigned_id')
        changed = previous != developer.id
        transfer = changed and previous is not None
        if expected is not None:
            check_transfer(ticket)
            if pending or transfer_snapshot(ticket) != expected or not transfer:
                raise UserError("담당자 또는 단계가 변경됐습니다. 다시 확인해 주세요.")
        if initial_only and previous and not pending:
            raise UserError("이미 배정된 의뢰입니다. 교체는 /ddh reassign 또는 담당자 교체 버튼을 사용하세요.")
        if transfer and not pending:
            check_transfer(ticket)
            review = await bot.store.commission_review(guild.id, ticket['id'])
            if review and review["rating"] is not None:
                raise UserError("이미 후기가 작성된 의뢰는 담당자를 변경할 수 없습니다.")
        field = json.loads(ticket['fields'])['_field']
        developer = await developer_member(bot, guild, developer.id, field)
        if developer.id == ticket['owner_id']:
            raise UserError("신청자 본인을 담당 개발자로 배정할 수 없습니다.")
        channel = await guild.fetch_channel(channel.id)
        if expected is not None and approved is not None:
            channel = await repair_visibility(bot, guild, channel, ticket, actor, developer, approved)
        await ensure_private(bot, guild, channel, ticket, extra_ids=(previous, developer.id))
        stage = ticket['stage']
        if changed and stage not in ('working', 'revision'):
            stage = 'assigned'
        # Preserve the requester, staff, bot and unrelated manual overwrites.
        policy = {target: ow for target, ow in channel.overwrites.items()
                  if target.id not in (previous, developer.id)}
        policy[developer] = access()
        if transfer:
            notice = embed('담당자 변경 안내', '이전 견적·계좌 안내를 중지했습니다. 이미 입금했다면 추가 송금 전에 운영진과 확인해 주세요.')
            for part in ('quote', 'payment'):
                panel = f"{part}:{ticket['id']}"
                if (await bot.store.get(guild.id, 'message:' + panel)
                        or (part == 'payment' and await bot.store.get(guild.id, 'commission:' + panel))
                        or (part == 'quote' and ticket['stage'] == 'quoted')):
                    await upsert_panel(channel, bot.store, panel, notice)
        await bot.store.set(guild.id, key, {'previous': previous, 'target': developer.id})
        await bot.store.update_ticket(ticket['id'], guild.id, assigned_id=developer.id, stage=stage)
        updated = await channel.edit(overwrites=policy, reason=f"DDH 의뢰 #{ticket['id']} 담당자 배정")
        ticket.update(assigned_id=developer.id, stage=stage)
        await status_panel(bot, guild, updated or channel, ticket)
        await bot.store.set(guild.id, key, None)
        action = f"교체 · <@{previous}> →" if transfer else "배정 ·"
        await bot.operations.record(guild, f"**의뢰 담당자 배정 · #{ticket['id']}**\n운영진: {person(actor)}\n담당 개발자 {action} {person(developer)}\n분야: {ALL_FIELDS[field]} · {channel.mention}")
        if transfer:
            try:
                await channel.send(
                    content=f"<@{developer.id}>",
                    embed=embed("🔄 담당자 교체", f"<@{previous}> → <@{developer.id}> · {STAGES[stage]}\n"
                                "기존 대화와 파일은 유지됩니다. 새 담당자와 남은 작업·납기·정산을 확인해 주세요. 이미 입금했다면 중복 송금하지 마세요."),
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[developer]))
            except discord.HTTPException:
                return "교체 완료 · 티켓에 변경 알림을 보내지 못했습니다. 새 담당자에게 알려 주세요."
        return f"담당자 {'교체' if transfer else '배정'} 완료 · <@{developer.id}> · {STAGES[stage]}"


async def status_panel(bot, guild, channel, ticket):
    from ddh.commission_views import CommissionActions
    field = json.loads(ticket['fields'])['_field']
    assignee = f"<@{ticket['assigned_id']}>" if ticket.get('assigned_id') else '운영진 배정 대기'
    review_hint = ("**신청자** 완료 후 `/ddh review`로 후기 작성" if field in FIELDS
                   else "이전 분야 의뢰의 납품과 상담은 계속할 수 있습니다. 신규 후기는 종료됐습니다.")
    card = embed(f"{ALL_FIELDS[field]} 의뢰 #{ticket['id']} · 진행 현황",
        f"**담당 개발자:** {assignee}\n**상태:** {STAGES.get(ticket.get('stage'), STAGES['received'])}\n\n"
        "**담당자·운영진** 계좌 전송 `/ddh account-send` · 납품 완료 `/ddh complete`\n"
        f"{review_hint}\n"
        "금액·일정은 여기서 협의해 주세요. 명령어 모음 `/명령어` · `/ddh close` 즉시 채널 삭제")
    assigned_id = ticket.get("assigned_id")
    await upsert_panel(channel, bot.store, f"commission:{ticket['id']}", card, view=CommissionActions(bot),
                       content=f"<@{assigned_id}> · 신청서를 확인하고 손님과 상담을 진행해 주세요." if assigned_id else "담당자 배정 대기",
                       allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                           users=[discord.Object(id=assigned_id)] if assigned_id else False))


async def quote(bot, guild, channel, actor, amount, terms):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        ticket = await bot.tickets.current(guild, channel.id)
        if ticket['kind'] != 'commission' or ticket.get('assigned_id') != actor.id:
            raise UserError("배정된 담당 개발자만 본인의 견적·계좌를 안내할 수 있습니다.")
        actor = await developer_member(bot, guild, actor.id, json.loads(ticket['fields'])['_field'])
        await ensure_private(bot, guild, channel, ticket)
        account = await bot.store.account(guild.id, actor.id)
        if not account:
            raise UserError("먼저 `/ddh account`로 본인 계좌를 등록해 주세요.")
        digits = amount.replace(',', '').strip()
        if not digits.isascii() or not digits.isdecimal() or not 1 <= int(digits) <= 100_000_000 or not terms.strip() or len(terms) > 1000:
            raise UserError("금액은 원 단위 숫자로 입력하고 작업 범위·납기·수정 조건을 작성해 주세요.")
        card = embed(f"의뢰 #{ticket['id']} · 견적 및 입금 안내",
                     f"**담당자:** {person(actor)}\n**금액:** {int(digits):,}원\n\n"
                     f"**은행:** {discord.utils.escape_markdown(account['bank'])}\n"
                     f"**계좌번호:** {account['account']}\n**예금주:** {discord.utils.escape_markdown(account['holder'])}\n\n"
                     f"**협의 조건**\n{terms.strip()}\n\n입금 전 담당자·금액·조건을 확인해 주세요. 이 안내는 입금 완료 확인이 아닙니다.")
        # A repeat click updates the same private quote instead of duplicating
        # payment instructions. Account data never goes into operational logs.
        await upsert_panel(channel, bot.store, f"quote:{ticket['id']}", card)
        if ticket["stage"] not in ("working", "revision"):
            await bot.store.update_ticket(ticket['id'], guild.id, stage='quoted')
            ticket['stage'] = 'quoted'
        await status_panel(bot, guild, channel, ticket)
        await bot.operations.record(guild, f"**의뢰 견적 안내 · #{ticket['id']}**\n담당자: {person(actor)}\n{channel.mention} · 금액·계좌·협의 조건은 티켓 내부에서 확인")


async def progress(bot, guild, channel, actor, stage):
    require_guild(guild, bot.settings)
    async with bot.mutation_lock:
        ticket = await bot.tickets.current(guild, channel.id)
        if ticket['kind'] != 'commission' or not ticket.get('assigned_id') or stage not in ('working', 'revision', 'delivered'):
            raise UserError("담당자 배정 후 제작·검수·납품 상태를 선택해 주세요.")
        actor = await manager(bot, guild, actor, ticket)
        await ensure_private(bot, guild, channel, ticket)
        previous = STAGES[ticket['stage']]
        await bot.store.update_ticket(ticket['id'], guild.id, stage=stage)
        ticket['stage'] = stage
        if stage == 'delivered':
            from ddh.reviews import request_review
            await request_review(bot, guild, channel, ticket)
        await status_panel(bot, guild, channel, ticket)
        await bot.operations.record(guild, f"**의뢰 진행 변경 · #{ticket['id']}**\n처리자: {person(actor)}\n{previous} → {STAGES[stage]}\n{channel.mention}")
        return json.loads(ticket["fields"])["_field"] in FIELDS


async def install(bot, guild):
    """Only the explicit owner command installs the panel and archives forum."""
    from ddh.content import publish_support
    from ddh.commission_hub import configure_hub
    require_guild(guild, bot.settings)
    roles = await roles_for(guild, bot.store)
    await channel_for(guild, bot.store, 'support_panel')
    old_id = await bot.store.get(guild.id, 'channel:commissions')
    old = guild.get_channel(old_id) if old_id else None
    if old:
        if not isinstance(old, discord.ForumChannel):
            raise UserError("기존 의뢰 포럼 연결이 달라졌습니다. 소유자가 채널 연결을 확인해 주세요.")
    hub = await configure_hub(bot, guild, roles)
    if old:
        policy = overwrites(guild, roles, 'readonly')
        policy[guild.default_role].view_channel = False
        policy[roles['member']] = access(write=False)
        await old.edit(name=old.name if old.name.startswith('보관-') else ('보관-' + old.name)[:100],
                       topic=f"기존 의뢰 기록 보관 · 새 의뢰는 {hub.mention}의 작품 의뢰 시작 버튼을 이용하세요.",
                       overwrites=policy, reason='DDH 소유자 요청: 의뢰 티켓으로 전환')
    await publish_support(bot, guild)
    await bot.store.set(guild.id, 'commissions:enabled', True)
    return f"{hub.mention}에 신청 방법·가격·진행 안내와 의뢰 버튼을 모았습니다. 진행 중 의뢰도 전용 카테고리로 이동했고, 문의 채널은 일반 문의만 받습니다."
