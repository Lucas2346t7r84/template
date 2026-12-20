import asyncio
import os
import re
from aiohttp import web
import discord
from discord.ext import commands

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Optional: add manual fallback mappings here if someone isn't in any shared server:
# MANUAL_IDS = {"alice": 111111111111111111}
MANUAL_IDS: dict[str, int] = {}


def build_feedback_template(raw_text: str, guilds: list[discord.Guild]) -> str:
    user_lookup: dict[str, int] = {k.lower().lstrip("@"): v for k, v in MANUAL_IDS.items()}

    for guild in guilds:
        for member in guild.members:
            user_lookup[member.name.lower()] = member.id
            user_lookup[member.display_name.lower()] = member.id
            if member.global_name:
                user_lookup[member.global_name.lower()] = member.id

    blocks: list[str] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue

        id_match = re.match(r"^<@!?(\d+)>", line)
        if id_match:
            mention = f"<@{id_match.group(1)}>"
        elif line.startswith("@"):
            name = line[1:].strip().split()[0]
            uid = user_lookup.get(name.lower())
            mention = f"<@{uid}>" if uid else f"@{name}"
        else:
            continue

        blocks.append(f"{mention}\n- ")

    return "\n\n".join(blocks)


@bot.event
async def setup_hook():
    await bot.tree.sync()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.command(name="ft")
async def feedback_template(ctx: commands.Context):
    if not ctx.message.reference:
        await ctx.reply("Reply to a message with `@username` on each line using `!ft`.", delete_after=8)
        return

    replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    template = build_feedback_template(replied_msg.content, bot.guilds)

    if not template:
        await ctx.reply("No lines starting with `@` were found in that message.", delete_after=8)
        return

    await ctx.reply(f"```\n{template}\n```")


@bot.tree.context_menu(name="Format Feedback")
async def format_context_menu(interaction: discord.Interaction, message: discord.Message):
    template = build_feedback_template(message.content, bot.guilds)
    if not template:
        await interaction.response.send_message(
            "No lines starting with `@` were found in that message.", ephemeral=True
        )
        return

    await interaction.response.send_message(f"```\n{template}\n```", ephemeral=True)


async def start_health_server():
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="OK")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")

    await start_health_server()
    async with bot:
        await bot.start(token)


if __name__ == "__main__":
    asyncio.run(main())
