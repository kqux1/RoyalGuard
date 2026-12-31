"""Discords panel: members pick a linked server and the bot adds them."""
import os
import secrets
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from database.mongodb import db
from utils.permissions import require_level

BASE = os.getenv("WEBSITE_BASE_URL", "").rstrip("/")


class ServerSelect(discord.ui.Select):
    def __init__(self, rows):
        super().__init__(placeholder="Select Discord Server", options=[
            discord.SelectOption(label=r["name"][:100], value=str(r["guild_id"]),
                                 description=f"Join the {r['name']} server"[:100])
            for r in rows[:25]])

    async def callback(self, interaction: discord.Interaction):
        from utils.token_crypto import decrypt_token

        await interaction.response.defer(ephemeral=True, thinking=True)
        uid, gid = interaction.user.id, int(self.values[0])
        row = await db.db["discord_list"].find_one({"hub_id": interaction.guild_id, "guild_id": gid})
        target = interaction.client.get_guild(gid)
        if not row or not target:
            return await interaction.followup.send("That server is no longer available.", ephemeral=True)
        role_id = row.get("role_id")
        if role_id and not interaction.user.get_role(role_id):
            return await interaction.followup.send(f"You need <@&{role_id}> to join that server.", ephemeral=True)

        saved = await db.db["join_tokens"].find_one({"discord_id": str(uid)})
        if saved and saved["expires"] > time.time():
            url = f"https://discord.com/api/v10/guilds/{gid}/members/{uid}"
            headers = {"Authorization": f"Bot {interaction.client.http.token}"}
            async with aiohttp.ClientSession() as s:
                async with s.put(url, headers=headers, json={"access_token": decrypt_token(saved["token"])}) as r:
                    status = r.status
            if status == 201:
                return await interaction.followup.send(f"Added you to **{target.name}**.", ephemeral=True)
            if status == 204:
                return await interaction.followup.send(f"You're already in **{target.name}**.", ephemeral=True)
            if status != 401:  # 401 = token revoked, fall through and re-authorise
                return await interaction.followup.send(
                    f"Couldn't add you (error {status}). You may be banned there, at the server limit, "
                    "or the bot lacks Create Invite.", ephemeral=True)

        state = f"discords:{secrets.token_urlsafe(24)}"
        await db.db["oauth_states"].insert_one({"state": state, "discord_id": str(uid), "ts": time.time()})
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Authorise", url=f"{BASE}/discords/start?state={state}"))
        await interaction.followup.send("Authorise first, then pick the server again.", view=view, ephemeral=True)


class DiscordsPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Discords Panel", style=discord.ButtonStyle.blurple, custom_id="discords:open")
    async def open(self, interaction: discord.Interaction, button: discord.ui.Button):
        rows = await db.db["discord_list"].find({"hub_id": interaction.guild_id}).to_list(25)
        if not rows:
            return await interaction.response.send_message("No servers have been added yet.", ephemeral=True)
        view = discord.ui.View(timeout=300)
        view.add_item(ServerSelect(rows))
        await interaction.response.send_message(
            "Choose which server you'd like to join. You may need to authorise "
            "if you haven't used this in a while.", view=view, ephemeral=True)


class Discords(commands.GroupCog, group_name="discords"):
    @app_commands.command(description="Add a server to this server's Discords panel")
    @app_commands.guild_only()
    @require_level(100)
    async def add(self, interaction: discord.Interaction, server_id: str, required_role: discord.Role = None):
        target = interaction.client.get_guild(int(server_id)) if server_id.isdigit() else None
        member = None
        if target:
            try:
                member = await target.fetch_member(interaction.user.id)
            except discord.HTTPException:
                pass
        if not member or not member.guild_permissions.administrator:
            return await interaction.response.send_message(
                "The bot must be in that server and you must be an administrator there.", ephemeral=True)
        await db.db["discord_list"].update_one(
            {"hub_id": interaction.guild_id, "guild_id": target.id},
            {"$set": {"name": target.name, "role_id": required_role.id if required_role else None}},
            upsert=True)
        await interaction.response.send_message(f"Added **{target.name}**.", ephemeral=True)

    @app_commands.command(description="Remove a server from the panel")
    @app_commands.guild_only()
    @require_level(100)
    async def remove(self, interaction: discord.Interaction, server_id: str):
        n = 0
        if server_id.isdigit():
            n = (await db.db["discord_list"].delete_one(
                {"hub_id": interaction.guild_id, "guild_id": int(server_id)})).deleted_count
        await interaction.response.send_message("Removed." if n else "Not on the list.", ephemeral=True)

    @app_commands.command(description="Post the Discords panel here")
    @app_commands.guild_only()
    @require_level(100)
    async def panel(self, interaction: discord.Interaction):
        embed = discord.Embed(title=f"{interaction.guild.name} Discords",
                              description="Press the button below to access our Discords Panel.",
                              color=0x206694)
        await interaction.channel.send(embed=embed, view=DiscordsPanel())
        await interaction.response.send_message("Panel posted.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Discords())
    bot.add_view(DiscordsPanel())
