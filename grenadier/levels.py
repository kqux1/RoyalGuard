"""grenadier/levels.py — chat levels for Grenadier Bot.

Members earn XP for chatting; XP turns into levels.

/rank [member]                     show level, XP progress and server position
/leaderboard                       top 10 chatters in this server
/levelset channel [channel]        where level-ups are announced (leave empty = the channel they chatted in)
/levelset reward-add level role    give a role when someone reaches a level
/levelset reward-remove level      remove a level reward
/levelset rewards                  list the level rewards
/levelset reset member             wipe one member's XP
(/levelset needs the Manage Server permission.)

How it works:
  * Each member earns 15-25 XP for a message, at most once every 60 seconds (spam does nothing).
  * XP needed to go from level L to L+1 is 5*L^2 + 50*L + 100 (the same curve many level bots use).
  * Level rewards stack: reaching level 10 keeps the level 5 role too.
  * The bot does not read message text (no Message Content intent), it only counts messages.
  * Data lives in MongoDB (env var MONGODB_URI, database GRENADIER_DB_NAME or "grenadier").
"""

import os
import random
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument

COLOR = 0xC0392B
XP_MIN = 15
XP_MAX = 25
COOLDOWN_SECONDS = 60
BAR_LENGTH = 16


def xp_for_level(level: int) -> int:
    """XP needed to go from `level` to `level + 1`."""
    return 5 * level ** 2 + 50 * level + 100


def level_from_xp(total_xp: int):
    """(level, xp into this level, xp needed for the next level)."""
    level = 0
    remaining = max(0, int(total_xp))
    while remaining >= xp_for_level(level):
        remaining -= xp_for_level(level)
        level += 1
    return level, remaining, xp_for_level(level)


def progress_bar(done: int, total: int) -> str:
    filled = int(BAR_LENGTH * done / total) if total else 0
    return "█" * filled + "░" * (BAR_LENGTH - filled)


class Levels(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.client = None
        self.levels = None   # collection: one document per (guild, member)
        self.config = None   # collection: one document per guild
        self._last = {}      # (guild_id, user_id) -> time of the last XP award

    async def cog_load(self):
        uri = os.getenv("MONGODB_URI")
        if not uri:
            raise RuntimeError("MONGODB_URI is not set - levels need a database.")
        self.client = AsyncIOMotorClient(uri)
        database = self.client[os.getenv("GRENADIER_DB_NAME", "grenadier")]
        self.levels = database["levels"]
        self.config = database["level_config"]
        await self.levels.create_index([("guild_id", 1), ("user_id", 1)], unique=True)
        await self.levels.create_index([("guild_id", 1), ("xp", -1)])

    async def cog_unload(self):
        if self.client is not None:
            self.client.close()

    # ------------------------------------------------------------------ #
    # Earning XP
    # ------------------------------------------------------------------ #

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None or self.levels is None:
            return

        key = (message.guild.id, message.author.id)
        now = time.time()
        if now - self._last.get(key, 0) < COOLDOWN_SECONDS:
            return
        self._last[key] = now

        gain = random.randint(XP_MIN, XP_MAX)
        try:
            doc = await self.levels.find_one_and_update(
                {"guild_id": message.guild.id, "user_id": message.author.id},
                {"$inc": {"xp": gain}, "$set": {"updated_at": now}, "$setOnInsert": {"level": 0}},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except Exception as e:
            print(f"[GRENADIER LEVELS] could not save XP: {type(e).__name__}: {e}")
            return

        new_level, _, _ = level_from_xp(doc["xp"])
        if new_level > doc.get("level", 0):
            await self.levels.update_one(
                {"guild_id": message.guild.id, "user_id": message.author.id},
                {"$set": {"level": new_level}},
            )
            await self._level_up(message, new_level)

    async def _level_up(self, message: discord.Message, new_level: int):
        guild = message.guild
        member = message.author
        config = await self.config.find_one({"_id": guild.id}) or {}

        granted = []
        for level_text, role_id in sorted(config.get("rewards", {}).items(), key=lambda item: int(item[0])):
            if int(level_text) > new_level:
                continue
            role = guild.get_role(int(role_id))
            if role is not None and role not in member.roles:
                try:
                    await member.add_roles(role, reason=f"Reached level {level_text}")
                    granted.append(role)
                except discord.HTTPException:
                    pass   # missing permission or role above mine

        text = f"{member.mention} just reached **level {new_level}**!"
        if granted:
            text += "\nNew role: " + ", ".join(role.mention for role in granted)
        embed = discord.Embed(title="Level Up!", description=text, color=COLOR)
        embed.set_thumbnail(url=member.display_avatar.url)

        channel = guild.get_channel(config.get("announce_channel_id") or 0) or message.channel
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------ #
    # Commands
    # ------------------------------------------------------------------ #

    @app_commands.command(name="rank", description="Show your level (or someone else's).")
    @app_commands.describe(member="Whose level to show (default: you)")
    @app_commands.guild_only()
    async def rank(self, interaction: discord.Interaction, member: Optional[discord.Member] = None):
        member = member or interaction.user
        if member.bot:
            return await interaction.response.send_message("Bots don't earn XP.", ephemeral=True)

        doc = await self.levels.find_one({"guild_id": interaction.guild.id, "user_id": member.id}) or {}
        xp = int(doc.get("xp", 0))
        level, into, needed = level_from_xp(xp)
        position = await self.levels.count_documents({"guild_id": interaction.guild.id, "xp": {"$gt": xp}}) + 1

        embed = discord.Embed(title=member.display_name, color=COLOR)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(name="Level", value=str(level))
        embed.add_field(name="Rank", value=f"#{position}" if xp else "Unranked")
        embed.add_field(name="Total XP", value=f"{xp:,}")
        embed.add_field(
            name=f"Progress to level {level + 1}",
            value=f"`{progress_bar(into, needed)}`\n{into:,} / {needed:,} XP",
            inline=False,
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="leaderboard", description="Show the top chatters in this server.")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction):
        docs = await self.levels.find({"guild_id": interaction.guild.id}).sort("xp", -1).to_list(length=10)
        if not docs:
            return await interaction.response.send_message("Nobody has earned XP yet. Start chatting!", ephemeral=True)

        lines = []
        for position, doc in enumerate(docs, start=1):
            level, _, _ = level_from_xp(doc["xp"])
            lines.append(f"`{position}.` <@{doc['user_id']}> - level **{level}** ({int(doc['xp']):,} XP)")
        embed = discord.Embed(title=f"{interaction.guild.name} leaderboard", description="\n".join(lines), color=COLOR)
        await interaction.response.send_message(embed=embed)

    # ---- admin settings ----

    levelset = app_commands.Group(
        name="levelset",
        description="Configure levels (needs Manage Server).",
        default_permissions=discord.Permissions(manage_guild=True),
        guild_only=True,
    )

    @levelset.command(name="channel", description="Where level-up messages are posted (leave empty to use the channel they chat in).")
    @app_commands.describe(channel="The announcement channel, or empty to clear it")
    async def levelset_channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
        if channel is None:
            await self.config.update_one({"_id": interaction.guild.id}, {"$unset": {"announce_channel_id": ""}}, upsert=True)
            text = "Level-ups will be announced in the channel where the member chatted."
        else:
            await self.config.update_one({"_id": interaction.guild.id}, {"$set": {"announce_channel_id": channel.id}}, upsert=True)
            text = f"Level-ups will be announced in {channel.mention}."
        await interaction.response.send_message(text, ephemeral=True)

    @levelset.command(name="reward-add", description="Give a role when members reach a level.")
    @app_commands.describe(level="The level that unlocks the role", role="The role to give")
    async def levelset_reward_add(self, interaction: discord.Interaction, level: app_commands.Range[int, 1, 1000], role: discord.Role):
        guild = interaction.guild
        if role.is_default() or role.managed:
            return await interaction.response.send_message("I can't hand out that role.", ephemeral=True)
        if role >= guild.me.top_role:
            return await interaction.response.send_message(
                "That role is above my highest role, so I can't give it. Move my role higher in Server Settings > Roles.",
                ephemeral=True,
            )
        await self.config.update_one({"_id": guild.id}, {"$set": {f"rewards.{level}": role.id}}, upsert=True)
        await interaction.response.send_message(f"Members who reach **level {level}** will get {role.mention}.", ephemeral=True)

    @levelset.command(name="reward-remove", description="Remove a level reward.")
    @app_commands.describe(level="The level whose reward should be removed")
    async def levelset_reward_remove(self, interaction: discord.Interaction, level: app_commands.Range[int, 1, 1000]):
        result = await self.config.update_one({"_id": interaction.guild.id}, {"$unset": {f"rewards.{level}": ""}})
        if result.modified_count:
            await interaction.response.send_message(f"Removed the level {level} reward.", ephemeral=True)
        else:
            await interaction.response.send_message(f"There's no reward for level {level}.", ephemeral=True)

    @levelset.command(name="rewards", description="List the level rewards.")
    async def levelset_rewards(self, interaction: discord.Interaction):
        config = await self.config.find_one({"_id": interaction.guild.id}) or {}
        rewards = config.get("rewards", {})
        if not rewards:
            return await interaction.response.send_message("No level rewards yet. Add one with `/levelset reward-add`.", ephemeral=True)
        lines = [f"Level **{level}** → <@&{role_id}>" for level, role_id in sorted(rewards.items(), key=lambda item: int(item[0]))]
        await interaction.response.send_message(embed=discord.Embed(title="Level rewards", description="\n".join(lines), color=COLOR), ephemeral=True)

    @levelset.command(name="reset", description="Wipe one member's XP.")
    @app_commands.describe(member="The member to reset")
    async def levelset_reset(self, interaction: discord.Interaction, member: discord.Member):
        result = await self.levels.delete_one({"guild_id": interaction.guild.id, "user_id": member.id})
        if result.deleted_count:
            await interaction.response.send_message(f"Reset {member.mention}'s XP. (Roles they already earned stay.)", ephemeral=True)
        else:
            await interaction.response.send_message(f"{member.mention} has no XP yet.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Levels(bot))