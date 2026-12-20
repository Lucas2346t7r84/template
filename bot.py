import asyncio
from io import BytesIO
import os
import re
from aiohttp import web
import discord
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFont

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Optional fallback mappings if someone isn't in any shared server:
# MANUAL_IDS = {"alice": 111111111111111111}
MANUAL_IDS: dict[str, int] = {}


def _make_unicode_map(
    upper_start: int, lower_start: int, digit_start: int | None = None
) -> dict[int, int]:
    mapping: dict[int, int] = {}
    for i in range(26):
        mapping[ord("A") + i] = upper_start + i
        mapping[ord("a") + i] = lower_start + i
    if digit_start is not None:
        for i in range(10):
            mapping[ord("0") + i] = digit_start + i
    return mapping


UNICODE_FONTS: dict[str, dict[int, int]] = {
    "bold": _make_unicode_map(0x1D400, 0x1D41A, 0x1D7CE),
    "italic": _make_unicode_map(0x1D434, 0x1D44E),
    "bolditalic": _make_unicode_map(0x1D468, 0x1D482),
    "script": _make_unicode_map(0x1D4D0, 0x1D4EA),
    "mono": _make_unicode_map(0x1D670, 0x1D68A, 0x1D7F6),
    "wide": {
        ord(c): 0xFF01 + (ord(c) - 0x21)
        for c in "".join(chr(i) for i in range(0x21, 0x7F))
    },
    "comic": _make_unicode_map(0x1D5D4, 0x1D5EE, 0x1D7EC),
}

# Optional: put real .ttf files inside a fonts/ folder in your GitHub repo
TTF_FONTS: dict[str, str] = {
    "comic sans ms": "fonts/ComicNeue-Regular.ttf",
    "comic sans": "fonts/ComicNeue-Regular.ttf",
    "comic": "fonts/ComicNeue-Regular.ttf",
}

TEMPLATE_HELP_INFO: dict[str, dict[str, str]] = {
    "ft": {
        "usage": "Reply to a message -> `!ft`",
        "desc": "Turns `@username` or `<@ID>` lines into a copyable feedback template with `- ` bullet lines, swapping in `<@ID>` pings when matched from shared servers or `MANUAL_IDS`.",
    },
    "pa": {
        "usage": "Reply to a message -> `!pa`",
        "desc": "Counts how many non-empty lines/people are in the list you replied to.",
    },
    "font": {
        "usage": "Reply to a message -> `!font <style>`",
        "desc": "Converts text into Unicode styles (`bold`, `italic`, `bolditalic`, `script`, `mono`, `wide`, `comic`) or renders a PNG image if a matching `.ttf` file is in `fonts/` (`comic sans ms`, `comic sans`, `comic`).",
    },
}


def build_feedback_template(
    raw_text: str, guilds: list[discord.Guild]
) -> tuple[str, list[str]]:
    user_lookup: dict[str, int] = {
        k.lower().lstrip("@"): v for k, v in MANUAL_IDS.items()
    }

    for guild in guilds:
        for member in guild.members:
            user_lookup[member.name.lower()] = member.id
            user_lookup[member.display_name.lower()] = member.id
            if member.global_name:
                user_lookup[member.global_name.lower()] = member.id

    blocks: list[str] = []
    unresolved: list[str] = []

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
            if uid:
                mention = f"<@{uid}>"
            else:
                mention = f"@{name}"
                unresolved.append(name)
        else:
            continue

        blocks.append(f"{mention}\n- ")

    return "\n\n".join(blocks), unresolved


def count_people(raw_text: str) -> int:
    return sum(1 for line in raw_text.splitlines() if line.strip())


def render_text_image(text: str, font_path: str) -> BytesIO:
    font = ImageFont.truetype(font_path, 42)
    lines = text.splitlines() or [text]

    dummy_img = Image.new("RGBA", (1, 1))
    dummy_draw = ImageDraw.Draw(dummy_img)
    widths = [dummy_draw.textbbox((0, 0), line, font=font)[2] for line in lines]
    max_w = max(widths, default=200)
    line_h = 54

    pad = 24
    img = Image.new(
        "RGBA",
        (max_w + pad * 2, line_h * len(lines) + pad * 2),
        (49, 51, 56, 255),
    )
    draw = ImageDraw.Draw(img)

    y = pad
    for line in lines:
        draw.text((pad, y), line, font=font, fill=(242, 243, 245, 255))
        y += line_h

    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


@bot.event
async def setup_hook():
    await bot.tree.sync()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")


@bot.command(name="ft")
async def feedback_template(ctx: commands.Context):
    if not ctx.message.reference:
        await ctx.reply(
            "Reply to a message with `@username` on each line using `!ft`.",
            delete_after=8,
        )
        return

    replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    template, unresolved = build_feedback_template(replied_msg.content, bot.guilds)

    if not template:
        await ctx.reply(
            "No lines starting with `@` were found in that message.", delete_after=8
        )
        return

    msg = f"```\n{template}\n```"
    if unresolved:
        msg += f"\nNot found as IDs (won't auto-ping): {', '.join(unresolved)}"
    await ctx.reply(msg)


@bot.command(name="pa")
async def people_amount(ctx: commands.Context):
    if not ctx.message.reference:
        await ctx.reply("Reply to a list message with `!pa`.", delete_after=8)
        return

    replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    total = count_people(replied_msg.content)

    if total == 0:
        await ctx.reply("No people found in that message.", delete_after=8)
        return

    label = "person" if total == 1 else "people"
    await ctx.reply(f"{total} {label} in that list.")


@bot.command(name="font")
async def change_font(ctx: commands.Context, *, style: str):
    if not ctx.message.reference:
        await ctx.reply(
            "Reply to a message with `!font <style>` (e.g. `!font bold`, `!font script`, `!font comic sans ms`).",
            delete_after=10,
        )
        return

    replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    text = replied_msg.content.strip()
    if not text:
        await ctx.reply("That message has no text to convert.", delete_after=8)
        return

    key = style.strip().lower()

    ttf_path = TTF_FONTS.get(key)
    if ttf_path and os.path.exists(ttf_path):
        img_buf = render_text_image(text, ttf_path)
        await ctx.reply(file=discord.File(img_buf, filename="font.png"))
        return

    table = UNICODE_FONTS.get(key)
    if table:
        await ctx.reply(text.translate(table))
        return

    if "comic" in key:
        await ctx.reply(text.translate(UNICODE_FONTS["comic"]))
        return

    available = ", ".join(sorted(UNICODE_FONTS.keys()))
    await ctx.reply(
        f"Unknown font `{style}`. Try: {available} (or add a `.ttf` file to `fonts/` for real image rendering).",
        delete_after=10,
    )


@bot.command(name="helptemplate")
async def help_template(ctx: commands.Context, command_name: str | None = None):
    if command_name:
        key = command_name.lower().lstrip("!")
        info = TEMPLATE_HELP_INFO.get(key)
        if not info:
            available = ", ".join(f"!{k}" for k in TEMPLATE_HELP_INFO)
            await ctx.reply(
                f"Unknown command `{command_name}`. Available: {available}.",
                delete_after=8,
            )
            return
        await ctx.reply(f"**!{key}**\nUsage: {info['usage']}\n{info['desc']}")
        return

    lines = [
        f"**!{name}** — {info['usage']}\n{info['desc']}"
        for name, info in TEMPLATE_HELP_INFO.items()
    ]
    await ctx.reply("\n\n".join(lines))


@bot.tree.context_menu(name="Format Feedback")
async def format_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    template, unresolved = build_feedback_template(message.content, bot.guilds)
    if not template:
        await interaction.response.send_message(
            "No lines starting with `@` were found in that message.", ephemeral=True
        )
        return

    msg = f"```\n{template}\n```"
    if unresolved:
        msg += f"\nNot found as IDs (won't auto-ping): {', '.join(unresolved)}"
    await interaction.response.send_message(msg, ephemeral=True)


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

    backoff = 60
    async with bot:
        while True:
            try:
                print("Attempting Discord login...")
                await bot.start(token)
                break
            except discord.HTTPException as exc:
                print(f"Discord HTTPException status={exc.status}: {exc}")
                if exc.status == 429:
                    print(f"Rate limited by Discord (429). Sleeping {backoff}s...")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 900)
                else:
                    await asyncio.sleep(30)
            except Exception as exc:
                print(f"Unexpected login error: {type(exc).__name__}: {exc}")
                await asyncio.sleep(30)


if __name__ == "__main__":
    asyncio.run(main())
