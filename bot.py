import asyncio
from io import BytesIO
import os
import re
from typing import Optional
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from PIL import Image, ImageDraw, ImageFont

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# Optional fallback mappings if someone isn't in any shared server:
MANUAL_IDS: dict[str, int] = {}

mongo_client: Optional[AsyncIOMotorClient] = None
lists_col = None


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
    "listcreate": {
        "usage": "`/listcreate <name>`",
        "desc": "Creates a new persistent list in MongoDB without modifying existing lists.",
    },
    "listdelete": {
        "usage": "`/listdelete <list_name>`",
        "desc": "Deletes an existing list from MongoDB.",
    },
    "listadd": {
        "usage": "`/listadd <player_id> <list_name>`",
        "desc": "Adds a Discord user ID (or mention) to a list, skipping duplicates.",
    },
    "listremove": {
        "usage": "`/listremove <list_name>`",
        "desc": "Opens a pop-up dropdown menu so you can pick one or more players to remove from that list.",
    },
    "listsub": {
        "usage": "`/listsub <list_name> <player_id>`",
        "desc": "Subtracts/removes a player from the chosen list by pasting their Discord numeric ID (or mention).",
    },
    "listall": {
        "usage": "`/listall <lists|players>`",
        "desc": "Shows all lists or every unique player across all lists combined (duplicates removed).",
    },
    "list": {
        "usage": "`/list <list_name> <people>`",
        "desc": "Lists everyone in the chosen list, one per line as `<@id> @username`.",
    },
}


def normalize_list_name(name: str) -> str:
    return " ".join(name.strip().lower().split())


def parse_discord_id(raw: str) -> Optional[int]:
    cleaned = raw.strip()
    match = re.fullmatch(r"<?@?!?(\d{15,22})>?", cleaned)
    if match:
        return int(match.group(1))
    return None


async def resolve_username(user_id: int) -> str:
    member_cache = bot.get_user(user_id)
    if member_cache:
        return member_cache.name
    for guild in bot.guilds:
        member = guild.get_member(user_id)
        if member:
            return member.name
    try:
        user = await asyncio.wait_for(bot.fetch_user(user_id), timeout=2.5)
        return user.name
    except Exception:
        return str(user_id)


async def resolve_usernames_bulk(user_ids: list[int]) -> dict[int, str]:
    resolved: dict[int, str] = {}
    missing: list[int] = []

    for uid in user_ids:
        cached = bot.get_user(uid)
        if cached:
            resolved[uid] = cached.name
            continue

        found_name = None
        for guild in bot.guilds:
            member = guild.get_member(uid)
            if member:
                found_name = member.name
                break

        if found_name:
            resolved[uid] = found_name
        else:
            missing.append(uid)

    async def _fetch_one(uid: int) -> tuple[int, str]:
        try:
            user = await asyncio.wait_for(bot.fetch_user(uid), timeout=2.5)
            return uid, user.name
        except Exception:
            return uid, str(uid)

    if missing:
        fetched = await asyncio.gather(*(_fetch_one(uid) for uid in missing))
        for uid, uname in fetched:
            resolved[uid] = uname

    return resolved


async def send_followup_lines(interaction: discord.Interaction, lines: list[str]):
    chunk = ""
    for line in lines:
        candidate = f"{chunk}\n{line}".strip() if chunk else line
        if len(candidate) > 1900:
            await interaction.followup.send(chunk)
            chunk = line
        else:
            chunk = candidate

    if chunk:
        await interaction.followup.send(chunk)


async def list_name_autocomplete(
    _interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if lists_col is None:
        return []
    q = normalize_list_name(current)
    cursor = lists_col.find({}, {"_id": 1}).sort("_id", 1).limit(25)
    names: list[str] = []
    async for doc in cursor:
        name = str(doc["_id"])
        if not q or q in name:
            names.append(name)
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


class RemovePlayersSelect(discord.ui.Select):
    def __init__(self, list_name: str, options: list[discord.SelectOption]):
        self.list_name = list_name
        super().__init__(
            placeholder=f"Select people to remove from '{list_name}'...",
            min_values=1,
            max_values=min(len(options), 25),
            options=options[:25],
        )

    async def callback(self, interaction: discord.Interaction):
        if lists_col is None:
            await interaction.response.send_message(
                "MongoDB is not connected.", ephemeral=True
            )
            return

        ids_to_remove = [int(v) for v in self.values]
        await lists_col.update_one(
            {"_id": self.list_name},
            {"$pull": {"players": {"$in": ids_to_remove}}},
        )

        usernames = await resolve_usernames_bulk(ids_to_remove)
        removed_lines = [
            f"<@{uid}> (@{usernames.get(uid, uid)})" for uid in ids_to_remove
        ]

        await interaction.response.edit_message(
            content=f"Removed from **{self.list_name}**:\n" + "\n".join(removed_lines),
            view=None,
        )


class RemovePlayersView(discord.ui.View):
    def __init__(self, list_name: str, options: list[discord.SelectOption]):
        super().__init__(timeout=120)
        self.add_item(RemovePlayersSelect(list_name, options))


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
    global mongo_client, lists_col
    uri = os.getenv("MANGODB_URI") or os.getenv("MONGODB_URI")
    if uri:
        db_name = os.getenv("MONGODB_DB", "discord_lists")
        mongo_client = AsyncIOMotorClient(uri)
        lists_col = mongo_client[db_name]["lists"]
        # Non-destructive: preserves all existing lists and players.
        await lists_col.create_index("_id")
        print(f"Connected to MongoDB (db={db_name}, collection=lists).", flush=True)
    else:
        print("WARNING: MONGODB_URI is not set; /list* commands will fail.", flush=True)

    await bot.tree.sync()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})", flush=True)


@bot.tree.command(name="listcreate", description="Create a new player list")
@app_commands.describe(name="Name of the list")
async def list_create(interaction: discord.Interaction, name: str):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean = normalize_list_name(name)
    if not clean:
        await interaction.response.send_message("Provide a valid list name.", ephemeral=True)
        return

    existing = await lists_col.find_one({"_id": clean})
    if existing:
        await interaction.response.send_message(
            f"List **{clean}** already exists.", ephemeral=True
        )
        return

    await lists_col.insert_one({"_id": clean, "players": []})
    await interaction.response.send_message(f"Created list **{clean}**.")


@bot.tree.command(name="listdelete", description="Delete an existing list")
@app_commands.describe(list_name="Choose a list to delete")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_delete(interaction: discord.Interaction, list_name: str):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean = normalize_list_name(list_name)
    result = await lists_col.delete_one({"_id": clean})
    if result.deleted_count == 0:
        await interaction.response.send_message(f"List **{clean}** not found.", ephemeral=True)
        return

    await interaction.response.send_message(f"Deleted list **{clean}**.")


@bot.tree.command(name="listadd", description="Add a Discord player ID to a list")
@app_commands.describe(player_id="Player's Discord numeric ID", list_name="Target list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_add(interaction: discord.Interaction, player_id: str, list_name: str):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(player_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID.", ephemeral=True
        )
        return

    clean = normalize_list_name(list_name)
    doc = await lists_col.find_one({"_id": clean})
    if not doc:
        await interaction.response.send_message(
            f"List **{clean}** does not exist. Create it with `/listcreate`.", ephemeral=True
        )
        return

    if uid in doc.get("players", []):
        uname = await resolve_username(uid)
        await interaction.response.send_message(
            f"<@{uid}> (@{uname}) is already in **{clean}**.", ephemeral=True
        )
        return

    await lists_col.update_one({"_id": clean}, {"$addToSet": {"players": uid}})
    uname = await resolve_username(uid)
    await interaction.response.send_message(f"Added <@{uid}> (@{uname}) to **{clean}**.")


@bot.tree.command(name="listremove", description="Open a menu to remove people from a list")
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_remove(interaction: discord.Interaction, list_name: str):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean = normalize_list_name(list_name)
    doc = await lists_col.find_one({"_id": clean})
    if not doc:
        await interaction.response.send_message(f"List **{clean}** not found.", ephemeral=True)
        return

    players: list[int] = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    if not players:
        await interaction.response.send_message(
            f"List **{clean}** has no players to remove.", ephemeral=True
        )
        return

    usernames = await resolve_usernames_bulk(players[:25])
    options: list[discord.SelectOption] = [
        discord.SelectOption(
            label=f"@{usernames.get(uid, uid)}"[:100],
            description=f"ID: {uid}"[:100],
            value=str(uid),
        )
        for uid in players[:25]
    ]

    await interaction.response.send_message(
        f"Choose who to remove from **{clean}**:",
        view=RemovePlayersView(clean, options),
        ephemeral=True,
    )


@bot.tree.command(name="listsub", description="Subtract a player from a list using their Discord ID")
@app_commands.describe(
    list_name="Choose a list",
    player_id="Player's Discord numeric ID (or mention)",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_sub(interaction: discord.Interaction, list_name: str, player_id: str):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean = normalize_list_name(list_name)
    uid = parse_discord_id(player_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID.", ephemeral=True
        )
        return

    doc = await lists_col.find_one({"_id": clean})
    if not doc:
        await interaction.response.send_message(f"List **{clean}** not found.", ephemeral=True)
        return

    players = [int(x) for x in doc.get("players", [])]
    if uid not in players:
        await interaction.response.send_message(
            f"<@{uid}> is not in **{clean}**.", ephemeral=True
        )
        return

    await lists_col.update_one({"_id": clean}, {"$pull": {"players": uid}})
    uname = await resolve_username(uid)
    await interaction.response.send_message(f"Removed <@{uid}> (@{uname}) from **{clean}**.")


@bot.tree.command(name="listall", description="Show all lists or all unique players")
@app_commands.describe(view="Show lists or combined deduplicated players")
@app_commands.choices(
    view=[
        app_commands.Choice(name="lists", value="lists"),
        app_commands.Choice(name="players", value="players"),
    ]
)
async def list_all(interaction: discord.Interaction, view: app_commands.Choice[str]):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    await interaction.response.defer()

    cursor = lists_col.find({}).sort("_id", 1)
    docs = [doc async for doc in cursor]

    if view.value == "lists":
        if not docs:
            await interaction.followup.send("No lists found.")
            return
        lines = [
            f"• **{doc['_id']}** ({len(set(doc.get('players', [])))} players)"
            for doc in docs
        ]
        await send_followup_lines(interaction, lines)
        return

    unique_ids: list[int] = []
    seen: set[int] = set()
    for doc in docs:
        for uid in doc.get("players", []):
            uid_int = int(uid)
            if uid_int not in seen:
                seen.add(uid_int)
                unique_ids.append(uid_int)

    if not unique_ids:
        await interaction.followup.send("No players found across any lists.")
        return

    usernames = await resolve_usernames_bulk(unique_ids)
    lines = [f"<@{uid}> @{usernames.get(uid, uid)}" for uid in unique_ids]
    await send_followup_lines(interaction, lines)


@bot.tree.command(name="list", description="Show everyone in a list with pings and usernames")
@app_commands.describe(list_name="Choose a list", show="Display mode")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    show=[
        app_commands.Choice(name="people", value="people"),
    ]
)
async def list_show(
    interaction: discord.Interaction,
    list_name: str,
    show: app_commands.Choice[str],
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    await interaction.response.defer()

    clean = normalize_list_name(list_name)
    doc = await lists_col.find_one({"_id": clean})
    if not doc:
        await interaction.followup.send(f"List **{clean}** not found.")
        return

    players: list[int] = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    if not players:
        await interaction.followup.send(f"List **{clean}** is empty.")
        return

    usernames = await resolve_usernames_bulk(players)
    lines = [f"<@{uid}> @{usernames.get(uid, uid)}" for uid in players]
    await send_followup_lines(interaction, lines)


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
        key = command_name.lower().lstrip("!/")
        info = TEMPLATE_HELP_INFO.get(key)
        if not info:
            available = ", ".join(f"!{k}" for k in TEMPLATE_HELP_INFO)
            await ctx.reply(
                f"Unknown command `{command_name}`. Available: {available}.",
                delete_after=8,
            )
            return
        prefix = "/" if key.startswith("list") else "!"
        await ctx.reply(f"**{prefix}{key}**\nUsage: {info['usage']}\n{info['desc']}")
        return

    lines = []
    for name, info in TEMPLATE_HELP_INFO.items():
        prefix = "/" if name.startswith("list") else "!"
        lines.append(f"**{prefix}{name}** — {info['usage']}\n{info['desc']}")

    output = "\n\n".join(lines)
    if len(output) <= 1900:
        await ctx.reply(output)
        return

    chunk = ""
    for block in lines:
        candidate = f"{chunk}\n\n{block}".strip()
        if len(candidate) > 1900:
            await ctx.reply(chunk)
            chunk = block
        else:
            chunk = candidate
    if chunk:
        await ctx.reply(chunk)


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
                print("Attempting Discord login...", flush=True)
                await bot.start(token)
                break
            except discord.HTTPException as exc:
                print(f"Discord HTTPException status={exc.status}: {exc}", flush=True)
                if exc.status == 429:
                    print(f"Rate limited by Discord (429). Sleeping {backoff}s...", flush=True)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 900)
                else:
                    await asyncio.sleep(30)
            except Exception as exc:
                print(
                    f"Unexpected login error: {type(exc).__name__}: {exc}", flush=True
                )
                await asyncio.sleep(30)


if __name__ == "__main__":
    asyncio.run(main())
