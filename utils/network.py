"""
utils/network.py
-----------------
Helpers for network-wide moderation actions (/suspend, /ban, /unban).

The "network" is every server the main bot is in. To limit it, set the Railway
variable NETWORK_GUILD_IDS on the worker service to a comma-separated list of
server IDs (for example 123,456,789). Then only those servers - plus the server
the command was used in - are acted on.

IMPORTANT: a network action runs in every server in the network without checking
the moderator's rank THERE. Only run the bot in servers you own/trust, or set
NETWORK_GUILD_IDS.
"""

import os

import discord


def network_guilds(bot, origin: discord.Guild = None) -> list:
    """Every server in the network. `origin` (the server the command was used in)
    is always included."""
    raw = os.getenv("NETWORK_GUILD_IDS", "").replace(" ", "")
    if raw:
        wanted = {int(x) for x in raw.split(",") if x.isdigit()}
        guilds = [g for g in bot.guilds if g.id in wanted]
    else:
        guilds = list(bot.guilds)
    if origin is not None and all(g.id != origin.id for g in guilds):
        guilds.append(origin)
    return guilds


def in_network(bot, guild: discord.Guild) -> bool:
    return any(g.id == guild.id for g in network_guilds(bot))


async def run_in_all(guilds: list, action):
    """Runs `await action(guild)` in each server, one after another.

    `action` may return "skip" when there was nothing to do in that server (for
    example the member isn't there). Returns (done, failed):
      done   - names of servers where the action ran
      failed - (server name, short reason) for servers where it didn't work
    """
    done, failed = [], []
    for guild in guilds:
        try:
            outcome = await action(guild)
        except discord.Forbidden:
            failed.append((guild.name, "I'm missing permission or my role is too low"))
        except discord.HTTPException as e:
            failed.append((guild.name, f"Discord error {e.status}"))
        except Exception as e:
            failed.append((guild.name, type(e).__name__))
        else:
            if outcome != "skip":
                done.append(guild.name)
    return done, failed


def summary(verb: str, done: list, failed: list) -> str:
    """Short text for an embed field, e.g. 'Banned in **4** servers.'"""
    n = len(done)
    text = f"{verb} in **{n}** server{'s' if n != 1 else ''}."
    if failed:
        lines = [f"- {name}: {why}" for name, why in failed]
        text += "\n**Couldn't act in:**\n" + "\n".join(lines)
    return text[:1000]