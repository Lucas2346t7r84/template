import ast
import asyncio
from io import BytesIO
import operator
import os
import random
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

DM_CONTEXTS = app_commands.AppCommandContext(
    guild=True, dm_channel=True, private_channel=True
)
DM_INSTALLS = app_commands.AppInstallationType(guild=True, user=True)


def dm_enabled():
    def decorator(cmd):
        cmd.allowed_contexts = DM_CONTEXTS
        cmd.installation_types = DM_INSTALLS
        return cmd

    return decorator


# Optional fallback mappings if someone isn't in any shared server:
MANUAL_IDS: dict[str, int] = {}

# Only members with this role ID in a guild shared with the bot can modify lists/format feedback:
ALLOWED_MODIFY_ROLE_ID = 1584370629547917403

# Commands shown to users without ALLOWED_MODIFY_ROLE_ID in !helptemplate / /helptemplate:
PUBLIC_HELP_COMMANDS = (
    "ft",
    "pa",
    "font",
    "math",
    "listall",
    "list",
    "listpick",
    "helptemplate",
)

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
        "usage": "Reply -> `!ft` or `/ft <text>` (or Apps -> Format Feedback)",
        "desc": f"Turns `@username` or `<@ID>` lines into a copyable feedback template. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "pa": {
        "usage": "Reply -> `!pa [all|no_extras]` or `/pa <mode> <text>` (or Apps menu)",
        "desc": "Counts pings/people in a message. `all` counts every ping/entry; `no_extras` ignores duplicate pings.",
    },
    "font": {
        "usage": "Reply -> `!font <style>` or `/font <style> <text>`",
        "desc": "Converts text into Unicode styles (`bold`, `italic`, `bolditalic`, `script`, `mono`, `wide`, `comic`) or PNG image.",
    },
    "math": {
        "usage": "`/math 1+1` or `!math 1+1`",
        "desc": "Anyone can use: evaluates math with PEMDAS (supports `x`, `*`, `/`, `^`, and parentheses).",
    },
    "helptemplate": {
        "usage": "`!helptemplate [command]` or `/helptemplate [command]`",
        "desc": "Shows available commands (filtered by role unless you have the modify role).",
    },
    "listcreate": {
        "usage": "`/listcreate <name>`",
        "desc": f"Creates a new persistent list in MongoDB with capitals preserved. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listrename": {
        "usage": "`/listrename <list_name> <new_name>`",
        "desc": f"Renames an existing list while keeping its players. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listdelete": {
        "usage": "`/listdelete <list_name>`",
        "desc": f"Deletes an existing list from MongoDB. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listadd": {
        "usage": "`/listadd <player_id> <list_name>`",
        "desc": f"Adds a Discord user ID (or mention) to a list. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listremove": {
        "usage": "`/listremove <list_name>`",
        "desc": f"Opens a pop-up dropdown menu to remove players. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listsub": {
        "usage": "`/listsub <list_name> <player_id>`",
        "desc": f"Subtracts/removes a player by Discord ID. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listall": {
        "usage": "`/listall <lists|players> [ping]`",
        "desc": "Anyone can use: shows all lists or unique players across all lists.",
    },
    "list": {
        "usage": "`/list <list_name> <people> [ping]`",
        "desc": "Anyone can use: lists everyone in the chosen list as `<@id> @username`.",
    },
    "listpick": {
        "usage": "`/listpick <list_name|all> <quantity> [ping]`",
        "desc": "Anyone can use: randomly picks `quantity` unique people from a list or `all` (deduplicated, no extra odds), with optional ping toggle.",
    },
}

_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def normalize_math_expr(expr: str) -> str:
    cleaned = expr.strip()
    cleaned = cleaned.replace("×", "*").replace("÷", "/")
    cleaned = re.sub(r"(?<=[0-9\)])\s*[xX]\s*(?=[0-9\(])", "*", cleaned)
    cleaned = re.sub(r"(?<=[0-9\)])\s*\(", "*(", cleaned)
    cleaned = re.sub(r"\)\s*(?=[0-9\(])", ")*", cleaned)
    cleaned = cleaned.replace("^", "**")
    return cleaned


def _eval_ast_node(node: ast.AST) -> float:
    if isinstance(node, ast.Expression):
        return _eval_ast_node(node.body)
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    ):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        val = _eval_ast_node(node.operand)
        return _UNARY_OPS[type(node.op)](val)
    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left = _eval_ast_node(node.left)
        right = _eval_ast_node(node.right)
        if isinstance(node.op, ast.Pow) and (abs(left) > 1e6 or abs(right) > 1000):
            raise ValueError("Exponent is too large.")
        if isinstance(node.op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            raise ZeroDivisionError("Cannot divide by zero.")
        result = _BIN_OPS[type(node.op)](left, right)
        if isinstance(result, complex) or abs(result) == float("inf"):
            raise ValueError("Result is out of range.")
        return float(result)
    raise ValueError("Unsupported math syntax.")


def evaluate_pemdas(expr: str) -> tuple[str, str]:
    normalized = normalize_math_expr(expr)
    if not normalized:
        raise ValueError("Enter a math expression.")
    if len(normalized) > 200:
        raise ValueError("Expression is too long.")
    tree = ast.parse(normalized, mode="eval")
    value = _eval_ast_node(tree)
    if value.is_integer() and abs(value) < 1e15:
        formatted = str(int(value))
    else:
        formatted = f"{value:.10g}"
    return normalized, formatted


async def has_modify_role(user: discord.abc.User, guild: Optional[discord.Guild] = None) -> bool:
    guilds_to_check: list[discord.Guild] = []
    if guild is not None:
        guilds_to_check.append(guild)
    for g in bot.guilds:
        if g not in guilds_to_check:
            guilds_to_check.append(g)

    for g in guilds_to_check:
        member = g.get_member(user.id)
        if member is None:
            try:
                member = await asyncio.wait_for(g.fetch_member(user.id), timeout=2.0)
            except Exception:
                member = None
        if member and any(role.id == ALLOWED_MODIFY_ROLE_ID for role in member.roles):
            return True

    return False


def normalize_list_name(name: str) -> str:
    """Preserves casing while collapsing extra whitespace."""
    return " ".join(name.strip().split())


def normalize_list_key(name: str) -> str:
    """Case-insensitive lookup key for matching existing lists."""
    return normalize_list_name(name).lower()


def display_list_name(doc: dict) -> str:
    name = doc.get("name")
    if isinstance(name, str) and name.strip():
        return normalize_list_name(name)
    return str(doc["_id"])


async def find_list_doc(name: str, projection: Optional[dict] = None) -> Optional[dict]:
    if lists_col is None:
        return None
    clean = normalize_list_name(name)
    key = normalize_list_key(clean)

    doc = await lists_col.find_one({"_id": clean}, projection)
    if doc:
        return doc

    doc = await lists_col.find_one({"key": key}, projection)
    if doc:
        return doc

    return await lists_col.find_one({"_id": key}, projection)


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


def mentions_policy(ping: bool) -> discord.AllowedMentions:
    if ping:
        return discord.AllowedMentions(users=True, roles=False, everyone=False)
    return discord.AllowedMentions.none()


async def send_followup_lines(
    interaction: discord.Interaction,
    lines: list[str],
    ping: bool = True,
):
    allowed = mentions_policy(ping)
    chunk = ""
    for line in lines:
        candidate = f"{chunk}\n{line}".strip() if chunk else line
        if len(candidate) > 1900:
            await interaction.followup.send(chunk, allowed_mentions=allowed)
            chunk = line
        else:
            chunk = candidate

    if chunk:
        await interaction.followup.send(chunk, allowed_mentions=allowed)


async def list_name_autocomplete(
    _interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if lists_col is None:
        return []
    q = normalize_list_key(current)
    cursor = lists_col.find({}, {"_id": 1, "name": 1, "key": 1}).limit(100)
    names: list[str] = []
    async for doc in cursor:
        label = display_list_name(doc)
        key = str(doc.get("key") or normalize_list_key(label))
        if not q or q in key:
            names.append(label)
    names.sort(key=lambda s: s.lower())
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]


async def list_pick_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    q = normalize_list_key(current)
    choices: list[app_commands.Choice[str]] = []
    if not q or q in "all":
        choices.append(app_commands.Choice(name="all (unique across all lists)", value="all"))
    rest = await list_name_autocomplete(interaction, current)
    for c in rest:
        if len(choices) >= 25:
            break
        choices.append(c)
    return choices[:25]


async def help_command_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    can_view_all = await has_modify_role(interaction.user, interaction.guild)
    allowed = (
        list(TEMPLATE_HELP_INFO.keys())
        if can_view_all
        else [k for k in PUBLIC_HELP_COMMANDS if k in TEMPLATE_HELP_INFO]
    )
    q = current.strip().lower().lstrip("!/")
    matches = [k for k in allowed if not q or q in k]
    return [app_commands.Choice(name=k, value=k) for k in matches[:25]]


class RemovePlayersSelect(discord.ui.Select):
    def __init__(self, doc_id, list_label: str, options: list[discord.SelectOption]):
        self.doc_id = doc_id
        self.list_label = list_label
        super().__init__(
            placeholder=f"Select people to remove from '{list_label}'...",
            min_values=1,
            max_values=min(len(options), 25),
            options=options[:25],
        )

    async def callback(self, interaction: discord.Interaction):
        if not await has_modify_role(interaction.user, interaction.guild):
            await interaction.response.send_message(
                "You don't have the required role to modify lists.", ephemeral=True
            )
            return

        if lists_col is None:
            await interaction.response.send_message(
                "MongoDB is not connected.", ephemeral=True
            )
            return

        ids_to_remove = [int(v) for v in self.values]
        await lists_col.update_one(
            {"_id": self.doc_id},
            {"$pull": {"players": {"$in": ids_to_remove}}},
        )

        usernames = await resolve_usernames_bulk(ids_to_remove)
        removed_lines = [
            f"<@{uid}> (@{usernames.get(uid, uid)})" for uid in ids_to_remove
        ]

        await interaction.response.edit_message(
            content=f"Removed from **{self.list_label}**:\n" + "\n".join(removed_lines),
            allowed_mentions=discord.AllowedMentions.none(),
            view=None,
        )


class RemovePlayersView(discord.ui.View):
    def __init__(self, doc_id, list_label: str, options: list[discord.SelectOption]):
        super().__init__(timeout=120)
        self.add_item(RemovePlayersSelect(doc_id, list_label, options))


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


def count_people_mode(raw_text: str, mode: str = "all") -> tuple[int, str]:
    normalized_mode = (
        "no_extras"
        if mode.strip().lower() in ("no_extras", "no extras", "unique", "dedup")
        else "all"
    )
    mentions = re.findall(r"<@!?(\d{15,22})>", raw_text)

    if mentions:
        if normalized_mode == "all":
            return len(mentions), "all"
        return len(set(mentions)), "no_extras"

    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if normalized_mode == "all":
        return len(lines), "all"

    seen: set[str] = set()
    for line in lines:
        seen.add(re.sub(r"\s+", " ", line.lower()))
    return len(seen), "no_extras"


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


async def _convert_font_payload(style: str, text: str):
    key = style.strip().lower()
    ttf_path = TTF_FONTS.get(key)
    if ttf_path and os.path.exists(ttf_path):
        return ("image", render_text_image(text, ttf_path))
    table = UNICODE_FONTS.get(key)
    if table:
        return ("text", text.translate(table))
    if "comic" in key:
        return ("text", text.translate(UNICODE_FONTS["comic"]))
    return (None, None)


async def build_help_response(
    user: discord.abc.User,
    guild: Optional[discord.Guild],
    command_name: Optional[str] = None,
) -> tuple[Optional[str], list[str]]:
    can_view_all = await has_modify_role(user, guild)
    allowed_names = (
        list(TEMPLATE_HELP_INFO.keys())
        if can_view_all
        else [k for k in PUBLIC_HELP_COMMANDS if k in TEMPLATE_HELP_INFO]
    )
    slash_cmds = {"pa", "font", "ft", "math", "helptemplate"}

    if command_name:
        key = command_name.lower().lstrip("!/")
        info = TEMPLATE_HELP_INFO.get(key)
        if not info or key not in allowed_names:
            available = ", ".join(
                f"{'/' if k.startswith('list') or k in slash_cmds else '!'}{k}"
                for k in allowed_names
            )
            return (
                f"Unknown or unavailable command `{command_name}`. Available: {available}.",
                [],
            )
        prefix = "/" if key.startswith("list") or key in slash_cmds else "!"
        return (f"**{prefix}{key}**\nUsage: {info['usage']}\n{info['desc']}", [])

    lines: list[str] = []
    for name in allowed_names:
        info = TEMPLATE_HELP_INFO[name]
        prefix = "/" if name.startswith("list") or name in slash_cmds else "!"
        lines.append(f"**{prefix}{name}** — {info['usage']}\n{info['desc']}")
    return (None, lines)


@bot.event
async def setup_hook():
    global mongo_client, lists_col
    uri = os.getenv("MANGODB_URI") or os.getenv("MONGODB_URI")
    if uri:
        db_name = os.getenv("MONGODB_DB", "discord_lists")
        mongo_client = AsyncIOMotorClient(uri)
        lists_col = mongo_client[db_name]["lists"]
        await lists_col.create_index("_id")
        await lists_col.create_index("key")
        print(f"Connected to MongoDB (db={db_name}, collection=lists).", flush=True)
    else:
        print("WARNING: MONGODB_URI is not set; /list* commands will fail.", flush=True)

    await bot.tree.sync()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})", flush=True)


@bot.tree.command(name="listcreate", description="Create a new player list")
@dm_enabled()
@app_commands.describe(name="Name of the list (capitals allowed)")
async def list_create(interaction: discord.Interaction, name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to create lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean = normalize_list_name(name)
    key = normalize_list_key(clean)
    if not clean:
        await interaction.response.send_message("Provide a valid list name.", ephemeral=True)
        return

    existing = await find_list_doc(clean, {"_id": 1, "name": 1})
    if existing:
        await interaction.response.send_message(
            f"List **{display_list_name(existing)}** already exists.", ephemeral=True
        )
        return

    await lists_col.insert_one({"_id": clean, "name": clean, "key": key, "players": []})
    await interaction.response.send_message(f"Created list **{clean}**.")


@bot.tree.command(name="listrename", description="Rename an existing list while keeping its players")
@dm_enabled()
@app_commands.describe(list_name="Current list", new_name="New name (capitals allowed)")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_rename(interaction: discord.Interaction, list_name: str, new_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to rename lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    clean_new = normalize_list_name(new_name)
    new_key = normalize_list_key(clean_new)
    if not clean_new:
        await interaction.response.send_message("Provide a valid new name.", ephemeral=True)
        return

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    old_label = display_list_name(doc)
    conflict = await find_list_doc(clean_new, {"_id": 1})
    if conflict and conflict["_id"] != doc["_id"]:
        await interaction.response.send_message(
            f"A list named **{clean_new}** already exists.", ephemeral=True
        )
        return

    players = doc.get("players", [])
    await lists_col.insert_one(
        {"_id": clean_new, "name": clean_new, "key": new_key, "players": players}
    )
    await lists_col.delete_one({"_id": doc["_id"]})
    await interaction.response.send_message(
        f"Renamed list **{old_label}** to **{clean_new}**."
    )


@bot.tree.command(name="listdelete", description="Delete an existing list")
@dm_enabled()
@app_commands.describe(list_name="Choose a list to delete")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_delete(interaction: discord.Interaction, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to delete lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    doc = await find_list_doc(list_name, {"_id": 1, "name": 1})
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    await lists_col.delete_one({"_id": doc["_id"]})
    await interaction.response.send_message(f"Deleted list **{label}**.")


@bot.tree.command(name="listadd", description="Add a Discord player ID to a list")
@dm_enabled()
@app_commands.describe(player_id="Player's Discord numeric ID", list_name="Target list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_add(interaction: discord.Interaction, player_id: str, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to add players to lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(player_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID.", ephemeral=True
        )
        return

    doc = await find_list_doc(list_name)
    if not doc:
        clean = normalize_list_name(list_name)
        await interaction.response.send_message(
            f"List **{clean}** does not exist. Create it with `/listcreate`.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    if uid in doc.get("players", []):
        uname = await resolve_username(uid)
        await interaction.response.send_message(
            f"<@{uid}> (@{uname}) is already in **{label}**.",
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )
        return

    await lists_col.update_one({"_id": doc["_id"]}, {"$addToSet": {"players": uid}})
    uname = await resolve_username(uid)
    await interaction.response.send_message(
        f"Added <@{uid}> (@{uname}) to **{label}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listremove", description="Open a menu to remove people from a list")
@dm_enabled()
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_remove(interaction: discord.Interaction, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to remove players from lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    players: list[int] = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    if not players:
        await interaction.response.send_message(
            f"List **{label}** has no players to remove.", ephemeral=True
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
        f"Choose who to remove from **{label}**:",
        view=RemovePlayersView(doc["_id"], label, options),
        ephemeral=True,
    )


@bot.tree.command(name="listsub", description="Subtract a player from a list using their Discord ID")
@dm_enabled()
@app_commands.describe(
    list_name="Choose a list",
    player_id="Player's Discord numeric ID (or mention)",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_sub(interaction: discord.Interaction, list_name: str, player_id: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to remove players from lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(player_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID.", ephemeral=True
        )
        return

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    players = [int(x) for x in doc.get("players", [])]
    if uid not in players:
        await interaction.response.send_message(
            f"<@{uid}> is not in **{label}**.",
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )
        return

    await lists_col.update_one({"_id": doc["_id"]}, {"$pull": {"players": uid}})
    uname = await resolve_username(uid)
    await interaction.response.send_message(
        f"Removed <@{uid}> (@{uname}) from **{label}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listall", description="Show all lists or all unique players")
@dm_enabled()
@app_commands.describe(
    view="Show lists or combined deduplicated players",
    ping="Whether to ping people when showing players",
)
@app_commands.choices(
    view=[
        app_commands.Choice(name="lists", value="lists"),
        app_commands.Choice(name="players", value="players"),
    ],
    ping=[
        app_commands.Choice(name="yes", value="yes"),
        app_commands.Choice(name="no", value="no"),
    ],
)
async def list_all(
    interaction: discord.Interaction,
    view: app_commands.Choice[str],
    ping: Optional[app_commands.Choice[str]] = None,
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    should_ping = True if ping is None else (ping.value == "yes")
    await interaction.response.defer()

    docs = [doc async for doc in lists_col.find({})]
    docs.sort(key=lambda d: display_list_name(d).lower())

    if view.value == "lists":
        if not docs:
            await interaction.followup.send("No lists found.")
            return
        lines = [
            f"• **{display_list_name(doc)}** ({len(set(doc.get('players', [])))} players)"
            for doc in docs
        ]
        await send_followup_lines(interaction, lines, ping=False)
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
    await send_followup_lines(interaction, lines, ping=should_ping)


@bot.tree.command(name="list", description="Show everyone in a list with pings and usernames")
@dm_enabled()
@app_commands.describe(
    list_name="Choose a list",
    show="Display mode",
    ping="Whether to ping the people in the list",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    show=[
        app_commands.Choice(name="people", value="people"),
    ],
    ping=[
        app_commands.Choice(name="yes", value="yes"),
        app_commands.Choice(name="no", value="no"),
    ],
)
async def list_show(
    interaction: discord.Interaction,
    list_name: str,
    show: app_commands.Choice[str],
    ping: Optional[app_commands.Choice[str]] = None,
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    should_ping = True if ping is None else (ping.value == "yes")
    await interaction.response.defer()

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.followup.send(
            f"List **{normalize_list_name(list_name)}** not found."
        )
        return

    players: list[int] = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    if not players:
        await interaction.followup.send(f"List **{display_list_name(doc)}** is empty.")
        return

    usernames = await resolve_usernames_bulk(players)
    lines = [f"<@{uid}> @{usernames.get(uid, uid)}" for uid in players]
    await send_followup_lines(interaction, lines, ping=should_ping)


@bot.tree.command(name="listpick", description="Pick a random quantity of unique people from a list or all")
@dm_enabled()
@app_commands.describe(
    list_name="Choose a list or 'all'",
    quantity="How many people to pick",
    ping="Whether to ping the picked people",
)
@app_commands.autocomplete(list_name=list_pick_autocomplete)
@app_commands.choices(
    ping=[
        app_commands.Choice(name="yes", value="yes"),
        app_commands.Choice(name="no", value="no"),
    ]
)
async def list_pick(
    interaction: discord.Interaction,
    list_name: str,
    quantity: app_commands.Range[int, 1, 100],
    ping: Optional[app_commands.Choice[str]] = None,
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    should_ping = True if ping is None else (ping.value == "yes")
    await interaction.response.defer()

    if normalize_list_key(list_name) == "all":
        docs = [doc async for doc in lists_col.find({})]
        pool: list[int] = []
        seen: set[int] = set()
        for doc in docs:
            for uid in doc.get("players", []):
                uid_int = int(uid)
                if uid_int not in seen:
                    seen.add(uid_int)
                    pool.append(uid_int)
        source_label = "all lists (deduplicated)"
    else:
        doc = await find_list_doc(list_name)
        if not doc:
            await interaction.followup.send(
                f"List **{normalize_list_name(list_name)}** not found."
            )
            return
        pool = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
        source_label = display_list_name(doc)

    if not pool:
        await interaction.followup.send(f"No players in **{source_label}**.")
        return

    pick_count = min(int(quantity), len(pool))
    picked = random.sample(pool, k=pick_count)
    usernames = await resolve_usernames_bulk(picked)

    header = f"Picked **{pick_count}** from **{source_label}**"
    if int(quantity) > len(pool):
        header += f" (capped at pool size {len(pool)})"
    header += ":"

    lines = [header] + [
        f"{i + 1}. <@{uid}> @{usernames.get(uid, uid)}" for i, uid in enumerate(picked)
    ]
    await send_followup_lines(interaction, lines, ping=should_ping)


@bot.tree.command(name="pa", description="Count pings or people in pasted text")
@dm_enabled()
@app_commands.describe(
    mode="all counts every ping/entry; no_extras ignores duplicate pings",
    text="Paste message text or pings to count",
)
@app_commands.choices(
    mode=[
        app_commands.Choice(name="all", value="all"),
        app_commands.Choice(name="no_extras", value="no_extras"),
    ]
)
async def slash_pa(
    interaction: discord.Interaction,
    mode: app_commands.Choice[str],
    text: str,
):
    total, used_mode = count_people_mode(text, mode.value)
    label = "person" if total == 1 else "people"
    mode_label = "all" if used_mode == "all" else "don't count extras"
    await interaction.response.send_message(
        f"{total} {label} ({mode_label}).", ephemeral=True
    )


@bot.tree.command(name="font", description="Convert text into a styled font or PNG")
@dm_enabled()
@app_commands.describe(
    style="Font style (bold, italic, script, mono, wide, comic)",
    text="Text to convert",
)
@app_commands.choices(
    style=[
        app_commands.Choice(name="bold", value="bold"),
        app_commands.Choice(name="italic", value="italic"),
        app_commands.Choice(name="bolditalic", value="bolditalic"),
        app_commands.Choice(name="script", value="script"),
        app_commands.Choice(name="mono", value="mono"),
        app_commands.Choice(name="wide", value="wide"),
        app_commands.Choice(name="comic", value="comic"),
    ]
)
async def slash_font(interaction: discord.Interaction, style: str, text: str):
    kind, payload = await _convert_font_payload(style, text.strip())
    if kind == "image":
        await interaction.response.send_message(file=discord.File(payload, filename="font.png"))
        return
    if kind == "text":
        await interaction.response.send_message(
            payload, allowed_mentions=discord.AllowedMentions.none()
        )
        return
    available = ", ".join(sorted(UNICODE_FONTS.keys()))
    await interaction.response.send_message(
        f"Unknown font `{style}`. Try: {available}.", ephemeral=True
    )


@bot.tree.command(name="ft", description="Build a feedback template from pasted @username or <@ID> lines")
@dm_enabled()
@app_commands.describe(text="Lines starting with @username or <@ID>")
async def slash_ft(interaction: discord.Interaction, text: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to format feedback.", ephemeral=True
        )
        return

    template, unresolved = build_feedback_template(text, bot.guilds)
    if not template:
        await interaction.response.send_message(
            "No lines starting with `@` or `<@ID>` were found.", ephemeral=True
        )
        return

    msg = f"```\n{template}\n```"
    if unresolved:
        msg += f"\nNot found as IDs (won't auto-ping): {', '.join(unresolved)}"
    await interaction.response.send_message(msg, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="math", description="Evaluate a math expression using PEMDAS")
@dm_enabled()
@app_commands.describe(expression="Example: 1+1")
async def slash_math(interaction: discord.Interaction, expression: str):
    try:
        normalized, result = evaluate_pemdas(expression)
    except ZeroDivisionError:
        await interaction.response.send_message("Cannot divide by zero.", ephemeral=True)
        return
    except Exception as exc:
        await interaction.response.send_message(
            f"Invalid math expression: {exc}", ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"`{expression}` = **{result}**\n-# PEMDAS: `{normalized}`",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="helptemplate", description="Show available commands (User App friendly)")
@dm_enabled()
@app_commands.describe(command_name="Optional specific command to inspect")
@app_commands.autocomplete(command_name=help_command_autocomplete)
async def slash_help_template(
    interaction: discord.Interaction, command_name: Optional[str] = None
):
    single, lines = await build_help_response(interaction.user, interaction.guild, command_name)
    if single is not None:
        await interaction.response.send_message(single, ephemeral=True)
        return

    output = "\n\n".join(lines)
    if len(output) <= 1900:
        await interaction.response.send_message(output, ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    chunk = ""
    for block in lines:
        candidate = f"{chunk}\n\n{block}".strip()
        if len(candidate) > 1900:
            await interaction.followup.send(chunk, ephemeral=True)
            chunk = block
        else:
            chunk = candidate
    if chunk:
        await interaction.followup.send(chunk, ephemeral=True)


@bot.command(name="ft")
async def feedback_template(ctx: commands.Context):
    if not await has_modify_role(ctx.author, ctx.guild):
        await ctx.reply(
            "You don't have the required role to use `!ft`.", delete_after=8
        )
        return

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
async def people_amount(ctx: commands.Context, mode: str = "all"):
    if not ctx.message.reference:
        await ctx.reply(
            "Reply to a list message with `!pa` (`!pa all` or `!pa no_extras`).",
            delete_after=8,
        )
        return

    replied_msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    total, used_mode = count_people_mode(replied_msg.content, mode)

    if total == 0:
        await ctx.reply("No people found in that message.", delete_after=8)
        return

    label = "person" if total == 1 else "people"
    mode_label = "all" if used_mode == "all" else "don't count extras"
    await ctx.reply(f"{total} {label} in that list ({mode_label}).")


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

    kind, payload = await _convert_font_payload(style, text)
    if kind == "image":
        await ctx.reply(file=discord.File(payload, filename="font.png"))
        return
    if kind == "text":
        await ctx.reply(payload, allowed_mentions=discord.AllowedMentions.none())
        return

    available = ", ".join(sorted(UNICODE_FONTS.keys()))
    await ctx.reply(
        f"Unknown font `{style}`. Try: {available} (or add a `.ttf` file to `fonts/` for real image rendering).",
        delete_after=10,
    )


@bot.command(name="math")
async def prefix_math(ctx: commands.Context, *, expression: str = ""):
    try:
        normalized, result = evaluate_pemdas(expression)
    except ZeroDivisionError:
        await ctx.reply("Cannot divide by zero.", delete_after=8)
        return
    except Exception as exc:
        await ctx.reply(f"Invalid math expression: {exc}", delete_after=8)
        return

    await ctx.reply(
        f"`{expression}` = **{result}**\n-# PEMDAS: `{normalized}`",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.command(name="helptemplate")
async def help_template(ctx: commands.Context, command_name: str | None = None):
    single, lines = await build_help_response(ctx.author, ctx.guild, command_name)
    if single is not None:
        await ctx.reply(single, delete_after=8 if single.startswith("Unknown") else None)
        return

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
@dm_enabled()
async def format_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to format feedback.", ephemeral=True
        )
        return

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


@bot.tree.context_menu(name="PA - All")
@dm_enabled()
async def pa_all_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    total, _ = count_people_mode(message.content, "all")
    label = "person" if total == 1 else "people"
    await interaction.response.send_message(
        f"{total} {label} (all).", ephemeral=True
    )


@bot.tree.context_menu(name="PA - No Extras")
@dm_enabled()
async def pa_no_extras_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    total, _ = count_people_mode(message.content, "no_extras")
    label = "person" if total == 1 else "people"
    await interaction.response.send_message(
        f"{total} {label} (don't count extras).", ephemeral=True
    )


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
