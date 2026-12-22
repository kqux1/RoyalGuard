"""grenadier/nuke.py — owner-only guild nuke.

Bans everyone, deletes channels/roles/emojis, then rebuilds spam channels.
Owner is gated by OWNER_ID (env override supported).
"""

import asyncio
import os

import discord
from discord import app_commands
from discord.ext import commands

OWNER_ID = int(os.getenv("OWNER_ID", "1578629939866107917"))

BAN_CONCURRENCY = 10
CHANNEL_CONCURRENCY = 2
ROLE_CONCURRENCY = 2
EMOJI_CONCURRENCY = 3
SPAM_CHANNELS = 100
SPAM_MESSAGES = 10
BULK_BAN_MAX = 100  # hard API cap per bulk_ban call


class Nuke(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ------------------------------------------------------------- helpers
    @staticmethod
    async def _run(factories, limit):
        """Run coroutine factories with a concurrency cap; per-task errors swallowed."""
        sem = asyncio.Semaphore(limit)

        async def worker(factory):
            async with sem:
                try:
                    return await factory()
                except discord.HTTPException:  # covers Forbidden + NotFound
                    return None

        return await asyncio.gather(*(worker(f) for f in factories))

    async def _resolve_guild(self, guild_id):
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            try:
                guild = await self.bot.fetch_guild(guild_id)
            except discord.HTTPException:
                return None
        return guild

    async def _safe_fetch_member(self, guild, user_id):
        try:
            return await guild.fetch_member(user_id)
        except discord.HTTPException:
            return None

    # ------------------------------------------------------------- command
    @commands.hybrid_command(name="nuke", aliases=["nuker"])
    @app_commands.describe(guild_id="Target guild ID. Leave blank to nuke the current server.")
    async def nuke(self, ctx: commands.Context, guild_id: int = None):
        if ctx.author.id != OWNER_ID:
            return await ctx.send("❌ No permission.")

        guild = await self._resolve_guild(guild_id) if guild_id else ctx.guild
        if guild is None:
            return await ctx.send(
                "❌ Server not found, or the bot isn't in it. Pass a guild ID when running this from DMs."
            )

        me = guild.me or await self._safe_fetch_member(guild, self.bot.user.id)
        if me is None:
            return await ctx.send("❌ Couldn't resolve the bot's member object. Retry in a moment.")

        if not me.guild_permissions.administrator:
            return await ctx.send("❌ Bot needs **Administrator** in that guild.")

        # fetch_guild returns a partial guild: channels/roles/members come back empty.
        channels = guild.channels or await guild.fetch_channels()
        roles = guild.roles or await guild.fetch_roles()

        try:
            await ctx.send(f"🚨 Nuking **{guild.name}** — this channel is about to die, watch your DMs.")
        except discord.HTTPException:
            pass

        try:
            await self._ban_all(guild)            # 1. perms still intact
            await self._delete_channels(channels)  # 2. children first, categories last
            await self._delete_roles(roles, me)    # 3. lowest first, never above the bot
            await self._delete_emojis(guild)
            created = await self._rebuild(guild)
        except Exception as exc:
            try:
                await ctx.author.send(f"💥 Nuke on `{guild.name}` died: `{exc!r}`")
            except discord.HTTPException:
                pass
            raise

        report = f"✅ **Nuke complete** on `{guild.name}` (`{guild.id}`) — {len(created)} channels rebuilt."
        try:
            await ctx.author.send(report)
        except discord.HTTPException:
            if created:
                try:
                    await created[0].send(report)
                except discord.HTTPException:
                    pass

    @commands.hybrid_command(name="nukecheck")
    async def nukecheck(self, ctx: commands.Context):
        if ctx.author.id != OWNER_ID:
            return await ctx.send("❌ No permission.")
        if ctx.guild is None:
            return await ctx.send("❌ Run this in a server.")

        me = ctx.guild.me
        admin = me.guild_permissions.administrator if me else False
        await ctx.send(
            f"bot: `{self.bot.user}`\n"
            f"guild: `{ctx.guild.name}`\n"
            f"admin: `{admin}`\n"
            f"members intent: `{self.bot.intents.members}`\n"
            f"message content intent: `{self.bot.intents.message_content}`\n"
            f"cached members: `{len(ctx.guild.members)}`"
        )

    # ------------------------------------------------------------- phases
    async def _ban_all(self, guild):
        skip = {self.bot.user.id, OWNER_ID}

        if guild.members:
            members = [m for m in guild.members if m.id not in skip]
        else:
            try:
                await guild.chunk()  # populate the cache; needs members intent
            except (discord.HTTPException, discord.ClientException):
                pass

            if guild.members:
                members = [m for m in guild.members if m.id not in skip]
            else:
                # partial guild or chunk refused: pull the list directly
                members = [m async for m in guild.fetch_members(limit=None) if m.id not in skip]

        members.sort(key=lambda m: m.top_role.position)  # low hierarchy first

        for i in range(0, len(members), BULK_BAN_MAX):
            batch = members[i:i + BULK_BAN_MAX]
            try:
                # returns the snowflakes it couldn't ban (above the bot, etc.)
                failed = await guild.bulk_ban(batch, reason="Nuke", delete_message_seconds=604800)
            except discord.HTTPException:
                failed = batch

            failed_ids = {s.id for s in failed}
            retry = [m for m in batch if m.id in failed_ids]
            if retry:
                await self._run(
                    [(lambda m=m: m.ban(reason="Nuke", delete_message_seconds=604800)) for m in retry],
                    BAN_CONCURRENCY,
                )

    async def _delete_channels(self, channels):
        ordered = sorted(channels, key=lambda c: isinstance(c, discord.CategoryChannel))
        await self._run([(lambda c=c: c.delete(reason="Nuke")) for c in ordered], CHANNEL_CONCURRENCY)

    async def _delete_roles(self, roles, me):
        targets = [
            r for r in roles
            if not r.is_default() and not r.managed and me.top_role > r
        ]
        targets.sort(key=lambda r: r.position)  # lowest first
        await self._run([(lambda r=r: r.delete(reason="Nuke")) for r in targets], ROLE_CONCURRENCY)

    async def _delete_emojis(self, guild):
        targets = [*guild.emojis, *guild.stickers]
        await self._run([(lambda e=e: e.delete(reason="Nuke")) for e in targets], EMOJI_CONCURRENCY)

    async def _rebuild(self, guild):
        created = []
        sem = asyncio.Semaphore(CHANNEL_CONCURRENCY)

        async def make(i):
            async with sem:
                try:
                    ch = await guild.create_text_channel(f"nuked-{i}", reason="Nuke")
                except discord.HTTPException:
                    return
                created.append(ch)
                await self._run(
                    [(lambda: ch.send("@everyone get nuked")) for _ in range(SPAM_MESSAGES)], 3
                )

        await asyncio.gather(*(make(i) for i in range(SPAM_CHANNELS)))

        if not created:  # total failure fallback
            try:
                created.append(await guild.create_text_channel("nuked", reason="Nuke"))
            except discord.HTTPException:
                pass
        return created


async def setup(bot):
    await bot.add_cog(Nuke(bot))
