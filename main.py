import os
import json
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

import discord
from discord import app_commands

TOKEN = os.getenv("TOKEN")
GUILD_ID = os.getenv("GUILD_ID")  # optional, makes commands appear instantly
DATA_FILE = "data.json"

GREEN, RED, YELLOW, BLUE = 0x57F287, 0xED4245, 0xFEE75C, 0x5865F2

TICKETS = {
    "claim": {"label": "Claiming a Team", "emoji": "🏆", "style": discord.ButtonStyle.success,
              "req": "Need +35 in ur club"},
    "support": {"label": "Support", "emoji": "🛠️", "style": discord.ButtonStyle.primary,
                "req": "For any questions / need help"},
    "report": {"label": "Report", "emoji": "🚨", "style": discord.ButtonStyle.danger,
               "req": "For reporting someone, and you must have proof"},
}


# ---------------------------------------------------------------- storage
def _load():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


DB = _load()


def save():
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(DB, f, indent=2)


def gdb(guild_id):
    d = DB.setdefault(str(guild_id), {})
    for k in ("config", "teams", "signings", "warnings", "pending"):
        d.setdefault(k, {})
    return d


# ---------------------------------------------------------------- bot
class LeagueBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        for v in (TicketPanel(), CloseView(), SignDMView(), ForceSignView()):
            self.add_view(v)
        if GUILD_ID:
            g = discord.Object(int(GUILD_ID))
            self.tree.copy_global_to(guild=g)
            await self.tree.sync(guild=g)
        else:
            await self.tree.sync()

    async def on_ready(self):
        print(f"✅ Logged in as {self.user}")


bot = LeagueBot()


# ---------------------------------------------------------------- helpers
class SignError(Exception):
    pass


def is_staff(member: discord.Member) -> bool:
    sr = gdb(member.guild.id)["config"].get("staff_role")
    p = member.guild_permissions
    return p.administrator or p.manage_roles or bool(sr and any(r.id == sr for r in member.roles))


def manager_team(guild_id, user_id):
    for rid, t in gdb(guild_id)["teams"].items():
        if t.get("manager") == user_id:
            return int(rid)
    return None


def roster_count(guild_id, role_id) -> int:
    return sum(1 for r in gdb(guild_id)["signings"].values() if r == role_id)


def can_act(inter: discord.Interaction, target: discord.Member) -> bool:
    g = inter.guild
    if target.id in (inter.user.id, g.owner_id):
        return False
    if inter.user.id != g.owner_id and target.top_role >= inter.user.top_role:
        return False
    return target.top_role < g.me.top_role


async def send_log(guild, title, color, **fields):
    ch_id = gdb(guild.id)["config"].get("log_channel")
    ch = guild.get_channel(ch_id) if ch_id else None
    if not ch:
        return
    e = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
    for k, v in fields.items():
        e.add_field(name=k.replace("_", " "), value=str(v), inline=True)
    try:
        await ch.send(embed=e)
    except discord.HTTPException:
        pass


async def try_dm(user, **kw):
    try:
        return await user.send(**kw)
    except discord.HTTPException:
        return None


async def change_roles(guild, user_id, roles, add: bool):
    roles = [r for r in roles if r]
    if not roles:
        return
    try:
        m = await guild.fetch_member(user_id)
        await (m.add_roles(*roles) if add else m.remove_roles(*roles))
    except discord.HTTPException:
        pass


def available_lines(guild) -> str:
    d = gdb(guild.id)
    free = [rid for rid, t in d["teams"].items() if not t.get("manager") and guild.get_role(int(rid))]
    return "\n".join(f"• <@&{rid}> — {roster_count(guild.id, int(rid))} players" for rid in free)


# ---------------------------------------------------------------- signing core
async def complete_sign(guild, player_id, team_id, reason="Signed"):
    d = gdb(guild.id)
    if str(player_id) in d["signings"]:
        raise SignError("❌ This player is already signed to a team.")
    role = guild.get_role(team_id)
    if role is None:
        raise SignError("❌ The team role no longer exists.")
    try:
        member = await guild.fetch_member(player_id)
    except discord.NotFound:
        raise SignError("❌ The player is no longer in the server.")
    try:
        await member.add_roles(role, reason=reason)
    except discord.Forbidden:
        raise SignError("❌ I can't give this role. Move my bot role above the team roles.")
    d["signings"][str(player_id)] = team_id
    d["pending"].pop(str(player_id), None)
    save()
    return member, role


async def edit_dm(user_id, p, embed):
    if not p.get("dm"):
        return
    try:
        user = await bot.fetch_user(user_id)
        ch = user.dm_channel or await user.create_dm()
        m = await ch.fetch_message(p["dm"])
        await m.edit(embed=embed, view=None)
    except discord.HTTPException:
        pass


async def edit_public(guild, p, embed, view=None):
    ch = guild.get_channel(p["channel"])
    if not ch:
        return
    try:
        m = await ch.fetch_message(p["message"])
        await m.edit(embed=embed, view=view)
    except discord.HTTPException:
        pass


def find_offer(message_id, user_id):
    for gid, gd in DB.items():
        p = gd.get("pending", {}).get(str(user_id))
        if p and p.get("dm") == message_id:
            return int(gid), p
    return None, None


class SignDMView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Accept", emoji="✅", style=discord.ButtonStyle.success, custom_id="sign:accept")
    async def accept(self, inter: discord.Interaction, button: discord.ui.Button):
        gid, p = find_offer(inter.message.id, inter.user.id)
        if not p or p.get("status") != "pending":
            return await inter.response.send_message("❌ This offer is no longer active.", ephemeral=True)
        guild = bot.get_guild(gid)
        await inter.response.defer()
        try:
            member, role = await complete_sign(guild, inter.user.id, p["team"], "Accepted offer")
        except SignError as e:
            return await inter.followup.send(str(e))
        await inter.edit_original_response(
            embed=discord.Embed(title="✅ Contract accepted", color=GREEN,
                                description=f"You are now signed to **{role.name}**."), view=None)
        await edit_public(guild, p, discord.Embed(
            title="✅ Signing completed", color=GREEN,
            description=f"{member.mention} accepted and signed to {role.mention}.\nManager: <@{p['by']}>"))
        await send_log(guild, "✍️ Sign", GREEN, Player=member.mention, Team=role.mention, By=f"<@{p['by']}>")

    @discord.ui.button(label="Decline", emoji="❌", style=discord.ButtonStyle.danger, custom_id="sign:decline")
    async def decline(self, inter: discord.Interaction, button: discord.ui.Button):
        gid, p = find_offer(inter.message.id, inter.user.id)
        if not p or p.get("status") != "pending":
            return await inter.response.send_message("❌ This offer is no longer active.", ephemeral=True)
        guild = bot.get_guild(gid)
        p["status"] = "declined"
        save()
        role = guild.get_role(p["team"])
        await inter.response.edit_message(
            embed=discord.Embed(title="❌ Offer declined", color=RED,
                                description="You declined this offer. Staff may still force sign you."), view=None)
        await edit_public(guild, p, discord.Embed(
            title="❌ Offer declined", color=RED,
            description=f"{inter.user.mention} declined the offer from {role.mention if role else 'the team'}.\n"
                        "Staff can use **Force Sign** below."), ForceSignView())
        ch = guild.get_channel(p["channel"])
        if ch:
            await ch.send(f"<@{p['by']}> {inter.user.mention} declined your signing offer.")


class ForceSignView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Force Sign", emoji="⚡", style=discord.ButtonStyle.danger, custom_id="sign:force")
    async def force(self, inter: discord.Interaction, button: discord.ui.Button):
        if not is_staff(inter.user):
            return await inter.response.send_message("❌ Only staff can force sign.", ephemeral=True)
        d = gdb(inter.guild_id)
        pid = next((k for k, v in d["pending"].items() if v.get("message") == inter.message.id), None)
        if pid is None:
            return await inter.response.send_message("❌ This offer is no longer active.", ephemeral=True)
        p = d["pending"][pid]
        await inter.response.defer()
        try:
            member, role = await complete_sign(inter.guild, int(pid), p["team"], f"Force signed by {inter.user}")
        except SignError as e:
            return await inter.followup.send(str(e), ephemeral=True)
        await inter.edit_original_response(embed=discord.Embed(
            title="⚡ Force Signed", color=YELLOW,
            description=f"{member.mention} was force signed to {role.mention} by {inter.user.mention}."), view=None)
        await edit_dm(int(pid), p, discord.Embed(
            title="⚡ You were force signed", color=YELLOW,
            description=f"Staff signed you to **{role.name}**."))
        await send_log(inter.guild, "⚡ Force Sign", YELLOW, Player=member.mention, Team=role.mention, By=inter.user.mention)


# ---------------------------------------------------------------- /sign /release_player /available_teams
@bot.tree.command(name="sign", description="Sign a player to your team")
@app_commands.describe(player="Player to sign", team="Team (staff only, managers use their own team)")
@app_commands.guild_only()
async def sign(inter: discord.Interaction, player: discord.Member, team: Optional[discord.Role] = None):
    d = gdb(inter.guild_id)
    staff = is_staff(inter.user)

    if team is None:
        rid = manager_team(inter.guild_id, inter.user.id)
        if rid is None:
            return await inter.response.send_message(
                "❌ You are not a team manager. (Staff: choose the `team` option.)", ephemeral=True)
    else:
        rid = team.id
        if str(rid) not in d["teams"]:
            return await inter.response.send_message("❌ That role is not a registered team.", ephemeral=True)
        if not staff and d["teams"][str(rid)].get("manager") != inter.user.id:
            return await inter.response.send_message("❌ You can only sign for your own team.", ephemeral=True)

    role = inter.guild.get_role(rid)
    if role is None:
        return await inter.response.send_message("❌ Team role not found.", ephemeral=True)
    if player.bot:
        return await inter.response.send_message("❌ You can't sign a bot.", ephemeral=True)
    if str(player.id) in d["signings"]:
        return await inter.response.send_message("❌ This player is already signed. Release them first.", ephemeral=True)
    mx = d["config"].get("max_roster", 0)
    if mx and roster_count(inter.guild_id, rid) >= mx:
        return await inter.response.send_message(f"❌ Roster is full ({mx}).", ephemeral=True)

    pub = discord.Embed(title="📨 Signing offer sent", color=BLUE,
                        description=f"{inter.user.mention} offered {player.mention} a contract with {role.mention}.\n"
                                    "Waiting for the player to accept...")
    await inter.response.send_message(embed=pub, view=ForceSignView())
    msg = await inter.original_response()

    dm_embed = discord.Embed(
        title="📨 Contract offer", color=BLUE,
        description=f"**{role.name}** has signed you in **{inter.guild.name}**.\n"
                    f"Manager: {inter.user.mention}\n\nPress **Accept** to confirm, or **Decline** if you don't agree.")
    dm_msg = await try_dm(player, embed=dm_embed, view=SignDMView())

    d["pending"][str(player.id)] = {
        "team": rid, "by": inter.user.id, "channel": inter.channel_id,
        "message": msg.id, "dm": dm_msg.id if dm_msg else None, "status": "pending",
    }
    save()
    if not dm_msg:
        await inter.followup.send("⚠️ I couldn't DM the player (DMs closed). Staff can use **Force Sign**.", ephemeral=True)


@bot.tree.command(name="release_player", description="Release a player from their team")
@app_commands.guild_only()
async def release_player(inter: discord.Interaction, player: discord.Member):
    d = gdb(inter.guild_id)
    rid = d["signings"].get(str(player.id))
    if rid is None:
        return await inter.response.send_message("❌ This player is not signed to any team.", ephemeral=True)
    if not is_staff(inter.user) and d["teams"].get(str(rid), {}).get("manager") != inter.user.id:
        return await inter.response.send_message("❌ Only the team manager or staff can release.", ephemeral=True)
    role = inter.guild.get_role(rid)
    if role:
        try:
            await player.remove_roles(role, reason=f"Released by {inter.user}")
        except discord.HTTPException:
            pass
    del d["signings"][str(player.id)]
    save()
    await try_dm(player, content=f"📤 You were released from **{role.name if role else 'your team'}** in **{inter.guild.name}**.")
    extra = " from " + role.mention if role else ""
    await inter.response.send_message(f"📤 {player.mention} has been released{extra}.")
    await send_log(inter.guild, "📤 Release", RED, Player=player.mention, Team=role.mention if role else "?", By=inter.user.mention)


@bot.tree.command(name="available_teams", description="Show teams that don't have a manager yet")
@app_commands.guild_only()
async def available_teams(inter: discord.Interaction):
    lines = available_lines(inter.guild)
    if not lines:
        return await inter.response.send_message("❌ No teams are available right now.", ephemeral=True)
    await inter.response.send_message(embed=discord.Embed(title="🏆 Available Teams", description=lines, color=GREEN))


# ---------------------------------------------------------------- /setup
setup = app_commands.Group(name="setup", description="League setup (admin)",
                           default_permissions=discord.Permissions(administrator=True), guild_only=True)
ADMIN = app_commands.checks.has_permissions(administrator=True)


async def set_manager(guild, role_id, member: Optional[discord.Member]):
    d = gdb(guild.id)
    team = d["teams"][str(role_id)]
    team_role = guild.get_role(role_id)
    mrole = guild.get_role(d["config"].get("manager_role") or 0)
    old = team.get("manager")
    if member is not None:
        other = manager_team(guild.id, member.id)
        if other and other != role_id:
            return "❌ That member already manages another team."
    if old and (member is None or old != member.id):
        await change_roles(guild, old, [mrole, team_role], add=False)
    team["manager"] = member.id if member else None
    if member:
        await change_roles(guild, member.id, [mrole, team_role], add=True)
    save()
    return None


@setup.command(name="team_add", description="Register a team (role) in the league")
@app_commands.describe(team="The team role", manager="Manager of the team (leave empty to keep it available)")
@ADMIN
async def team_add(inter: discord.Interaction, team: discord.Role, manager: Optional[discord.Member] = None):
    d = gdb(inter.guild_id)
    if str(team.id) in d["teams"]:
        return await inter.response.send_message("❌ This team is already registered.", ephemeral=True)
    d["teams"][str(team.id)] = {"manager": None}
    save()
    err = await set_manager(inter.guild, team.id, manager) if manager else None
    await inter.response.send_message(
        f"✅ Team {team.mention} registered"
        + (f" with manager {manager.mention}." if manager and not err else " (available for claiming).")
        + (f"\n{err}" if err else ""))


@setup.command(name="team_remove", description="Remove a team from the league")
@ADMIN
async def team_remove(inter: discord.Interaction, team: discord.Role):
    d = gdb(inter.guild_id)
    if str(team.id) not in d["teams"]:
        return await inter.response.send_message("❌ This team is not registered.", ephemeral=True)
    if roster_count(inter.guild_id, team.id):
        return await inter.response.send_message("❌ Release all players first.", ephemeral=True)
    await set_manager(inter.guild, team.id, None)
    del d["teams"][str(team.id)]
    save()
    await inter.response.send_message(f"🗑️ Team {team.mention} removed.")


@setup.command(name="team_manager", description="Set or clear a team's manager")
@app_commands.describe(team="The team role", manager="New manager (leave empty to clear)")
@ADMIN
async def team_manager(inter: discord.Interaction, team: discord.Role, manager: Optional[discord.Member] = None):
    if str(team.id) not in gdb(inter.guild_id)["teams"]:
        return await inter.response.send_message("❌ This team is not registered.", ephemeral=True)
    err = await set_manager(inter.guild, team.id, manager)
    if err:
        return await inter.response.send_message(err, ephemeral=True)
    await inter.response.send_message(
        f"✅ {team.mention} manager: {manager.mention}" if manager else f"✅ {team.mention} manager cleared (now available).")


@setup.command(name="teams", description="List all registered teams")
@ADMIN
async def teams_list(inter: discord.Interaction):
    d = gdb(inter.guild_id)
    if not d["teams"]:
        return await inter.response.send_message("No teams yet. Use `/setup team_add`.", ephemeral=True)
    lines = []
    for rid, t in d["teams"].items():
        mgr = "<@%s>" % t["manager"] if t.get("manager") else "none"
        lines.append("• <@&%s> — manager: %s — %d players" % (rid, mgr, roster_count(inter.guild_id, int(rid))))
    await inter.response.send_message(embed=discord.Embed(title="Teams", description="\n".join(lines), color=BLUE))


@setup.command(name="config", description="Set bot configuration (leave empty to view)")
@app_commands.describe(staff_role="Staff role (tickets + force sign)", manager_role="Role given to managers",
                       log_channel="Logs channel", ticket_category="Category for tickets",
                       max_roster="Max players per team (0 = unlimited)")
@ADMIN
async def config(inter: discord.Interaction, staff_role: Optional[discord.Role] = None,
                 manager_role: Optional[discord.Role] = None, log_channel: Optional[discord.TextChannel] = None,
                 ticket_category: Optional[discord.CategoryChannel] = None,
                 max_roster: Optional[app_commands.Range[int, 0, 100]] = None):
    cfg = gdb(inter.guild_id)["config"]
    if staff_role: cfg["staff_role"] = staff_role.id
    if manager_role: cfg["manager_role"] = manager_role.id
    if log_channel: cfg["log_channel"] = log_channel.id
    if ticket_category: cfg["ticket_category"] = ticket_category.id
    if max_roster is not None: cfg["max_roster"] = max_roster
    save()
    show = lambda k, f: f(cfg[k]) if cfg.get(k) else "Not set"
    e = discord.Embed(title="⚙️ Config", color=BLUE)
    e.add_field(name="Staff role", value=show("staff_role", lambda v: f"<@&{v}>"))
    e.add_field(name="Manager role", value=show("manager_role", lambda v: f"<@&{v}>"))
    e.add_field(name="Log channel", value=show("log_channel", lambda v: f"<#{v}>"))
    e.add_field(name="Ticket category", value=show("ticket_category", lambda v: f"<#{v}>"))
    e.add_field(name="Max roster", value=str(cfg.get("max_roster", 0) or "Unlimited"))
    await inter.response.send_message(embed=e, ephemeral=True)


bot.tree.add_command(setup)


# ---------------------------------------------------------------- moderation
def mod_cmd(name, desc, **perm):
    def deco(fn):
        fn = app_commands.checks.has_permissions(**perm)(fn)
        fn = app_commands.default_permissions(**perm)(fn)
        fn = app_commands.guild_only()(fn)
        return bot.tree.command(name=name, description=desc)(fn)
    return deco


@mod_cmd("warn", "Warn a member", moderate_members=True)
async def warn(inter: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
    d = gdb(inter.guild_id)
    lst = d["warnings"].setdefault(str(user.id), [])
    lst.append({"reason": reason, "mod": inter.user.id, "date": int(datetime.now().timestamp())})
    save()
    await try_dm(user, content=f"⚠️ You were warned in **{inter.guild.name}**\nReason: {reason}\nTotal warnings: {len(lst)}")
    await inter.response.send_message(f"⚠️ {user.mention} has been warned. (Total: **{len(lst)}**)\nReason: {reason}")
    await send_log(inter.guild, "⚠️ Warn", YELLOW, User=user.mention, Moderator=inter.user.mention, Reason=reason)


@mod_cmd("unwarn", "Remove the last warning from a member", moderate_members=True)
async def unwarn(inter: discord.Interaction, user: discord.Member):
    lst = gdb(inter.guild_id)["warnings"].get(str(user.id), [])
    if not lst:
        return await inter.response.send_message("❌ This member has no warnings.", ephemeral=True)
    lst.pop()
    save()
    await inter.response.send_message(f"✅ Removed the last warning from {user.mention}. (Remaining: **{len(lst)}**)")
    await send_log(inter.guild, "✅ Unwarn", GREEN, User=user.mention, Moderator=inter.user.mention)


@mod_cmd("ban", "Ban a member", ban_members=True)
async def ban(inter: discord.Interaction, user: discord.Member, reason: str = "No reason provided"):
    if not can_act(inter, user):
        return await inter.response.send_message("❌ I can't ban this member (role hierarchy).", ephemeral=True)
    await try_dm(user, content=f"🔨 You were banned from **{inter.guild.name}**\nReason: {reason}")
    await user.ban(reason=f"{reason} | by {inter.user}")
    await inter.response.send_message(f"🔨 **{user}** has been banned.\nReason: {reason}")
    await send_log(inter.guild, "🔨 Ban", RED, User=str(user), Moderator=inter.user.mention, Reason=reason)


@mod_cmd("unban", "Unban a user by ID", ban_members=True)
async def unban(inter: discord.Interaction, user_id: str, reason: str = "No reason provided"):
    try:
        await inter.guild.unban(discord.Object(id=int(user_id.strip())), reason=f"{reason} | by {inter.user}")
    except (ValueError, discord.HTTPException):
        return await inter.response.send_message("❌ Invalid ID or this user is not banned.", ephemeral=True)
    await inter.response.send_message(f"🔓 Unbanned user `{user_id}`.")
    await send_log(inter.guild, "🔓 Unban", GREEN, User_ID=user_id, Moderator=inter.user.mention, Reason=reason)


@mod_cmd("timeout", "Timeout a member", moderate_members=True)
@app_commands.describe(minutes="Duration in minutes (max 40320 = 28 days)")
async def timeout(inter: discord.Interaction, user: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason provided"):
    if not can_act(inter, user):
        return await inter.response.send_message("❌ I can't timeout this member (role hierarchy).", ephemeral=True)
    await user.timeout(timedelta(minutes=minutes), reason=f"{reason} | by {inter.user}")
    await try_dm(user, content=f"⏳ You were timed out in **{inter.guild.name}** for {minutes} minute(s)\nReason: {reason}")
    await inter.response.send_message(f"⏳ {user.mention} timed out for **{minutes}** minute(s).\nReason: {reason}")
    await send_log(inter.guild, "⏳ Timeout", YELLOW, User=user.mention, Duration=f"{minutes} min",
                   Moderator=inter.user.mention, Reason=reason)


@mod_cmd("untimeout", "Remove timeout from a member", moderate_members=True)
async def untimeout(inter: discord.Interaction, user: discord.Member):
    if not user.is_timed_out():
        return await inter.response.send_message("❌ This member is not timed out.", ephemeral=True)
    await user.timeout(None, reason=f"Untimeout by {inter.user}")
    await inter.response.send_message(f"✅ Timeout removed from {user.mention}.")
    await send_log(inter.guild, "✅ Untimeout", GREEN, User=user.mention, Moderator=inter.user.mention)


# ---------------------------------------------------------------- tickets
async def open_ticket(inter: discord.Interaction, key: str):
    t, guild, user = TICKETS[key], inter.guild, inter.user
    for c in guild.text_channels:
        if c.topic and c.topic.startswith(f"ticket:{user.id}:"):
            return await inter.response.send_message(f"❌ You already have an open ticket: {c.mention}", ephemeral=True)
    await inter.response.defer(ephemeral=True)

    cfg = gdb(guild.id)["config"]
    perms = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True)
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: perms,
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
    }
    staff = guild.get_role(cfg.get("staff_role") or 0)
    if staff:
        ow[staff] = perms
    cat = guild.get_channel(cfg.get("ticket_category") or 0)
    channel = await guild.create_text_channel(
        name=f"{key}-{user.name}"[:90], topic=f"ticket:{user.id}:{key}", overwrites=ow,
        category=cat if isinstance(cat, discord.CategoryChannel) else None)

    desc = f"Welcome {user.mention}!\n\n**Requirement:** {t['req']}\n\nPlease explain your request and wait for staff."
    if key == "claim":
        desc += f"\n\n**Available teams:**\n{available_lines(guild) or 'None right now.'}"
    embed = discord.Embed(title=f"{t['emoji']} {t['label']}", description=desc, color=BLUE)
    await channel.send(content=f"{user.mention} {staff.mention if staff else ''}", embed=embed, view=CloseView())
    await inter.followup.send(f"✅ Ticket created: {channel.mention}", ephemeral=True)
    await send_log(guild, "🎫 Ticket Opened", BLUE, User=user.mention, Type=t["label"], Channel=channel.mention)


class TicketPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claiming a Team", emoji="🏆", style=discord.ButtonStyle.success, custom_id="ticket:claim")
    async def claim(self, inter: discord.Interaction, b: discord.ui.Button):
        await open_ticket(inter, "claim")

    @discord.ui.button(label="Support", emoji="🛠️", style=discord.ButtonStyle.primary, custom_id="ticket:support")
    async def support(self, inter: discord.Interaction, b: discord.ui.Button):
        await open_ticket(inter, "support")

    @discord.ui.button(label="Report", emoji="🚨", style=discord.ButtonStyle.danger, custom_id="ticket:report")
    async def report(self, inter: discord.Interaction, b: discord.ui.Button):
        await open_ticket(inter, "report")


class CloseView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="ticket:close")
    async def close(self, inter: discord.Interaction, b: discord.ui.Button):
        topic = inter.channel.topic or ""
        owner = int(topic.split(":")[1]) if topic.startswith("ticket:") else 0
        if inter.user.id != owner and not is_staff(inter.user):
            return await inter.response.send_message("❌ Only the ticket owner or staff can close this.", ephemeral=True)
        await inter.response.send_message("🔒 Closing this ticket in 5 seconds...")
        await send_log(inter.guild, "🔒 Ticket Closed", RED, Closed_by=inter.user.mention, Channel=f"#{inter.channel.name}")
        await asyncio.sleep(5)
        await inter.channel.delete()


@bot.tree.command(name="ticket_setup", description="Post the ticket panel in this channel")
@app_commands.default_permissions(administrator=True)
@app_commands.checks.has_permissions(administrator=True)
@app_commands.guild_only()
async def ticket_setup(inter: discord.Interaction):
    desc = "**Ticket Requirements**\n\n" + "\n".join(
        f"{t['emoji']} **{t['label']}:** {t['req']}" for t in TICKETS.values()
    ) + "\n\nPress a button below to open a ticket."
    await inter.channel.send(embed=discord.Embed(title="🎫 Tickets", description=desc, color=BLUE), view=TicketPanel())
    await inter.response.send_message("✅ Ticket panel posted.", ephemeral=True)


# ---------------------------------------------------------------- errors
@bot.tree.error
async def on_error(inter: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ You don't have permission to use this command."
    else:
        print(repr(error))
        msg = "❌ Something went wrong."
    if inter.response.is_done():
        await inter.followup.send(msg, ephemeral=True)
    else:
        await inter.response.send_message(msg, ephemeral=True)


if __name__ == "__main__":
    bot.run(TOKEN)
