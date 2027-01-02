"""Small commission menu and a separate management group."""
import discord
from discord import app_commands

from ddh.server import is_staff, require_guild

PUBLIC = {"contest", "status", "assign", "reassign", "account", "account-remove", "account-send",
          "review", "review-request", "complete", "close"}


def split_commands(group):
    management = app_commands.Group(
        name="운영", description="DDH 소유자 설정 및 운영 점검", guild_only=True,
        default_permissions=discord.Permissions(manage_guild=True),
    )
    for command in list(group.commands):
        if command.name not in PUBLIC:
            group.remove_command(command.name)
            management.add_command(command)
    return group, management


def directory_embed(ids, *, owner=False, staff=False, creator=False):
    def command(name):
        ident = ids.get(name.split()[0])
        return f"</{name}:{ident}>" if ident else f"`/{name}`"

    def section(title, items):
        text = "\n".join(f"{command(name)}  {hint}" for name, hint in items)
        card.add_field(name=title, value=text, inline=False)

    card = discord.Embed(title="DDH  ·  명령어 안내", colour=0x7767E6,
        description="**GFX  /  ANIMATION  /  MODELING**\n의뢰는 의뢰안내의 **작품 의뢰 시작** 버튼으로 접수하세요.\n"
                    "명령어를 누르면 입력창이 열립니다. 티켓 전용 명령은 해당 티켓 안에서 사용하세요.")
    section("💬  멤버와 의뢰자", [("ddh contest", "주간 출품·작품 목록·투표"), ("ddh status", "봇 연결 상태"), ("ddh review", "납품 후 별점과 후기 남기기")])
    if creator or owner or staff:
        section("🎬  담당 작가", [("ddh account", "계좌 등록·수정"), ("ddh account-remove", "등록 계좌 삭제"),
                              ("ddh account-send", "담당 의뢰에만 계좌 안내")])
        section("📦  담당 작가와 운영진", [("ddh complete", "납품 완료"), ("ddh review-request", "후기 버튼 다시 보내기"),
                                 ("ddh close", "티켓 채널과 대화 즉시 삭제")])
    if staff or owner:
        section("🛠  운영진", [("ddh assign", "최초 배정·중단된 변경 복구"), ("ddh reassign", "진행 중인 의뢰 담당자 교체"),
                            ("신청자교체", "신청자 변경 · 납품 후 정정은 소유자 전용")])
    if owner:
        section("🔑  소유자 · 서버 관리", [("분야개편", "개편 현황과 적용"), ("운영 studio", "7일 활동·채널·이전 역할 정리"), ("운영 check", "구성·권한 확인"),
                ("운영 verify", "수동 인증"), ("운영 notices", "정기 안내 설정"), ("운영 updates", "개편 공지 전송 설정")])
        section("⚙️  소유자 · 설정 및 복구", [("운영 weekly", "주간 콘테스트 시작·조회·중지"), ("운영 setup", "초기 구성"), ("운영 panels", "안내 패널 갱신"),
                ("운영 commissions", "의뢰 공간 구성"), ("운영 reviews", "후기 채널 설정"), ("운영 visibility", "인증 전 공개 범위"),
                ("운영 activity", "포럼·활동 권한"), ("운영 security", "보안 설정 적용"), ("운영 logs", "로그 채널 권한")])
        if "초대복구" in ids:
            section("초대 이벤트", [("초대복구", "진행 중 집계 확인·복구")])
    card.set_footer(text="Dialian  •  본인에게만 보이는 명령어 목록")
    return card


@app_commands.command(name="명령어", description="내 역할에 맞는 의뢰·후기·운영 명령어 보기")
@app_commands.guild_only()
async def command_directory(interaction: discord.Interaction):
    bot, g, user = interaction.client, interaction.guild, interaction.user
    require_guild(g, bot.settings)
    await interaction.response.defer(ephemeral=True, thinking=True)
    state = await bot.store.settings(g.id)
    creator_ids = {v for k, v in state.items() if k == "role:developer" or k.startswith("role:field:")}
    card = directory_embed(bot.command_ids, owner=user.id == g.owner_id, staff=await is_staff(user, bot.store),
                           creator=any(role.id in creator_ids for role in user.roles))
    await interaction.followup.send(embed=card, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
