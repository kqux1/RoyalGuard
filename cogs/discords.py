"""Discords panel: members pick a linked server and the bot adds them."""
import asyncio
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
COLOR = 0x206694

PICK_TEXT = ("Please use the button below to choose which server you would like to join. "
             "You may need to authorize access to join servers if you haven't used this "
             "service in a while.")
AUTH_TEXT = ("Please use the button below to authorize access to join servers as this is "
             "your first time using this service.")


def make_embed(client, title, text):
    embed = discord.Embed(title=title, description=text, color=COLOR)
    embed.set_author(name=client.user.name, icon_url=client.user.display_avatar.url)
    return embed


async def saved_token(user_id):
    doc = await db.db["join_tokens"].find_one({"discord_id": str(user_id)})
    return doc if doc and doc["expires"] > time.time() else None


async def auth_view(user_id):
    state = f"discords:{secrets.token_urlsafe(24)}"
    await db.db["oauth_states"].insert_one({"state": state, "discord_id": str(user_id), "ts": time.time()})
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Authorize", url=f"{BASE}/discords/start?state={state}"))
    return view


class ServerSelect(discord.ui.Select):
    def __init__(self, rows, title):
        super().__init__(placeholder="Select Discord Server", options=[
            discord.SelectOption(label=r["name"][:100], value=str(r["guild_id"]),
                                 description=f"Join the {r['name']} server"[:100])
            for r in rows[:25]])
        self.title = title

    async def callback(self, interaction: discord.Interaction):
        from utils.token_crypto import decrypt_token

        await interaction.response.defer()  # keeps the chosen server showing in the box
        uid, gid = interaction.user.id, int(self.values[0])

        async def say(text):
            await interaction.followup.send(text, ephemeral=True)

        row = await db.db["discord_list"].find_one({"hub_id": interaction.guild_id, "guild_id": gid})
        target = interaction.client.get_guild(gid)
        if not row or not target:
            return await say("That server is no longer available.")
        role_id = row.get("role_id")
        if role_id and not interaction.user.get_role(role_id):
            return await say(f"You need <@&{role_id}> to join that server.")

        saved = await saved_token(uid)
        if saved:
            url = f"https://discord.com/api/v10/guilds/{gid}/members/{uid}"
            headers = {"Authorization": f"Bot {interaction.client.http.token}"}
            async with aiohttp.ClientSession() as s:
                async with s.put(url, headers=headers, json={"access_token": decrypt_token(saved["token"])}) as r:
                    status = r.status
            if status == 201:
                return  # Discord sends its own "added you to the server" DM
            if status == 204:
                return await say(f"You're already in **{target.name}**.")
            if status != 401:
                return await say(f"Couldn't add you (error {status}). You may be banned there, "
                                 "at the server limit, or the bot lacks Create Invite.")
            await db.db["join_tokens"].delete_one({"discord_id": str(uid)})

        await interaction.edit_original_response(
            embed=make_embed(interaction.client, self.title, AUTH_TEXT), view=await auth_view(uid))
        await wait_then_show_picker(interaction, self.title)


async def picker_view(guild_id, title):
    rows = await db.db["discord_list"].find({"hub_id": guild_id}).to_list(25)
    if not rows:
        return None
    view = discord.ui.View(timeout=840)
    view.add_item(ServerSelect(rows, title))
    return view


async def wait_then_show_picker(interaction, title):
    """Swaps the Authorize message for the server picker once the website is done."""
    for _ in range(200):  # about 10 minutes
        await asyncio.sleep(3)
        if await saved_token(interaction.user.id):
            view = await picker_view(interaction.guild_id, title)
            if view:
                try:
                    await interaction.edit_original_response(
                        embed=make_embed(interaction.client, title, PICK_TEXT), view=view)
                except discord.HTTPException:
                    pass
            return


class DiscordsPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Discords Panel", style=discord.ButtonStyle.blurple, custom_id="discords:open")
    async def open(self, interaction: discord.Interaction, button: discord.ui.Button):
        embeds = interaction.message.embeds
        title = embeds[0].title if embeds and embeds[0].title else f"{interaction.guild.name} Discords"
        view = await picker_view(interaction.guild_id, title)
        if not view:
            return await interaction.response.send_message("No servers have been added yet.", ephemeral=True)
        authed = await saved_token(interaction.user.id)
        if not authed:
            view = await auth_view(interaction.user.id)
        await interaction.response.send_message(
            embed=make_embed(interaction.client, title, PICK_TEXT if authed else AUTH_TEXT),
            view=view, ephemeral=True)
        if not authed:
            await wait_then_show_picker(interaction, title)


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
    @app_commands.describe(title="Panel heading, e.g. [ABA] Discords")
    @app_commands.guild_only()
    @require_level(100)
    async def panel(self, interaction: discord.Interaction, title: str = None):
        embed = make_embed(interaction.client, (title or f"{interaction.guild.name} Discords")[:256],
                           "Please use the button to access our Discords Panel.")
        await interaction.channel.send(embed=embed, view=DiscordsPanel())
        await interaction.response.send_message("Panel posted.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(Discords())
    bot.add_view(DiscordsPanel())
