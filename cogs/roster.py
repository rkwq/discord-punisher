"""
Event Roster cog for Punisher Bot (discord.py 2.x)

What it does:
  /roster create  -> posts a sign-up message with Join / Leave buttons (optionally pings a role)
  When the timer ends (or /roster close is used):
     - buttons are disabled
     - the event role is pinged in the channel (or players directly if no role is set)
       and every signed-up player is sent a DM
     - a live "voice check" message shows ✅ (in the voice channel) / ❌ (not in it)
       and updates automatically while people join/leave the voice channel
  /roster end     -> stops the live voice check (or cancels a roster that is still open)
  /roster add / remove -> staff can fix the list by hand
  /roster create also honors the event channel configured in the dashboard.

Events tab:
  Up to 5 event slots can be configured in the website dashboard. Each slot
  has its own daily (HH:MM) or hourly (:MM) schedule in GMT+1, target channel,
  voice channel, and signup role. Scheduled posts clear the previous holders
  of that event's role, grant the role on Join, ping it when sign-ups close,
  and DM players as before.

Notes:
  - Commands are visible to members with "Manage Messages" by default.
    Server admins can change this in Server Settings -> Integrations.
  - Rosters live in memory: if the bot restarts, active rosters are lost.
    Scheduled post timestamps are persisted in data/event_state.json so a
    restart in the same minute does not duplicate a post.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import discord
from discord import app_commands
from discord.ext import commands

from bot_config import load_bot_config, load_event_state, parse_discord_id, save_event_state

# How long (minutes) the live ✅/❌ voice check keeps updating after sign-ups close
TRACK_MINUTES = 120
# Delay between DMs so Discord doesn't rate-limit the bot
DM_DELAY_SECONDS = 0.5
# Schedules are fixed GMT+1, regardless of daylight saving
GMT_PLUS_1 = timezone(timedelta(hours=1))
EVENT_CHECK_INTERVAL = 30
MAX_EVENT_SLOTS = 5


def _parse_hhmm(value: Any) -> Optional[tuple[int, int]]:
    try:
        hour_text, minute_text = str(value).split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
    except (ValueError, TypeError):
        pass
    return None


def _parse_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (ValueError, TypeError):
        return default
    return max(minimum, min(maximum, number))


class RosterEvent:
    def __init__(
        self,
        *,
        guild_id: int,
        channel_id: int,
        host_name: str,
        title: str,
        description: Optional[str],
        voice_channel_id: int,
        close_at: int,
        max_players: Optional[int],
        role_id: Optional[int] = None,
        slot_index: Optional[int] = None,
        slot_name: Optional[str] = None,
    ):
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.host_name = host_name
        self.title = title
        self.description = description
        self.voice_channel_id = voice_channel_id
        self.close_at = close_at
        self.max_players = max_players
        self.role_id = role_id
        self.slot_index = slot_index
        self.slot_name = slot_name

        self.players: list[int] = []  # user IDs, in sign-up order
        self.state = "open"  # open -> closed -> ended
        self.cancelled = False
        self.message_id: Optional[int] = None
        self.status_message_id: Optional[int] = None
        self.view: Optional[SignupView] = None
        self.task: Optional[asyncio.Task] = None


# ---------- embeds ----------

def signup_embed(ev: RosterEvent) -> discord.Embed:
    color = discord.Color.green() if ev.state == "open" else discord.Color.dark_grey()
    embed = discord.Embed(title=f"🎮 {ev.title}", color=color)

    lines = [f"`{i}.` <@{uid}>" for i, uid in enumerate(ev.players, start=1)]
    players_txt = "\n".join(lines) if lines else "*No one yet — be the first!*"
    count = f"{len(ev.players)}/{ev.max_players}" if ev.max_players else str(len(ev.players))

    text = ""
    if ev.description:
        text += ev.description + "\n\n"
    text += f"**Players ({count})**\n{players_txt}"
    embed.description = text[:4096]

    embed.add_field(name="🔊 Voice channel", value=f"<#{ev.voice_channel_id}>", inline=True)
    if ev.state == "open":
        embed.add_field(
            name="⏰ Sign-ups close",
            value=f"<t:{ev.close_at}:R> (<t:{ev.close_at}:t>)",
            inline=True,
        )
        embed.set_footer(text=f"Hosted by {ev.host_name} • Press Join to sign up")
    else:
        embed.add_field(
            name="🔒 Sign-ups",
            value="Cancelled" if ev.cancelled else "Closed",
            inline=True,
        )
        embed.set_footer(text=f"Hosted by {ev.host_name}")
    return embed


def status_embed(ev: RosterEvent, in_vc: set[int]) -> discord.Embed:
    here = sum(1 for uid in ev.players if uid in in_vc)
    total = len(ev.players)
    lines = [f"{'✅' if uid in in_vc else '❌'} <@{uid}>" for uid in ev.players]

    if ev.state == "ended":
        color = discord.Color.dark_grey()
    elif here == total:
        color = discord.Color.green()
    else:
        color = discord.Color.orange()

    embed = discord.Embed(
        title=f"🔊 Voice check — {ev.title}",
        description=("\n".join(lines) or "*No players*")[:4096],
        color=color,
    )
    embed.add_field(name="In voice", value=f"**{here}/{total}** in <#{ev.voice_channel_id}>")
    if ev.state == "ended":
        embed.set_footer(text="Tracking ended")
    else:
        embed.set_footer(text="✅ in voice • ❌ not in voice • updates live")
    return embed


def chunk_mentions(user_ids: list[int], limit: int = 1800) -> list[str]:
    """Split mentions into messages under Discord's 2000-character limit."""
    chunks, current = [], ""
    for uid in user_ids:
        mention = f"<@{uid}> "
        if len(current) + len(mention) > limit:
            chunks.append(current.strip())
            current = ""
        current += mention
    if current.strip():
        chunks.append(current.strip())
    return chunks


# ---------- buttons ----------

class SignupView(discord.ui.View):
    def __init__(self, cog: "Roster", ev: RosterEvent):
        super().__init__(timeout=None)
        self.cog = cog
        self.ev = ev

    def disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="Join", emoji="✅", style=discord.ButtonStyle.success)
    async def join(self, interaction: discord.Interaction, button: discord.ui.Button):
        ev = self.ev
        uid = interaction.user.id
        if ev.state != "open":
            return await interaction.response.send_message("🔒 Sign-ups are closed.", ephemeral=True)
        if uid in ev.players:
            return await interaction.response.send_message("You're already on the roster 👍", ephemeral=True)
        if ev.max_players and len(ev.players) >= ev.max_players:
            return await interaction.response.send_message("😕 The roster is full.", ephemeral=True)

        ev.players.append(uid)
        role_error = ""
        if ev.role_id and isinstance(interaction.user, discord.Member) and interaction.guild:
            role = interaction.guild.get_role(ev.role_id)
            if role:
                try:
                    await interaction.user.add_roles(role, reason=f"Signed up for {ev.title}")
                except discord.HTTPException:
                    role_error = " (I could not assign the event role — check my permissions and role position.)"
        await interaction.response.edit_message(embed=signup_embed(ev))
        await interaction.followup.send(
            f"✅ You're in **{ev.title}**! You'll be pinged when sign-ups close.{role_error}",
            ephemeral=True,
        )

    @discord.ui.button(label="Leave", emoji="✖️", style=discord.ButtonStyle.secondary)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        ev = self.ev
        uid = interaction.user.id
        if ev.state != "open":
            return await interaction.response.send_message("🔒 Sign-ups are closed.", ephemeral=True)
        if uid not in ev.players:
            return await interaction.response.send_message("You're not on the roster.", ephemeral=True)

        ev.players.remove(uid)
        if ev.role_id and isinstance(interaction.user, discord.Member) and interaction.guild:
            role = interaction.guild.get_role(ev.role_id)
            if role:
                try:
                    await interaction.user.remove_roles(role, reason=f"Left {ev.title}")
                except discord.HTTPException:
                    pass
        await interaction.response.edit_message(embed=signup_embed(ev))
        await interaction.followup.send("You left the roster.", ephemeral=True)


# ---------- cog ----------

class Roster(commands.Cog):
    roster = app_commands.Group(
        name="roster",
        description="Event sign-up rosters",
        guild_only=True,
        default_permissions=discord.Permissions(manage_messages=True),
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.events: dict[int, RosterEvent] = {}  # keyed by sign-up message ID
        self.scheduler_task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self.scheduler_task = asyncio.create_task(self._event_scheduler())

    async def cog_unload(self):
        for ev in self.events.values():
            if ev.task:
                ev.task.cancel()
        if self.scheduler_task:
            self.scheduler_task.cancel()

    # ----- dashboard event helpers -----

    def _event_config(self) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        raw = load_bot_config().get("events", {})
        config = raw if isinstance(raw, dict) else {}
        slots = config.get("slots", [])
        if not isinstance(slots, list):
            slots = []
        return config, [slot for slot in slots[:MAX_EVENT_SLOTS] if isinstance(slot, dict)]

    def _find_slot(
        self, slots: list[dict[str, Any]], event: Optional[str]
    ) -> tuple[Optional[int], Optional[dict[str, Any]]]:
        if not slots:
            return None, None
        if not event:
            for index, slot in enumerate(slots, start=1):
                if slot.get("enabled") and parse_discord_id(slot.get("channel_id")):
                    return index, slot
            return None, None
        text = str(event).strip().lower()
        for index, slot in enumerate(slots, start=1):
            if text in {str(slot.get("name", "")).lower(), str(index)}:
                return index, slot
        return None, None

    @staticmethod
    def _slot_due_key(slot: dict[str, Any], now: datetime) -> Optional[str]:
        if not slot.get("enabled"):
            return None
        schedule_type = str(slot.get("schedule_type", "off")).lower()
        if schedule_type == "daily":
            parsed = _parse_hhmm(slot.get("time"))
            if parsed and (now.hour, now.minute) == parsed:
                return f"daily:{now.strftime('%Y-%m-%d')}"
        elif schedule_type == "hourly":
            minute = _parse_int(slot.get("minute"), 0, 0, 59)
            if now.minute == minute:
                return f"hourly:{now.strftime('%Y-%m-%dT%H')}"
        return None

    async def _clear_slot_role(self, guild: discord.Guild, role_id: int, slot_name: str) -> None:
        """Clear the event role from everyone so the next roster can reassign it."""
        role = guild.get_role(role_id)
        if role is None:
            return
        for member in list(role.members):
            try:
                await member.remove_roles(role, reason=f"New {slot_name} roster posted")
            except discord.HTTPException:
                pass

    @staticmethod
    async def _grant_vc_access(guild: discord.Guild, voice_channel_id: int, role: Optional[discord.Role]) -> None:
        if role is None:
            return
        channel = guild.get_channel(voice_channel_id)
        if not isinstance(channel, discord.VoiceChannel):
            return
        try:
            overwrite = channel.overwrites_for(role)
            overwrite.view_channel = True
            overwrite.connect = True
            overwrite.speak = True
            await channel.set_permissions(role, overwrite=overwrite)
        except discord.HTTPException:
            pass

    async def _post_event(self, ev: RosterEvent, channel: discord.TextChannel, content: Optional[str] = None) -> None:
        view = SignupView(self, ev)
        ev.view = view
        message = await channel.send(
            content=content,
            embed=signup_embed(ev),
            view=view,
            allowed_mentions=discord.AllowedMentions(everyone=True, roles=True, users=False),
        )
        ev.message_id = message.id
        self.events[message.id] = ev
        ev.task = asyncio.create_task(self._close_later(ev))

    async def _post_scheduled_event(self, index: int, slot: dict[str, Any]) -> None:
        channel_id = parse_discord_id(slot.get("channel_id"))
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if not isinstance(channel, discord.TextChannel):
            return

        voice_channel_id = parse_discord_id(slot.get("voice_channel_id"))
        if voice_channel_id is None:
            return

        guild = channel.guild
        slot_name = str(slot.get("name") or f"Event {index}")
        role_id = parse_discord_id(slot.get("role_id"))
        role = guild.get_role(role_id) if role_id else None
        if role:
            await self._clear_slot_role(guild, role.id, slot_name)

        minutes = _parse_int(slot.get("minutes"), 60, 1, 10080)
        max_players = _parse_int(slot.get("max_players"), 0, 0, 100) or None
        description = str(slot.get("description") or "").strip()[:1000] or None

        ev = RosterEvent(
            guild_id=guild.id,
            channel_id=channel.id,
            host_name="Scheduler",
            title=str(slot.get("title") or slot_name)[:100],
            description=description,
            voice_channel_id=voice_channel_id,
            close_at=int(time.time()) + minutes * 60,
            max_players=max_players,
            role_id=role.id if role else None,
            slot_index=index,
            slot_name=slot_name,
        )
        await self._grant_vc_access(guild, voice_channel_id, role)
        await self._post_event(ev, channel)

    async def _event_scheduler(self) -> None:
        await self.bot.wait_until_ready()
        state = load_event_state()
        while not self.bot.is_closed():
            try:
                config, slots = self._event_config()
                now = datetime.now(GMT_PLUS_1)
                if not config.get("enabled", True):
                    if state:
                        state.clear()
                        save_event_state(state)
                else:
                    for index, slot in enumerate(slots, start=1):
                        key = self._slot_due_key(slot, now)
                        marker = str(index)
                        if key and state.get(marker) != key:
                            state[marker] = key
                            save_event_state(state)
                            await self._post_scheduled_event(index, slot)
                        elif not key and marker in state:
                            state.pop(marker, None)
                            save_event_state(state)
            except Exception:
                logging.exception("Event scheduler failed")
            await asyncio.sleep(EVENT_CHECK_INTERVAL)

    # ----- helpers -----

    def _find(self, channel_id: int, states: tuple[str, ...]) -> Optional[RosterEvent]:
        """Most recent roster in this channel with one of the given states."""
        found = [e for e in self.events.values() if e.channel_id == channel_id and e.state in states]
        return found[-1] if found else None

    def _find_in_guild(self, guild_id: Optional[int], states: tuple[str, ...]) -> Optional[RosterEvent]:
        """Fallback for rosters posted into a configured channel elsewhere."""
        found = [e for e in self.events.values() if e.guild_id == guild_id and e.state in states]
        return found[-1] if found else None

    def _in_vc(self, ev: RosterEvent) -> set[int]:
        vc = self.bot.get_channel(ev.voice_channel_id)
        if vc is None:
            return set()
        return set(vc.voice_states.keys())

    def _cancel_task(self, ev: RosterEvent):
        if ev.task and ev.task is not asyncio.current_task():
            ev.task.cancel()
        ev.task = None

    async def _refresh_signup(self, ev: RosterEvent):
        channel = self.bot.get_channel(ev.channel_id)
        if channel and ev.message_id:
            try:
                await channel.get_partial_message(ev.message_id).edit(embed=signup_embed(ev))
            except discord.HTTPException:
                pass

    async def _refresh_status(self, ev: RosterEvent):
        channel = self.bot.get_channel(ev.channel_id)
        if channel and ev.status_message_id:
            try:
                await channel.get_partial_message(ev.status_message_id).edit(
                    embed=status_embed(ev, self._in_vc(ev))
                )
            except discord.HTTPException:
                pass

    # ----- timers -----

    async def _close_later(self, ev: RosterEvent):
        try:
            await asyncio.sleep(max(0, ev.close_at - time.time()))
            await self.close_event(ev)
        except asyncio.CancelledError:
            pass

    async def _end_later(self, ev: RosterEvent):
        try:
            await asyncio.sleep(TRACK_MINUTES * 60)
            await self.end_event(ev)
        except asyncio.CancelledError:
            pass

    async def _dm_players(self, ev: RosterEvent, guild: discord.Guild):
        link = f"https://discord.com/channels/{guild.id}/{ev.voice_channel_id}"
        for uid in list(ev.players):
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except discord.HTTPException:
                    continue
            try:
                await member.send(
                    f"🎮 **{ev.title}** is starting in **{guild.name}**!\n"
                    f"🔊 Join the voice channel now: {link}"
                )
            except discord.HTTPException:
                pass  # DMs closed — they still got pinged in the channel
            await asyncio.sleep(DM_DELAY_SECONDS)

    # ----- state changes -----

    async def close_event(self, ev: RosterEvent):
        if ev.state != "open":
            return
        ev.state = "closed"
        self._cancel_task(ev)

        channel = self.bot.get_channel(ev.channel_id)
        if channel is None:
            ev.state = "ended"
            self.events.pop(ev.message_id, None)
            return

        # Disable the buttons on the sign-up message
        if ev.view:
            ev.view.disable_all()
            ev.view.stop()
        try:
            await channel.get_partial_message(ev.message_id).edit(embed=signup_embed(ev), view=ev.view)
        except discord.HTTPException:
            pass

        if not ev.players:
            await channel.send(f"🔒 Sign-ups for **{ev.title}** closed — nobody signed up.")
            ev.state = "ended"
            self.events.pop(ev.message_id, None)
            return

        # Ping the event role (fall back to mentioning players directly)
        event_role = channel.guild.get_role(ev.role_id) if ev.role_id else None
        if event_role:
            await channel.send(
                f"🔒 **Sign-ups for {ev.title} are closed!** {event_role.mention}\n"
                f"👉 Join <#{ev.voice_channel_id}> now!",
                allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
            )
        else:
            chunks = chunk_mentions(ev.players)
            await channel.send(
                f"🔒 **Sign-ups for {ev.title} are closed!**\n{chunks[0]}\n👉 Join <#{ev.voice_channel_id}> now!",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            for extra in chunks[1:]:
                await channel.send(extra, allowed_mentions=discord.AllowedMentions(users=True))

        # DM everyone in the background
        asyncio.create_task(self._dm_players(ev, channel.guild))

        # Live voice check
        status = await channel.send(embed=status_embed(ev, self._in_vc(ev)))
        ev.status_message_id = status.id
        ev.task = asyncio.create_task(self._end_later(ev))

    async def end_event(self, ev: RosterEvent):
        if ev.state == "ended":
            return
        was_open = ev.state == "open"
        ev.state = "ended"
        self._cancel_task(ev)

        channel = self.bot.get_channel(ev.channel_id)
        if channel:
            if was_open:
                ev.cancelled = True
                if ev.view:
                    ev.view.disable_all()
                    ev.view.stop()
                try:
                    await channel.get_partial_message(ev.message_id).edit(embed=signup_embed(ev), view=ev.view)
                except discord.HTTPException:
                    pass
            else:
                await self._refresh_status(ev)

        self.events.pop(ev.message_id, None)

    # ----- voice tracking -----

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if before.channel == after.channel:
            return  # mute/deafen etc., not a channel change
        changed = {c.id for c in (before.channel, after.channel) if c is not None}
        for ev in list(self.events.values()):
            if (
                ev.state == "closed"
                and ev.status_message_id
                and ev.voice_channel_id in changed
                and member.id in ev.players
            ):
                await self._refresh_status(ev)

    # ----- slash commands -----

    @roster.command(name="create", description="Post an event sign-up with Join/Leave buttons")
    @app_commands.describe(
        title="Event name",
        minutes="How many minutes until sign-ups close",
        voice_channel="Voice channel players should join",
        description="Extra info about the event (optional)",
        max_players="Maximum number of players (optional)",
        ping="Role to ping when the roster is posted (optional)",
        event="Event slot from the website (name or number; defaults to the first configured event)",
    )
    async def create(
        self,
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 100],
        minutes: app_commands.Range[int, 1, 10080],
        voice_channel: discord.VoiceChannel,
        description: Optional[app_commands.Range[str, 1, 1000]] = None,
        max_players: Optional[app_commands.Range[int, 1, 100]] = None,
        ping: Optional[discord.Role] = None,
        event: Optional[str] = None,
    ):
        _, slots = self._event_config()
        _, slot = self._find_slot(slots, event)
        guild = interaction.guild
        target_channel = interaction.channel
        event_role: Optional[discord.Role] = None
        slot_index: Optional[int] = None
        slot_name: Optional[str] = None

        if slot and guild:
            slot_index = slots.index(slot) + 1
            slot_name = str(slot.get("name") or f"Event {slot_index}")
            channel_id = parse_discord_id(slot.get("channel_id"))
            configured_channel = guild.get_channel(channel_id) if channel_id else None
            if isinstance(configured_channel, discord.TextChannel):
                target_channel = configured_channel
            role_id = parse_discord_id(slot.get("role_id"))
            event_role = guild.get_role(role_id) if role_id else None
            if event_role:
                await self._clear_slot_role(guild, event_role.id, slot_name)
        elif ping:
            event_role = ping

        ev = RosterEvent(
            guild_id=interaction.guild_id,
            channel_id=target_channel.id,
            host_name=interaction.user.display_name,
            title=title,
            description=description,
            voice_channel_id=voice_channel.id,
            close_at=int(time.time()) + minutes * 60,
            max_players=max_players,
            role_id=event_role.id if event_role else None,
            slot_index=slot_index,
            slot_name=slot_name,
        )
        if guild and event_role:
            await self._grant_vc_access(guild, voice_channel.id, event_role)

        view = SignupView(self, ev)
        ev.view = view
        content = ping.mention if ping else None
        allowed_mentions = discord.AllowedMentions(everyone=True, roles=True, users=False)

        if target_channel.id == interaction.channel_id:
            await interaction.response.send_message(
                content=content,
                embed=signup_embed(ev),
                view=view,
                allowed_mentions=allowed_mentions,
            )
            msg = await interaction.original_response()
        else:
            await interaction.response.defer(ephemeral=True)
            msg = await target_channel.send(
                content=content,
                embed=signup_embed(ev),
                view=view,
                allowed_mentions=allowed_mentions,
            )
            await interaction.followup.send(f"Posted in {target_channel.mention}.", ephemeral=True)

        ev.message_id = msg.id
        self.events[msg.id] = ev
        ev.task = asyncio.create_task(self._close_later(ev))

    @roster.command(name="close", description="Close sign-ups now and notify players")
    async def close_cmd(self, interaction: discord.Interaction):
        ev = self._find(interaction.channel_id, ("open",)) or self._find_in_guild(interaction.guild_id, ("open",))
        if ev is None:
            return await interaction.response.send_message("No open roster in this channel.", ephemeral=True)
        await interaction.response.send_message("🔒 Closing sign-ups…", ephemeral=True)
        await self.close_event(ev)

    @roster.command(name="end", description="Stop the live voice check (or cancel an open roster)")
    async def end_cmd(self, interaction: discord.Interaction):
        ev = self._find(interaction.channel_id, ("open", "closed")) or self._find_in_guild(interaction.guild_id, ("open", "closed"))
        if ev is None:
            return await interaction.response.send_message("No active roster in this channel.", ephemeral=True)
        was_open = ev.state == "open"
        await self.end_event(ev)
        await interaction.response.send_message(
            "Roster cancelled." if was_open else "Voice check stopped.", ephemeral=True
        )

    @roster.command(name="add", description="Add a member to the roster")
    async def add_cmd(self, interaction: discord.Interaction, member: discord.Member):
        ev = self._find(interaction.channel_id, ("open", "closed")) or self._find_in_guild(interaction.guild_id, ("open", "closed"))
        if ev is None:
            return await interaction.response.send_message("No active roster in this channel.", ephemeral=True)
        if member.id in ev.players:
            return await interaction.response.send_message(f"{member.mention} is already on the roster.", ephemeral=True)
        ev.players.append(member.id)
        if ev.role_id:
            role = interaction.guild.get_role(ev.role_id) if interaction.guild else None
            if role:
                try:
                    await member.add_roles(role, reason=f"Added to {ev.title}")
                except discord.HTTPException:
                    pass
        await self._refresh_signup(ev)
        await self._refresh_status(ev)
        await interaction.response.send_message(f"Added {member.mention}.", ephemeral=True)

    @roster.command(name="remove", description="Remove a member from the roster")
    async def remove_cmd(self, interaction: discord.Interaction, member: discord.Member):
        ev = self._find(interaction.channel_id, ("open", "closed")) or self._find_in_guild(interaction.guild_id, ("open", "closed"))
        if ev is None:
            return await interaction.response.send_message("No active roster in this channel.", ephemeral=True)
        if member.id not in ev.players:
            return await interaction.response.send_message(f"{member.mention} isn't on the roster.", ephemeral=True)
        ev.players.remove(member.id)
        if ev.role_id:
            role = interaction.guild.get_role(ev.role_id) if interaction.guild else None
            if role:
                try:
                    await member.remove_roles(role, reason=f"Removed from {ev.title}")
                except discord.HTTPException:
                    pass
        await self._refresh_signup(ev)
        await self._refresh_status(ev)
        await interaction.response.send_message(f"Removed {member.mention}.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Roster(bot))
