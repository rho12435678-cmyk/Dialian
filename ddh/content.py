"""Community copy and durable, restart-safe panels."""
import discord

from ddh.blueprint import CHANNELS, DESCRIPTION
from ddh.verification import account_wait
from ddh.showcase import CHANNEL as SHOWCASE_CHANNEL, add_link
from ddh.server import UserError, channel_for

ORANGE = 0xF39C12


def embed(title, description):
    return discord.Embed(title=title, description=description, colour=ORANGE)


async def upsert_panel(channel, store, key, card, *, view=None, content=None, allowed_mentions=None):
    marker = f"DDH:{key}:v1"
    card.set_footer(text=marker)
    saved = await store.get(channel.guild.id, f"message:{key}")

    def matches(candidate, *, by_id=False):
        if candidate.author.id != channel.guild.me.id:
            return False
        if key == "guide":
            return len(candidate.embeds) == 1 and candidate.embeds[0].footer.text == marker
        return by_id or any(e.footer.text == marker for e in candidate.embeds)

    message = None
    if saved:
        try:
            candidate = await channel.fetch_message(saved)
            if matches(candidate, by_id=True):
                message = candidate
        except discord.NotFound:
            pass
    if message is None:
        async for candidate in channel.history(limit=100):
            if matches(candidate):
                message = candidate
                break
    extra = {"content": content} if content is not None else {}
    if message:
        await message.edit(embed=card, view=view, allowed_mentions=discord.AllowedMentions.none(), **extra)
    else:
        message = await channel.send(embed=card, view=view, allowed_mentions=allowed_mentions or discord.AllowedMentions.none(), **extra)
    await store.set(channel.guild.id, f"message:{key}", message.id)
    return message


async def retire_update_alerts_panel(bot, guild):
    """Remove only Dialian's old opt-in/out panel; preserve actual releases.

    Both the saved message ID and the footer marker are checked. A durable
    flag makes repeated maintenance checks no-ops after successful cleanup.
    """
    if await bot.store.get(guild.id, "updates:panel_retired", False):
        return False
    channel = await channel_for(guild, bot.store, "updates")
    marker = "DDH:update-alerts:v1"
    saved = await bot.store.get(guild.id, "message:update-alerts")
    messages = {}

    if saved:
        try:
            item = await channel.fetch_message(saved)
            if item.author.id == guild.me.id and any(
                embed.footer.text == marker for embed in item.embeds
            ):
                messages[item.id] = item
        except discord.NotFound:
            pass

    async for item in channel.history(limit=200):
        if item.author.id == guild.me.id and any(
            embed.footer.text == marker for embed in item.embeds
        ):
            messages[item.id] = item

    for item in messages.values():
        await item.delete()
    await bot.store.set(guild.id, "message:update-alerts", None)
    await bot.store.set(guild.id, "updates:panel_retired", True)
    return bool(messages)


PANELS_VERSION = "2026-11-commission-tickets-v3"
GUIDE_VERSION = "2026-12-studio-guide-v5"
START_HERE = "🎬 첫 작업을 올려 보세요"
GUIDE_INTRO = "Roblox **GFX · 애니메이션 · 모델링**을 함께 배워요."


async def guide_link(guild, store, key):
    """Prefer the connected channel even when its owner has renamed it."""
    try:
        return (await channel_for(guild, store, key)).mention
    except UserError:
        label = "인증" if key == "verification" else next(c.name.split("-")[0] for c in CHANNELS if c.key == key)
        return f"**{label}**"


async def guide(guild, store):
    """One mobile-friendly route for each reason to visit DDH."""
    async def link(key):
        return await guide_link(guild, store, key)

    card = discord.Embed(
        title="🧭 DDH 시작 가이드",
        description=GUIDE_INTRO,
        colour=0x5865F2,
    )
    card.add_field(name="👋 처음 오셨나요?", inline=False, value=(
        f"{await link('verification')}에서 인증 → {await link('rules')} 확인\n"
        f"{await link('general')}에서 편하게 인사해요."))
    card.add_field(name=START_HERE, inline=False, value=(
        f"사진 한 장이나 3초 영상 → {await link('pictures')}\n"
        f"막힌 부분은 {await link('questions')}에 물어보세요."))
    card.add_field(name="🤝 협업과 커미션", inline=False, value=(
        f"구인·구직 → {await link('hiring')}\n"
        f"포트폴리오 보기 → {await link('portfolio')}\n"
        f"제작 의뢰 → {await link('commission_panel')}\n"
        "비공개 티켓에서 가격·마감일·수정 범위를 정해요."))
    card.add_field(name="🎫 개발자 지원 · 문의 · 신고", inline=False, value=(
        f"{await link('support_panel')}에서 접수하세요.\n"
        "계좌와 인증 코드는 공개하지 마세요."))
    add_link(card, guild.get_channel(await store.get(guild.id, SHOWCASE_CHANNEL, 0)))
    return card


def add_starter(card):
    """Keep the one-off studio upgrade for older guide messages concise."""
    if not any(f.name == START_HERE for f in card.fields):
        card.insert_field_at(0, name=START_HERE, inline=False,
                             value="작업 화면 한 장이나 3초 영상에 궁금한 점을 하나 적어 보세요.")
    return card


async def publish_guide(bot, guild):
    """Create or edit one guide embed; never spam duplicate guide messages."""
    channel = await channel_for(guild, bot.store, "guide")
    message = await upsert_panel(
        channel, bot.store, "guide", await guide(guild, bot.store),
    )
    await bot.store.set(guild.id, "guide:version", GUIDE_VERSION)
    return message


def _panel_has_required_buttons(message, key):
    """Check actual Discord component IDs, not just an embed's footer marker."""
    expected = {
        "verification": {"ddh:rules:v1"},
        "support": {
            "ddh:partner:v1", "ddh:feedback:v1",
            "ddh:developer:v1", "ddh:report:v1",
        },
    }.get(key, set())
    if not expected:
        return True
    # Fake messages in integration tests keep the edited view; real REST
    # messages expose ActionRows in message.components.
    rows = getattr(message, "components", None)
    components = []
    if rows is not None:
        for row in rows:
            components.extend(getattr(row, "children", ()))
    else:
        view = getattr(message, "view", None)
        components.extend(getattr(view, "children", ()) if view else ())
    present = {
        getattr(item, "custom_id", None)
        for item in components if not getattr(item, "disabled", False)
    }
    return expected <= present


async def repair_legacy_verification_panels(bot, guild):
    """Reconnect old DDH:verification:v1 buttons to the current persistent view.

    Some DDH installations have a separate older #인증 channel/panel. Its
    message predates the managed rules/guide panels and used a different
    custom_id, so simply repairing the modern buttons cannot fix it.
    Only edit Dialian-authored messages with the exact old footer marker.
    """
    if not await bot.store.get(guild.id, "setup_complete", False):
        return False

    from ddh.views import RulesView

    marker = "DDH:verification:v1"
    saved_id = await bot.store.get(guild.id, "message:verification")
    from ddh.visibility import find_verification_channel
    try:
        channels = [await find_verification_channel(guild, bot.store)]
    except UserError:
        return False
    changed = False
    for channel in channels:
        messages = []
        if saved_id:
            try:
                messages.append(await channel.fetch_message(saved_id))
            except discord.NotFound:
                pass
            except discord.Forbidden:
                continue

        seen = {message.id for message in messages}
        try:
            async for message in channel.history(limit=200):
                if message.id not in seen:
                    messages.append(message)
                    seen.add(message.id)
        except discord.Forbidden:
            continue

        for message in messages:
            if message.author.id != guild.me.id or not any(
                embed.footer.text == marker for embed in message.embeds
            ):
                continue
            if not _panel_has_required_buttons(message, "verification"):
                await message.edit(
                    embed=message.embeds[0],
                    view=RulesView(bot),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                changed = True
            await bot.store.set(guild.id, "message:verification", message.id)
    return changed


async def repair_missing_panels(bot, guild):
    """Self-heal missing public guides/forms, without changing server layout.

    Stable message IDs are checked first; the complete set is only refreshed if
    a panel was deleted. No role/channels are created and no users are pinged.
    """
    if not await bot.store.get(guild.id, "setup_complete", False):
        return False
    repaired_legacy = await repair_legacy_verification_panels(bot, guild)
    if await bot.store.get(guild.id, "panels:version") != PANELS_VERSION:
        async with bot.mutation_lock:
            await publish_panels(bot, guild)
        return True
    for key, channel_key in (
        ("rules", "rules"),
        ("guide", "guide"),
        ("support", "support_panel"),
    ):
        channel = await channel_for(guild, bot.store, channel_key)
        saved = await bot.store.get(guild.id, f"message:{key}")
        if saved:
            try:
                message = await channel.fetch_message(saved)
                if (message.author.id == guild.me.id
                        and any(e.footer.text == f"DDH:{key}:v1" for e in message.embeds)
                        and _panel_has_required_buttons(message, key)):
                    continue
            except discord.NotFound:
                pass
        async with bot.mutation_lock:
            await publish_panels(bot, guild)
        return True
    return repaired_legacy


async def publish_panels(bot, guild):
    _, wait_label = await account_wait(bot, guild)
    rules = embed("DDH에 오신 것을 환영합니다",
                  "**1. 서로 존중하기** — 괴롭힘·혐오·도배·타 서버 초대 광고를 금지합니다.\n"
                  "**2. 본인 작품만 게시하기** — 도용·사칭을 금지하며 공동작업은 본인의 담당 부분을 밝혀 주세요.\n"
                  "**3. 구인 내용을 명확히 쓰기** — 업무·보상·일정·연락 방법을 기재하고 무급/수익배분이면 표시하세요.\n"
                  "**4. 개인정보 보호하기** — 비밀번호·인증코드·쿠키·토큰·계좌 정보는 공개 채널에 올리지 마세요.\n"
                  "**5. 거래는 당사자끼리 협의하기** — DDH는 외주 제작팀이나 결제 중개 서비스가 아닙니다. "
                  "개발자 역할은 거래 이행이나 실력을 보증하지 않습니다.\n"
                  "**6. 문제가 생기면 신고하기** — 사기·도용·규칙 위반은 거래·도용 신고 버튼으로 비공개로 알려 주세요.\n\n"
                  "멤버 인증은 **인증 채널**에서만 진행합니다. "
                  f"계정 생성 후 {wait_label} 이상인 계정은 조건 확인 후 "
                  "멤버 역할을 받습니다. 인증이 거절되면 표시되는 이유를 확인해 주세요.")
    await upsert_panel(await channel_for(guild, bot.store, "rules"), bot.store, "rules", rules)
    await publish_guide(bot, guild)
    await publish_support(bot, guild)
    from ddh.commission_hub import publish_commission_hub
    await publish_commission_hub(bot, guild)
    await bot.store.set(guild.id, "panels:version", PANELS_VERSION)
    # The old alert opt-in panel is retired. Release posts are automatic.
    await retire_update_alerts_panel(bot, guild)
    # Hiring and portfolio channels are Forums; commissions use private tickets.
    # Their channel descriptions act as posting guidelines. Forum channels do
    # not support sending a standalone text message as an onboarding panel.


async def configure_verification_entry(bot, guild, verification):
    """Explicit owner request only: remove auth controls, keeping all message text."""
    from ddh.views import RulesView

    for key in ("rules", "guide"):
        channel = await channel_for(guild, bot.store, key)
        async for message in channel.history(limit=None):
            if message.author.id != guild.me.id:
                continue
            view = discord.ui.View.from_message(message, timeout=None)
            removed = False
            for item in list(view.children):
                custom_id = getattr(item, "custom_id", "") or ""
                if custom_id == "ddh:rules:v1" or custom_id.startswith("ddh:verification:"):
                    view.remove_item(item)
                    removed = True
            if removed:
                await message.edit(view=view if view.children else None)

    _, wait_label = await account_wait(bot, guild)
    await upsert_panel(
        verification, bot.store, "verification",
        embed("DDH 멤버 인증", f"{DESCRIPTION}\n\n"
              "**규칙에 동의하면 아래 인증 버튼을 한 번 눌러 주세요.**\n"
              "• 서로 존중하고 괴롭힘·도배·무단 광고를 하지 마세요.\n"
              "• 본인 작품만 게시하고 도용·사칭을 하지 마세요.\n"
              "• 개인정보를 보호하고 거래 조건은 당사자끼리 확인하세요.\n\n"
              "인증 후 멤버 역할이 지급되고 "
              "규칙·가이드와 활동 채널이 열립니다.\n"
              f"계정 생성 후 {wait_label} 이상이어야 하며, "
              "Discord 기본 규칙 동의가 필요한 경우 먼저 완료해 주세요."),
        view=RulesView(bot),
    )


async def publish_support(bot, guild):
    from ddh.views import SupportView
    hub_id = await bot.store.get(guild.id, "channel:commission_panel")
    hub = guild.get_channel(hub_id) if hub_id else None
    commission_hint = f"**작품 제작 의뢰**는 {hub.mention}에서 신청 방법·가격 안내를 확인하고 접수하세요.\n\n" if hub else ""
    card = embed("DDH 문의·신청",
        commission_hint
        + "**개발자 신청** — GFX·애니메이션·모델링 중 지원할 분야를 모두 선택한 후 작업물을 티켓에 첨부할 수 있습니다.\n"
        "**파트너 문의 / 서버 피드백 / 거래·도용 신고**는 아래에서 접수하세요.\n\n"
        "일반 문의는 신청자·운영진만 열람합니다. 일반 신청자는 직접 종료할 수 없으며 운영진이 종료합니다.\n"
        "문의 종료 시 채널이 삭제되고 신청·처리 기록은 내부 DB에 남습니다.")
    await upsert_panel(await channel_for(guild, bot.store, "support_panel"), bot.store, "support", card, view=SupportView(bot))
