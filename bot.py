import ast
import asyncio
from io import BytesIO
import operator
import os
from pathlib import Path
import random
import re
import traceback
from typing import Optional
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from PIL import Image, ImageDraw, ImageFont


def load_env_file() -> None:
    """Load key=value pairs from Wispbyte's .env without overriding existing env vars."""
    for candidate in (Path("/home/container/.env"), Path(".env")):
        if not candidate.exists():
            continue
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
        break


load_env_file()

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

DM_CONTEXTS = app_commands.AppCommandContext(
    guild=True, dm_channel=True, private_channel=True
)
DM_INSTALLS = app_commands.AppInstallationType(guild=True, user=True)

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
)

# Optional fallback mappings if someone isn't in any shared server:
MANUAL_IDS: dict[str, int] = {}

# Full modify role (includes delete, rename, mode changes, and resets):
ALLOWED_MODIFY_ROLE_ID = 1584370629547917403
# Limited staff role (create, add/sub/remove, add invites, set ranks, vouch actions; no delete/reset):
LIMITED_STAFF_ROLE_ID = 1585660941112967200

# Commands shown to users without modify roles in !helptemplate / /helptemplate:
PUBLIC_HELP_COMMANDS = (
    "ft",
    "pa",
    "font",
    "math",
    "listall",
    "list",
    "listpick",
    "listsummary",
    "invitesummary",
    "invitesum",
    "invitetotal",
    "invitecheck",
    "listvouchsummary",
    "listvouchsum",
    "listvouchtotal",
    "listvouchcheck",
    "helptemplate",
)

mongo_client: Optional[AsyncIOMotorClient] = None
lists_col = None
invite_archive_col = None
vouch_archive_col = None

_LIST_CACHE_NAMES: list[str] = []
_LIST_CACHE_TS: float = 0.0
_USERNAME_CACHE: dict[int, tuple[str, float]] = {}
_ROLE_CACHE: dict[tuple[int, int], tuple[bool, float]] = {}
_WATCHDOG_STARTED = False
_HEALTH_STARTED = False


def invalidate_list_cache():
    global _LIST_CACHE_TS
    _LIST_CACHE_TS = 0.0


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

VALID_RANKS = ("Promoted", "Safe", "Striked", "Demoted")
VALID_VOUCH_RANKS = ("Trial", "Normal", "Senior", "Elite", "Onyx", "Vanguard")
VOUCH_QUOTAS: dict[str, int] = {
    "Trial": 5,
    "Normal": 4,
    "Senior": 3,
    "Elite": 2,
    "Onyx": 2,
    "Vanguard": 2,
}

TEMPLATE_HELP_INFO: dict[str, dict[str, str]] = {
    "ft": {
        "usage": "Reply -> `!ft` or `/ft <text>` (or Apps -> Format Feedback)",
        "desc": "Anyone can use: turns `@username` or `<@ID>` lines into a copyable feedback template.",
    },
    "listft": {
        "usage": "`/listft <list_name>`",
        "desc": f"Builds a copyable feedback template for everyone in that list. Requires role `{ALLOWED_MODIFY_ROLE_ID}` or `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "pa": {
        "usage": "Reply -> `!pa [all|no_extras]` or `/pa <mode> <text>` (or Apps menu)",
        "desc": "Anyone can use: counts `@(...)` entries in a message. `all` counts every entry; `no_extras` ignores duplicates.",
    },
    "font": {
        "usage": "Reply -> `!font <style>` or `/font <style> <text>`",
        "desc": "Anyone can use: converts text into Unicode styles (`bold`, `italic`, `bolditalic`, `script`, `mono`, `wide`, `comic`) or PNG image.",
    },
    "math": {
        "usage": "`/math 1+1` or `!math 1+1`",
        "desc": "Anyone can use: evaluates math with PEMDAS (supports `x`, `*`, `/`, `^`, and parentheses).",
    },
    "helptemplate": {
        "usage": "`!helptemplate [command]` or `/helptemplate [command]`",
        "desc": "Shows available commands (filtered by role unless you have a staff role).",
    },
    "listcreate": {
        "usage": "`/listcreate <name>`",
        "desc": f"Creates a new persistent list in MongoDB. Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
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
        "desc": f"Adds a Discord user ID (or mention) to a list. Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "listremove": {
        "usage": "`/listremove <list_name>`",
        "desc": f"Opens a pop-up dropdown menu to remove players. Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "listsub": {
        "usage": "`/listsub <list_name> <player_id>`",
        "desc": f"Subtracts/removes a player by Discord ID. Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "listsubeasy": {
        "usage": "`/listsubeasy <list_name> <person>`",
        "desc": f"Removes a player by picking their user ID from a dropdown. Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "listmode": {
        "usage": "`/listmode <list_name> <normal|invites|vouches>`",
        "desc": f"Sets a list's mode to `invites`, `vouches`, or `normal`. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listinv": {
        "usage": "`/listinv <add|sub|rank> <list_name> <user_id> [quantity] [rank] [vouch_rank] [details]`",
        "desc": "Adds/subtracts invites, sets rank (`Promoted`, `Safe`, `Striked`, `Demoted`), or sets vouch rank (`Trial`, `Normal`, `Senior`, `Elite`, `Onyx`, `Vanguard`).",
    },
    "listsummary": {
        "usage": "`/listsummary <list_name>`",
        "desc": "Anyone can use: copy-pasteable summary grouped by rank with invites, pay, and details.",
    },
    "invitesummary": {
        "usage": "`/invitesummary <list_name>`",
        "desc": "Anyone can use: shows `<@id> (X Invites) (Rank) - YM` per line (5M/invite + 10M bonus at 5+ invites).",
    },
    "invitereset": {
        "usage": "`/invitereset <list_name|all> [person]`",
        "desc": f"Archives invites into storage and resets invite balances to 0. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "invitetotal": {
        "usage": "`/invitetotal`",
        "desc": "Anyone can use: shows everyone who has invited people with their total invites across resets.",
    },
    "invitesum": {
        "usage": "`/invitesum <list_name> <invites|pay>`",
        "desc": "Anyone can use: shows total invites or total pay (including bonuses) for a list.",
    },
    "invitecheck": {
        "usage": "`/invitecheck <list_name> [user_id]`",
        "desc": "Anyone can use: checks a user's un-reset invites, rank, pay, and details in a list.",
    },
    "listvouch": {
        "usage": "`/listvouch <add|sub|rank> <list_name> <user_id> [quantity] [vouch_rank] [details]`",
        "desc": f"Adds/subtracts vouches or sets vouch rank (`Trial`->5, `Normal`->4, `Senior`->3, `Elite`/`Onyx`/`Vanguard`->2). Allowed for `{ALLOWED_MODIFY_ROLE_ID}` and `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "listvouchsummary": {
        "usage": "`/listvouchsummary <list_name>`",
        "desc": "Anyone can use: summarizes a vouch list showing `Safe` or `Strike` by itself based on vouch rank quota.",
    },
    "listvouchsum": {
        "usage": "`/listvouchsum <list_name>`",
        "desc": "Anyone can use: shows total vouches for a list.",
    },
    "listvouchtotal": {
        "usage": "`/listvouchtotal`",
        "desc": "Anyone can use: shows everyone's total vouches across resets.",
    },
    "listvouchcheck": {
        "usage": "`/listvouchcheck <list_name> [user_id]`",
        "desc": "Anyone can use: checks a user's vouches, vouch rank, quota status (`Safe`/`Strike`), and details.",
    },
    "listvouchreset": {
        "usage": "`/listvouchreset <list_name|all> [person]`",
        "desc": f"Archives vouches and resets vouch balances to 0. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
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
        "desc": "Anyone can use: randomly picks `quantity` unique people from a list or `all`.",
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


def calculate_invite_pay_m(invites: int) -> int:
    if invites <= 0:
        return 0
    pay = invites * 5
    if invites >= 5:
        pay += 10
    return pay


def vouch_quota_for_rank(vouch_rank: str) -> int:
    return VOUCH_QUOTAS.get(vouch_rank, 2)


def vouch_status_label(vouches: int, vouch_rank: str) -> str:
    return "Safe" if vouches >= vouch_quota_for_rank(vouch_rank) else "Strike"


def normalize_invite_map(doc: dict) -> dict[str, dict]:
    raw = doc.get("invite_data")
    normalized: dict[str, dict] = {}
    if isinstance(raw, dict):
        for uid_str, entry in raw.items():
            if isinstance(entry, dict):
                inv = max(0, int(entry.get("invites", 0)))
                rank = entry.get("rank", "Safe")
                if rank not in VALID_RANKS:
                    rank = "Safe"
                vouch_rank = entry.get("vouch_rank", "Normal")
                if vouch_rank not in VALID_VOUCH_RANKS:
                    vouch_rank = "Normal"
                details = str(entry.get("details", "")).strip()
                normalized[str(uid_str)] = {
                    "invites": inv,
                    "rank": rank,
                    "vouch_rank": vouch_rank,
                    "details": details,
                }
    for uid in doc.get("players", []):
        try:
            key = str(int(uid))
        except Exception:
            continue
        if key not in normalized:
            normalized[key] = {
                "invites": 0,
                "rank": "Safe",
                "vouch_rank": "Normal",
                "details": "",
            }
    return normalized


def normalize_vouch_map(doc: dict) -> dict[str, dict]:
    raw = doc.get("vouch_data")
    invite_fallback = normalize_invite_map(doc)
    normalized: dict[str, dict] = {}
    if isinstance(raw, dict):
        for uid_str, entry in raw.items():
            if isinstance(entry, dict):
                vouches = max(0, int(entry.get("vouches", 0)))
                vouch_rank = entry.get("vouch_rank")
                if vouch_rank not in VALID_VOUCH_RANKS:
                    vouch_rank = invite_fallback.get(str(uid_str), {}).get("vouch_rank", "Normal")
                details = str(entry.get("details", "")).strip()
                normalized[str(uid_str)] = {
                    "vouches": vouches,
                    "vouch_rank": vouch_rank,
                    "details": details,
                }
    for uid in doc.get("players", []):
        try:
            key = str(int(uid))
        except Exception:
            continue
        if key not in normalized:
            vouch_rank = invite_fallback.get(key, {}).get("vouch_rank", "Normal")
            normalized[key] = {
                "vouches": 0,
                "vouch_rank": vouch_rank,
                "details": "",
            }
    return normalized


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


async def _user_has_role(
    user: discord.abc.User, role_id: int, guild: Optional[discord.Guild] = None
) -> bool:
    now = asyncio.get_running_loop().time()
    cache_key = (user.id, role_id)
    cached = _ROLE_CACHE.get(cache_key)
    if cached and (now - cached[1]) < 30.0:
        return cached[0]

    guilds_to_check: list[discord.Guild] = []
    if guild is not None:
        guilds_to_check.append(guild)
    for g in bot.guilds:
        if g not in guilds_to_check:
            guilds_to_check.append(g)

    for g in guilds_to_check:
        member = g.get_member(user.id)
        if member and any(role.id == role_id for role in member.roles):
            _ROLE_CACHE[cache_key] = (True, now)
            return True

    for g in guilds_to_check[:2]:
        try:
            member = await asyncio.wait_for(g.fetch_member(user.id), timeout=1.5)
        except Exception:
            member = None
        if member and any(role.id == role_id for role in member.roles):
            _ROLE_CACHE[cache_key] = (True, now)
            return True

    _ROLE_CACHE[cache_key] = (False, now)
    return False


async def has_full_modify_role(
    user: discord.abc.User, guild: Optional[discord.Guild] = None
) -> bool:
    return await _user_has_role(user, ALLOWED_MODIFY_ROLE_ID, guild)


async def has_limited_staff_role(
    user: discord.abc.User, guild: Optional[discord.Guild] = None
) -> bool:
    return await _user_has_role(user, LIMITED_STAFF_ROLE_ID, guild)


async def has_modify_role(user: discord.abc.User, guild: Optional[discord.Guild] = None) -> bool:
    if await has_full_modify_role(user, guild):
        return True
    return await has_limited_staff_role(user, guild)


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
    return str(doc.get("_id", ""))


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


def _cached_username_sync(user_id: int) -> str:
    cached = bot.get_user(user_id)
    if cached:
        return cached.name
    for guild in bot.guilds:
        member = guild.get_member(user_id)
        if member:
            return member.name
    entry = _USERNAME_CACHE.get(user_id)
    if entry:
        return entry[0]
    return str(user_id)


async def resolve_username(user_id: int) -> str:
    now = asyncio.get_running_loop().time()
    cached = bot.get_user(user_id)
    if cached:
        _USERNAME_CACHE[user_id] = (cached.name, now)
        return cached.name
    for guild in bot.guilds:
        member = guild.get_member(user_id)
        if member:
            _USERNAME_CACHE[user_id] = (member.name, now)
            return member.name
    entry = _USERNAME_CACHE.get(user_id)
    if entry and (now - entry[1]) < 300.0:
        return entry[0]
    try:
        user = await asyncio.wait_for(bot.fetch_user(user_id), timeout=1.5)
        _USERNAME_CACHE[user_id] = (user.name, now)
        return user.name
    except Exception:
        return str(user_id)


async def resolve_usernames_bulk(user_ids: list[int]) -> dict[int, str]:
    now = asyncio.get_running_loop().time()
    resolved: dict[int, str] = {}
    missing: list[int] = []

    for uid in user_ids:
        cached = bot.get_user(uid)
        if cached:
            resolved[uid] = cached.name
            _USERNAME_CACHE[uid] = (cached.name, now)
            continue

        found_name = None
        for guild in bot.guilds:
            member = guild.get_member(uid)
            if member:
                found_name = member.name
                break

        if found_name:
            resolved[uid] = found_name
            _USERNAME_CACHE[uid] = (found_name, now)
        else:
            entry = _USERNAME_CACHE.get(uid)
            if entry and (now - entry[1]) < 300.0:
                resolved[uid] = entry[0]
            else:
                missing.append(uid)

    async def _fetch_one(uid: int) -> tuple[int, str]:
        try:
            user = await asyncio.wait_for(bot.fetch_user(uid), timeout=1.5)
            _USERNAME_CACHE[uid] = (user.name, now)
            return uid, user.name
        except Exception:
            return uid, str(uid)

    if missing:
        fetched = await asyncio.gather(*(_fetch_one(uid) for uid in missing[:25]))
        for uid, uname in fetched:
            resolved[uid] = uname
        for uid in missing[25:]:
            resolved[uid] = str(uid)

    return resolved


def mentions_policy(ping: bool) -> discord.AllowedMentions:
    if ping:
        return discord.AllowedMentions(users=True, roles=False, everyone=False)
    return discord.AllowedMentions.none()


async def send_followup_lines(
    interaction: discord.Interaction,
    lines: list[str],
    ping: bool = True,
    ephemeral: bool = False,
):
    allowed = mentions_policy(ping)
    chunk = ""
    for line in lines:
        candidate = f"{chunk}\n{line}".strip() if chunk else line
        if len(candidate) > 1900:
            await interaction.followup.send(
                chunk, allowed_mentions=allowed, ephemeral=ephemeral
            )
            chunk = line
        else:
            chunk = candidate

    if chunk:
        await interaction.followup.send(
            chunk, allowed_mentions=allowed, ephemeral=ephemeral
        )


async def _get_cached_list_names() -> list[str]:
    global _LIST_CACHE_NAMES, _LIST_CACHE_TS
    if lists_col is None:
        return _LIST_CACHE_NAMES

    now = asyncio.get_running_loop().time()
    if _LIST_CACHE_NAMES and (now - _LIST_CACHE_TS) < 15.0:
        return _LIST_CACHE_NAMES

    try:
        cursor = lists_col.find({}, {"_id": 1, "name": 1, "key": 1}).limit(100)
        names: list[str] = []
        async for doc in cursor:
            label = display_list_name(doc).strip()
            if label:
                names.append(label)
        names = sorted(set(names), key=lambda s: s.lower())
        _LIST_CACHE_NAMES = names
        _LIST_CACHE_TS = now
    except Exception as exc:
        print(f"Autocomplete Mongo error: {exc}", flush=True)

    return _LIST_CACHE_NAMES


async def list_name_autocomplete(
    _interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    q = normalize_list_key(current)
    try:
        names = await asyncio.wait_for(_get_cached_list_names(), timeout=2.2)
    except Exception:
        names = _LIST_CACHE_NAMES

    matches = [n for n in names if not q or q in n.lower()]
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in matches[:25]]


async def list_pick_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    q = normalize_list_key(current)
    choices: list[app_commands.Choice[str]] = []
    if not q or "all" in q:
        choices.append(app_commands.Choice(name="all (unique across all lists)", value="all"))
    rest = await list_name_autocomplete(interaction, current)
    for c in rest:
        if len(choices) >= 25:
            break
        choices.append(c)
    return choices[:25]


async def list_member_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if lists_col is None:
        return []
    list_name = getattr(interaction.namespace, "list_name", None)
    if not list_name:
        return []

    try:
        doc = await asyncio.wait_for(
            find_list_doc(str(list_name), {"players": 1}), timeout=2.0
        )
    except Exception:
        return []

    if not doc:
        return []

    players = list(dict.fromkeys(str(int(x)) for x in doc.get("players", [])))
    q = current.strip().lstrip("<@!>").lower()
    matches = [uid for uid in players if not q or q in uid.lower()]
    return [app_commands.Choice(name=uid, value=uid) for uid in matches[:25]]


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
        unset_fields = {
            **{f"invite_data.{uid}": "" for uid in ids_to_remove},
            **{f"vouch_data.{uid}": "" for uid in ids_to_remove},
        }
        update_doc: dict = {"$pull": {"players": {"$in": ids_to_remove}}}
        if unset_fields:
            update_doc["$unset"] = unset_fields

        await lists_col.update_one({"_id": self.doc_id}, update_doc)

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
    entries = [
        m.strip()
        for m in re.findall(r"@\(([^()\n]+)\)", raw_text)
        if m.strip()
    ]

    if normalized_mode == "all":
        return len(entries), "all"

    seen = {re.sub(r"\s+", " ", item.lower()) for item in entries}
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
    slash_cmds = {
        "pa",
        "font",
        "ft",
        "listft",
        "math",
        "helptemplate",
        "listmode",
        "listinv",
        "listsummary",
        "listsubeasy",
        "invitesummary",
        "invitereset",
        "invitetotal",
        "invitesum",
        "invitecheck",
        "listvouch",
        "listvouchsummary",
        "listvouchsum",
        "listvouchtotal",
        "listvouchcheck",
        "listvouchreset",
    }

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


async def _idle_watchdog():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(240)
        latency_ms = round(bot.latency * 1000) if bot.latency == bot.latency else -1
        db_ok = False
        if lists_col is not None:
            try:
                await asyncio.wait_for(lists_col.estimated_document_count(), timeout=3.0)
                db_ok = True
            except Exception as exc:
                print(f"[Watchdog] Mongo ping failed: {type(exc).__name__}: {exc}", flush=True)
        print(
            f"[Watchdog] ws_closed={bot.is_closed()} latency={latency_ms}ms mongo_ok={db_ok}",
            flush=True,
        )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
):
    cmd_name = interaction.command.name if interaction.command else "unknown"
    print(f"[AppCommandError] /{cmd_name}: {type(error).__name__}: {error}", flush=True)
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(
                "Command hit an error — check host logs.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                "Command hit an error — check host logs.", ephemeral=True
            )
    except Exception:
        pass


@bot.event
async def on_error(event_method: str, *args, **kwargs):
    print(f"[BotError] in {event_method}", flush=True)
    traceback.print_exc()


@bot.event
async def on_interaction(interaction: discord.Interaction):
    kind = interaction.type.name
    name = interaction.data.get("name") if isinstance(interaction.data, dict) else None
    print(
        f"[Interaction] type={kind} name={name} user={interaction.user.id} guild={getattr(interaction.guild, 'id', None)}",
        flush=True,
    )


@bot.event
async def setup_hook():
    global mongo_client, lists_col, invite_archive_col, vouch_archive_col
    uri = os.getenv("MANGODB_URI") or os.getenv("MONGODB_URI")
    if uri:
        db_name = os.getenv("MONGODB_DB", "discord_lists")
        mongo_client = AsyncIOMotorClient(
            uri,
            serverSelectionTimeoutMS=5000,
            connectTimeoutMS=5000,
            socketTimeoutMS=10000,
            maxPoolSize=20,
        )
        db = mongo_client[db_name]
        lists_col = db["lists"]
        invite_archive_col = db["invite_archive"]
        vouch_archive_col = db["vouch_archive"]
        await lists_col.create_index("_id")
        await lists_col.create_index("key")
        await invite_archive_col.create_index("_id")
        await vouch_archive_col.create_index("_id")
        print(
            f"Connected to MongoDB (db={db_name}, collections=lists,invite_archive,vouch_archive).",
            flush=True,
        )
        await _get_cached_list_names()
    else:
        print("WARNING: MONGODB_URI is not set; /list* commands will fail.", flush=True)

    for cmd in bot.tree.get_commands():
        if hasattr(cmd, "allowed_contexts"):
            cmd.allowed_contexts = DM_CONTEXTS
        if hasattr(cmd, "allowed_installs"):
            cmd.allowed_installs = DM_INSTALLS

    if os.getenv("SYNC_COMMANDS", "0") == "1":
        await bot.tree.sync()


@bot.event
async def on_ready():
    global _WATCHDOG_STARTED
    print(f"Logged in as {bot.user} (ID: {bot.user.id})", flush=True)
    if not _WATCHDOG_STARTED:
        _WATCHDOG_STARTED = True
        bot.loop.create_task(_idle_watchdog())


@bot.tree.command(name="listcreate", description="Create a new player list")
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

    await lists_col.insert_one(
        {
            "_id": clean,
            "name": clean,
            "key": key,
            "mode": "normal",
            "players": [],
            "invite_data": {},
            "vouch_data": {},
        }
    )
    invalidate_list_cache()
    await interaction.response.send_message(f"Created list **{clean}**.")


@bot.tree.command(name="listrename", description="Rename an existing list while keeping its players")
@app_commands.describe(list_name="Current list", new_name="New name (capitals allowed)")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_rename(interaction: discord.Interaction, list_name: str, new_name: str):
    if not await has_full_modify_role(interaction.user, interaction.guild):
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

    await lists_col.insert_one(
        {
            "_id": clean_new,
            "name": clean_new,
            "key": new_key,
            "mode": doc.get("mode", "normal"),
            "players": doc.get("players", []),
            "invite_data": doc.get("invite_data", {}),
            "vouch_data": doc.get("vouch_data", {}),
        }
    )
    await lists_col.delete_one({"_id": doc["_id"]})
    invalidate_list_cache()
    await interaction.response.send_message(
        f"Renamed list **{old_label}** to **{clean_new}**."
    )


@bot.tree.command(name="listdelete", description="Delete an existing list")
@app_commands.describe(list_name="Choose a list to delete")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_delete(interaction: discord.Interaction, list_name: str):
    if not await has_full_modify_role(interaction.user, interaction.guild):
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
    invalidate_list_cache()
    await interaction.response.send_message(f"Deleted list **{label}**.")


@bot.tree.command(name="listmode", description="Set a list's mode (normal, invites, or vouches)")
@app_commands.describe(list_name="Choose a list", mode="Mode for this list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    mode=[
        app_commands.Choice(name="invites", value="invites"),
        app_commands.Choice(name="vouches", value="vouches"),
        app_commands.Choice(name="normal", value="normal"),
    ]
)
async def list_mode(
    interaction: discord.Interaction,
    list_name: str,
    mode: app_commands.Choice[str],
):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to change list modes.", ephemeral=True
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
    invite_data = normalize_invite_map(doc)
    vouch_data = normalize_vouch_map(doc)
    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$set": {
                "mode": mode.value,
                "invite_data": invite_data,
                "vouch_data": vouch_data,
            }
        },
    )
    await interaction.response.send_message(
        f"Set **{label}** mode to **{mode.value}**."
    )


@bot.tree.command(
    name="listinv",
    description="Add, subtract, rank, or add details to a user's invites in a list",
)
@app_commands.describe(
    action="add, sub, or rank",
    list_name="Choose a list",
    user_id="User's Discord numeric ID or mention",
    quantity="Invite amount (required for add/sub)",
    rank="Rank (Promoted, Safe, Striked, Demoted)",
    vouch_rank="Optional vouch rank (Trial, Normal, Senior, Elite, Onyx, Vanguard)",
    details="Optional note (e.g., how well they did this week)",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    action=[
        app_commands.Choice(name="add", value="add"),
        app_commands.Choice(name="sub", value="sub"),
        app_commands.Choice(name="rank", value="rank"),
    ],
    rank=[
        app_commands.Choice(name="Promoted", value="Promoted"),
        app_commands.Choice(name="Safe", value="Safe"),
        app_commands.Choice(name="Striked", value="Striked"),
        app_commands.Choice(name="Demoted", value="Demoted"),
    ],
    vouch_rank=[app_commands.Choice(name=r, value=r) for r in VALID_VOUCH_RANKS],
)
async def list_inv(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    list_name: str,
    user_id: str,
    quantity: Optional[app_commands.Range[int, 1, 100000]] = None,
    rank: Optional[app_commands.Choice[str]] = None,
    vouch_rank: Optional[app_commands.Choice[str]] = None,
    details: Optional[str] = None,
):
    is_full = await has_full_modify_role(interaction.user, interaction.guild)
    is_limited = await has_limited_staff_role(interaction.user, interaction.guild)
    if not (is_full or is_limited):
        await interaction.response.send_message(
            "You don't have the required role to manage invites.", ephemeral=True
        )
        return

    if is_limited and not is_full and action.value == "sub":
        await interaction.response.send_message(
            "Your role can add invites and set ranks, but cannot subtract invites.",
            ephemeral=True,
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(user_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID or mention.", ephemeral=True
        )
        return

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    invite_data = normalize_invite_map(doc)
    uid_key = str(uid)
    entry = invite_data.get(
        uid_key, {"invites": 0, "rank": "Safe", "vouch_rank": "Normal", "details": ""}
    )

    if details is not None:
        entry["details"] = details.strip()
    if vouch_rank is not None:
        entry["vouch_rank"] = vouch_rank.value

    if action.value in ("add", "sub"):
        if quantity is None:
            await interaction.response.send_message(
                f"Provide `quantity` when using `/listinv {action.value}`.",
                ephemeral=True,
            )
            return
        qty = int(quantity)
        if action.value == "add":
            entry["invites"] = int(entry["invites"]) + qty
            update_fields: dict = {
                f"invite_data.{uid_key}": entry,
                "mode": "invites",
            }
            if vouch_rank is not None:
                update_fields[f"vouch_data.{uid_key}.vouch_rank"] = vouch_rank.value
            await lists_col.update_one(
                {"_id": doc["_id"]},
                {"$addToSet": {"players": uid}, "$set": update_fields},
            )
            msg = (
                f"Added **+{qty}** invite(s) to <@{uid}> in **{label}** "
                f"(now **{entry['invites']}** invites, rank: **{entry['rank']}**)."
            )
        else:
            entry["invites"] = max(0, int(entry["invites"]) - qty)
            await lists_col.update_one(
                {"_id": doc["_id"]},
                {"$set": {f"invite_data.{uid_key}": entry}},
            )
            msg = (
                f"Subtracted **-{qty}** invite(s) from <@{uid}> in **{label}** "
                f"(now **{entry['invites']}** invites, rank: **{entry['rank']}**)."
            )
    else:
        if rank is None:
            await interaction.response.send_message(
                "Choose a `rank` (`Promoted`, `Safe`, `Striked`, or `Demoted`) for `/listinv rank`.",
                ephemeral=True,
            )
            return
        entry["rank"] = rank.value
        update_fields = {f"invite_data.{uid_key}": entry}
        if vouch_rank is not None:
            update_fields[f"vouch_data.{uid_key}.vouch_rank"] = vouch_rank.value
        await lists_col.update_one(
            {"_id": doc["_id"]},
            {"$addToSet": {"players": uid}, "$set": update_fields},
        )
        msg = (
            f"Set <@{uid}>'s rank in **{label}** to **{rank.value}** "
            f"(**{entry['invites']}** invites)."
        )

    if vouch_rank is not None:
        msg += f"\nVouch rank: **{vouch_rank.value}**"
    if details is not None and details.strip():
        msg += f"\nDetails saved: `{details.strip()}`"

    await interaction.response.send_message(
        msg, allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(
    name="listsummary",
    description="Copy-pasteable summary grouped by rank with invites, pay, and details",
)
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_summary(interaction: discord.Interaction, list_name: str):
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
    invite_data = normalize_invite_map(doc)
    if not invite_data:
        await interaction.response.send_message(f"No entries found in **{label}**.")
        return

    await interaction.response.defer()
    lines: list[str] = []
    for rank_name in VALID_RANKS:
        rank_keys = [
            uid_key
            for uid_key, entry in invite_data.items()
            if entry.get("rank", "Safe") == rank_name
        ]
        if not rank_keys:
            continue
        rank_keys.sort(key=lambda s: int(s))
        for uid_key in rank_keys:
            entry = invite_data[uid_key]
            invites = int(entry.get("invites", 0))
            pay_m = calculate_invite_pay_m(invites)
            inv_label = "Invite" if invites == 1 else "Invites"
            line = f"<@{uid_key}> [{invites} {inv_label}] [{rank_name}] - {pay_m}M"
            note = str(entry.get("details", "")).strip()
            if note:
                line += f" | {note}"
            lines.append(line)

    if not lines:
        await interaction.followup.send(f"No entries found in **{label}**.")
        return

    chunk = ""
    for line in lines:
        candidate = f"{chunk}\n{line}".strip() if chunk else line
        if len(candidate) > 1900:
            await interaction.followup.send(
                f"```\n{chunk}\n```", allowed_mentions=discord.AllowedMentions.none()
            )
            chunk = line
        else:
            chunk = candidate
    if chunk:
        await interaction.followup.send(
            f"```\n{chunk}\n```", allowed_mentions=discord.AllowedMentions.none()
        )


@bot.tree.command(
    name="listft",
    description="Generate a copyable feedback template for everyone on a list",
)
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_ft(interaction: discord.Interaction, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to format feedback.", ephemeral=True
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
    players = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    if not players:
        await interaction.response.send_message(
            f"List **{label}** is empty.", ephemeral=True
        )
        return

    blocks = [f"<@{uid}>\n- " for uid in players]
    await interaction.response.defer()
    chunk = ""
    for block in blocks:
        candidate = f"{chunk}\n\n{block}".strip() if chunk else block
        if len(candidate) > 1900:
            await interaction.followup.send(
                f"```\n{chunk}\n```", allowed_mentions=discord.AllowedMentions.none()
            )
            chunk = block
        else:
            chunk = candidate
    if chunk:
        await interaction.followup.send(
            f"```\n{chunk}\n```", allowed_mentions=discord.AllowedMentions.none()
        )


@bot.tree.command(
    name="invitesummary",
    description="Show each user's invites, rank, and pay in a list",
)
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def invite_summary(interaction: discord.Interaction, list_name: str):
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
    invite_data = normalize_invite_map(doc)
    if not invite_data:
        await interaction.response.send_message(
            f"No invite entries found in **{label}**."
        )
        return

    await interaction.response.defer()
    lines: list[str] = []
    for uid_key in sorted(invite_data.keys(), key=lambda s: int(s)):
        entry = invite_data[uid_key]
        invites = int(entry.get("invites", 0))
        rank = entry.get("rank", "Safe")
        pay_m = calculate_invite_pay_m(invites)
        inv_label = "Invite" if invites == 1 else "Invites"
        lines.append(f"<@{uid_key}> ({invites} {inv_label}) ({rank}) - {pay_m}M")

    await send_followup_lines(interaction, lines, ping=False)


@bot.tree.command(
    name="invitereset",
    description="Archive invites into storage and reset invite balances (and pay) to 0",
)
@app_commands.describe(
    list_name="Choose a list or 'all'",
    person="Optional: Discord user ID or mention to reset only that person",
)
@app_commands.autocomplete(list_name=list_pick_autocomplete)
async def invite_reset(
    interaction: discord.Interaction,
    list_name: str,
    person: Optional[str] = None,
):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to reset invites.", ephemeral=True
        )
        return

    if lists_col is None or invite_archive_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    target_uid: Optional[int] = None
    if person:
        target_uid = parse_discord_id(person)
        if target_uid is None:
            await interaction.response.send_message(
                "Enter a valid numeric Discord user ID or mention for `person`.",
                ephemeral=True,
            )
            return

    if normalize_list_key(list_name) == "all":
        docs = [doc async for doc in lists_col.find({})]
        scope_label = "all lists"
    else:
        doc = await find_list_doc(list_name)
        if not doc:
            await interaction.response.send_message(
                f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
            )
            return
        docs = [doc]
        scope_label = f"**{display_list_name(doc)}**"

    if not docs:
        await interaction.response.send_message("No lists found.")
        return

    archived_entries = 0
    for doc in docs:
        label = display_list_name(doc)
        invite_data = normalize_invite_map(doc)
        updated_invite_data = dict(invite_data)

        keys_to_reset = (
            [str(target_uid)] if target_uid is not None else list(invite_data.keys())
        )

        for uid_key in keys_to_reset:
            if uid_key not in invite_data:
                continue
            entry = invite_data[uid_key]
            invites = int(entry.get("invites", 0))
            updated_invite_data[uid_key] = {
                "invites": 0,
                "rank": entry.get("rank", "Safe"),
                "vouch_rank": entry.get("vouch_rank", "Normal"),
                "details": str(entry.get("details", "")),
            }
            if invites > 0:
                archived_entries += 1
                archive_doc = await invite_archive_col.find_one({"_id": uid_key})
                prev_list_total = int(
                    (archive_doc or {}).get("list_totals", {}).get(label, 0)
                )
                await invite_archive_col.update_one(
                    {"_id": uid_key},
                    {
                        "$inc": {"total_invites": invites},
                        "$set": {f"list_totals.{label}": prev_list_total + invites},
                    },
                    upsert=True,
                )

        await lists_col.update_one(
            {"_id": doc["_id"]},
            {"$set": {"invite_data": updated_invite_data}},
        )

    if target_uid is not None:
        await interaction.response.send_message(
            f"Reset <@{target_uid}>'s invites (and pay) to **0** / **0M** in {scope_label} and archived **{archived_entries}** non-zero record(s).",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    else:
        await interaction.response.send_message(
            f"Reset invites (and pay) to **0** / **0M** for {scope_label} and archived **{archived_entries}** non-zero record(s)."
        )


@bot.tree.command(
    name="invitetotal",
    description="Show everyone who has invited people with their total invites",
)
async def invite_total(interaction: discord.Interaction):
    if lists_col is None or invite_archive_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    await interaction.response.defer()
    totals: dict[str, int] = {}

    async for arch in invite_archive_col.find({}):
        uid_key = str(arch["_id"])
        totals[uid_key] = totals.get(uid_key, 0) + int(arch.get("total_invites", 0))

    async for doc in lists_col.find({}):
        invite_data = normalize_invite_map(doc)
        for uid_key, entry in invite_data.items():
            inv = int(entry.get("invites", 0))
            if inv > 0:
                totals[uid_key] = totals.get(uid_key, 0) + inv

    non_zero = [(uid, inv) for uid, inv in totals.items() if inv > 0]
    if not non_zero:
        await interaction.followup.send("No users with invites found yet.")
        return

    non_zero.sort(key=lambda pair: (-pair[1], int(pair[0])))
    lines = [
        f"<@{uid}> — **{inv}** total {'invite' if inv == 1 else 'invites'}"
        for uid, inv in non_zero
    ]
    await send_followup_lines(interaction, lines, ping=False)


@bot.tree.command(
    name="invitesum",
    description="Show the total invites or total pay (including bonuses) for a list",
)
@app_commands.describe(
    list_name="Choose a list",
    metric="Sum invites or pay",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    metric=[
        app_commands.Choice(name="invites", value="invites"),
        app_commands.Choice(name="pay", value="pay"),
    ]
)
async def invite_sum(
    interaction: discord.Interaction,
    list_name: str,
    metric: app_commands.Choice[str],
):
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
    invite_data = normalize_invite_map(doc)
    total_invites = sum(int(e.get("invites", 0)) for e in invite_data.values())
    total_pay_m = sum(
        calculate_invite_pay_m(int(e.get("invites", 0))) for e in invite_data.values()
    )

    if metric.value == "invites":
        await interaction.response.send_message(
            f"**{label}** total invites: **{total_invites}**"
        )
    else:
        await interaction.response.send_message(
            f"**{label}** total pay (bonuses included): **{total_pay_m}M**"
        )


@bot.tree.command(
    name="invitecheck",
    description="Check a user's un-reset invites, rank, pay, and details in a list",
)
@app_commands.describe(
    list_name="Choose a list",
    user_id="Discord user ID or mention (defaults to you)",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def invite_check(
    interaction: discord.Interaction,
    list_name: str,
    user_id: Optional[str] = None,
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    target_id = interaction.user.id
    if user_id:
        parsed = parse_discord_id(user_id)
        if parsed is None:
            await interaction.response.send_message(
                "Enter a valid numeric Discord user ID or mention.", ephemeral=True
            )
            return
        target_id = parsed

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    invite_data = normalize_invite_map(doc)
    entry = invite_data.get(
        str(target_id), {"invites": 0, "rank": "Safe", "vouch_rank": "Normal", "details": ""}
    )
    invites = int(entry.get("invites", 0))
    rank = entry.get("rank", "Safe")
    pay_m = calculate_invite_pay_m(invites)
    note = str(entry.get("details", "")).strip()

    msg = f"<@{target_id}> in **{label}**: **{invites}** invites | Rank: **{rank}** | Pay: **{pay_m}M**"
    if note:
        msg += f"\nDetails: {note}"

    await interaction.response.send_message(
        msg,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(
    name="listvouch",
    description="Add, subtract, or set vouch rank/details for a user in a list",
)
@app_commands.describe(
    action="add, sub, or rank",
    list_name="Choose a list",
    user_id="User's Discord numeric ID or mention",
    quantity="Vouch amount (required for add/sub)",
    vouch_rank="Trial (5), Normal (4), Senior (3), Elite/Onyx/Vanguard (2)",
    details="Optional note",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    action=[
        app_commands.Choice(name="add", value="add"),
        app_commands.Choice(name="sub", value="sub"),
        app_commands.Choice(name="rank", value="rank"),
    ],
    vouch_rank=[app_commands.Choice(name=r, value=r) for r in VALID_VOUCH_RANKS],
)
async def list_vouch(
    interaction: discord.Interaction,
    action: app_commands.Choice[str],
    list_name: str,
    user_id: str,
    quantity: Optional[app_commands.Range[int, 1, 100000]] = None,
    vouch_rank: Optional[app_commands.Choice[str]] = None,
    details: Optional[str] = None,
):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to manage vouches.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(user_id)
    if uid is None:
        await interaction.response.send_message(
            "Enter a valid numeric Discord user ID or mention.", ephemeral=True
        )
        return

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    vouch_data = normalize_vouch_map(doc)
    uid_key = str(uid)
    entry = vouch_data.get(uid_key, {"vouches": 0, "vouch_rank": "Normal", "details": ""})

    if vouch_rank is not None:
        entry["vouch_rank"] = vouch_rank.value
    if details is not None:
        entry["details"] = details.strip()

    if action.value in ("add", "sub"):
        if quantity is None:
            await interaction.response.send_message(
                f"Provide `quantity` when using `/listvouch {action.value}`.",
                ephemeral=True,
            )
            return
        qty = int(quantity)
        if action.value == "add":
            entry["vouches"] = int(entry["vouches"]) + qty
            await lists_col.update_one(
                {"_id": doc["_id"]},
                {
                    "$addToSet": {"players": uid},
                    "$set": {
                        f"vouch_data.{uid_key}": entry,
                        "mode": "vouches",
                    },
                },
            )
            status = vouch_status_label(entry["vouches"], entry["vouch_rank"])
            msg = (
                f"Added **+{qty}** vouch(es) to <@{uid}> in **{label}** "
                f"(now **{entry['vouches']}** vouches, rank: **{entry['vouch_rank']}**, status: **{status}**)."
            )
        else:
            entry["vouches"] = max(0, int(entry["vouches"]) - qty)
            await lists_col.update_one(
                {"_id": doc["_id"]},
                {"$set": {f"vouch_data.{uid_key}": entry}},
            )
            status = vouch_status_label(entry["vouches"], entry["vouch_rank"])
            msg = (
                f"Subtracted **-{qty}** vouch(es) from <@{uid}> in **{label}** "
                f"(now **{entry['vouches']}** vouches, rank: **{entry['vouch_rank']}**, status: **{status}**)."
            )
    else:
        if vouch_rank is None:
            await interaction.response.send_message(
                "Choose a `vouch_rank` for `/listvouch rank`.", ephemeral=True
            )
            return
        entry["vouch_rank"] = vouch_rank.value
        await lists_col.update_one(
            {"_id": doc["_id"]},
            {"$addToSet": {"players": uid}, "$set": {f"vouch_data.{uid_key}": entry}},
        )
        status = vouch_status_label(entry["vouches"], entry["vouch_rank"])
        msg = (
            f"Set <@{uid}>'s vouch rank in **{label}** to **{vouch_rank.value}** "
            f"(**{entry['vouches']}** vouches, status: **{status}**)."
        )

    if details is not None and details.strip():
        msg += f"\nDetails saved: `{details.strip()}`"

    await interaction.response.send_message(
        msg, allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(
    name="listvouchsummary",
    description="Summarize a vouch list showing Safe or Strike by itself",
)
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_summary(interaction: discord.Interaction, list_name: str):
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
    vouch_data = normalize_vouch_map(doc)
    if not vouch_data:
        await interaction.response.send_message(f"No vouch entries found in **{label}**.")
        return

    await interaction.response.defer()
    lines: list[str] = []
    for uid_key in sorted(vouch_data.keys(), key=lambda s: int(s)):
        entry = vouch_data[uid_key]
        vouches = int(entry.get("vouches", 0))
        vouch_rank = entry.get("vouch_rank", "Normal")
        status = vouch_status_label(vouches, vouch_rank)
        line = f"<@{uid_key}> [{vouches} {'Vouch' if vouches == 1 else 'Vouches'}] [{vouch_rank}] - {status}"
        note = str(entry.get("details", "")).strip()
        if note:
            line += f" | {note}"
        lines.append(line)

    await send_followup_lines(interaction, lines, ping=False)


@bot.tree.command(
    name="listvouchsum",
    description="Show total vouches for a list",
)
@app_commands.describe(list_name="Choose a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_sum(interaction: discord.Interaction, list_name: str):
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
    vouch_data = normalize_vouch_map(doc)
    total = sum(int(e.get("vouches", 0)) for e in vouch_data.values())
    await interaction.response.send_message(f"**{label}** total vouches: **{total}**")


@bot.tree.command(
    name="listvouchtotal",
    description="Show everyone's total vouches across resets",
)
async def list_vouch_total(interaction: discord.Interaction):
    if lists_col is None or vouch_archive_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    await interaction.response.defer()
    totals: dict[str, int] = {}

    async for arch in vouch_archive_col.find({}):
        uid_key = str(arch["_id"])
        totals[uid_key] = totals.get(uid_key, 0) + int(arch.get("total_vouches", 0))

    async for doc in lists_col.find({}):
        vouch_data = normalize_vouch_map(doc)
        for uid_key, entry in vouch_data.items():
            v = int(entry.get("vouches", 0))
            if v > 0:
                totals[uid_key] = totals.get(uid_key, 0) + v

    non_zero = [(uid, v) for uid, v in totals.items() if v > 0]
    if not non_zero:
        await interaction.followup.send("No users with vouches found yet.")
        return

    non_zero.sort(key=lambda pair: (-pair[1], int(pair[0])))
    lines = [
        f"<@{uid}> — **{v}** total {'vouch' if v == 1 else 'vouches'}"
        for uid, v in non_zero
    ]
    await send_followup_lines(interaction, lines, ping=False)


@bot.tree.command(
    name="listvouchcheck",
    description="Check a user's vouches, vouch rank, quota status, and details in a list",
)
@app_commands.describe(
    list_name="Choose a list",
    user_id="Discord user ID or mention (defaults to you)",
)
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_check(
    interaction: discord.Interaction,
    list_name: str,
    user_id: Optional[str] = None,
):
    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    target_id = interaction.user.id
    if user_id:
        parsed = parse_discord_id(user_id)
        if parsed is None:
            await interaction.response.send_message(
                "Enter a valid numeric Discord user ID or mention.", ephemeral=True
            )
            return
        target_id = parsed

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    vouch_data = normalize_vouch_map(doc)
    entry = vouch_data.get(
        str(target_id), {"vouches": 0, "vouch_rank": "Normal", "details": ""}
    )
    vouches = int(entry.get("vouches", 0))
    vouch_rank = entry.get("vouch_rank", "Normal")
    quota = vouch_quota_for_rank(vouch_rank)
    status = vouch_status_label(vouches, vouch_rank)
    note = str(entry.get("details", "")).strip()

    msg = (
        f"<@{target_id}> in **{label}**: **{vouches}/{quota}** vouches | "
        f"Rank: **{vouch_rank}** | **{status}**"
    )
    if note:
        msg += f"\nDetails: {note}"

    await interaction.response.send_message(
        msg, allowed_mentions=discord.AllowedMentions.none()
    )


@bot.tree.command(
    name="listvouchreset",
    description="Archive vouches into storage and reset vouch balances to 0",
)
@app_commands.describe(
    list_name="Choose a list or 'all'",
    person="Optional: Discord user ID or mention to reset only that person",
)
@app_commands.autocomplete(list_name=list_pick_autocomplete)
async def list_vouch_reset(
    interaction: discord.Interaction,
    list_name: str,
    person: Optional[str] = None,
):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to reset vouches.", ephemeral=True
        )
        return

    if lists_col is None or vouch_archive_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    target_uid: Optional[int] = None
    if person:
        target_uid = parse_discord_id(person)
        if target_uid is None:
            await interaction.response.send_message(
                "Enter a valid numeric Discord user ID or mention for `person`.",
                ephemeral=True,
            )
            return

    if normalize_list_key(list_name) == "all":
        docs = [doc async for doc in lists_col.find({})]
        scope_label = "all lists"
    else:
        doc = await find_list_doc(list_name)
        if not doc:
            await interaction.response.send_message(
                f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
            )
            return
        docs = [doc]
        scope_label = f"**{display_list_name(doc)}**"

    archived_entries = 0
    for doc in docs:
        label = display_list_name(doc)
        vouch_data = normalize_vouch_map(doc)
        updated_vouch_data = dict(vouch_data)
        keys_to_reset = (
            [str(target_uid)] if target_uid is not None else list(vouch_data.keys())
        )
        for uid_key in keys_to_reset:
            if uid_key not in vouch_data:
                continue
            entry = vouch_data[uid_key]
            vouches = int(entry.get("vouches", 0))
            updated_vouch_data[uid_key] = {
                "vouches": 0,
                "vouch_rank": entry.get("vouch_rank", "Normal"),
                "details": str(entry.get("details", "")),
            }
            if vouches > 0:
                archived_entries += 1
                archive_doc = await vouch_archive_col.find_one({"_id": uid_key})
                prev_list_total = int(
                    (archive_doc or {}).get("list_totals", {}).get(label, 0)
                )
                await vouch_archive_col.update_one(
                    {"_id": uid_key},
                    {
                        "$inc": {"total_vouches": vouches},
                        "$set": {f"list_totals.{label}": prev_list_total + vouches},
                    },
                    upsert=True,
                )
        await lists_col.update_one(
            {"_id": doc["_id"]},
            {"$set": {"vouch_data": updated_vouch_data}},
        )

    await interaction.response.send_message(
        f"Reset vouches to **0** for {scope_label} and archived **{archived_entries}** non-zero record(s).",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listadd", description="Add a Discord player ID to a list")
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

    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$addToSet": {"players": uid},
            "$set": {
                f"invite_data.{uid}": doc.get("invite_data", {}).get(
                    str(uid),
                    {"invites": 0, "rank": "Safe", "vouch_rank": "Normal", "details": ""},
                ),
                f"vouch_data.{uid}": doc.get("vouch_data", {}).get(
                    str(uid),
                    {"vouches": 0, "vouch_rank": "Normal", "details": ""},
                ),
            },
        },
    )
    uname = await resolve_username(uid)
    await interaction.response.send_message(
        f"Added <@{uid}> (@{uname}) to **{label}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listremove", description="Open a menu to remove people from a list")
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

    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$pull": {"players": uid},
            "$unset": {f"invite_data.{uid}": "", f"vouch_data.{uid}": ""},
        },
    )
    uname = await resolve_username(uid)
    await interaction.response.send_message(
        f"Removed <@{uid}> (@{uname}) from **{label}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(
    name="listsubeasy",
    description="Remove a person from a list by picking their user ID",
)
@app_commands.describe(
    list_name="Choose a list",
    person="Pick the user ID to remove",
)
@app_commands.autocomplete(
    list_name=list_name_autocomplete,
    person=list_member_autocomplete,
)
async def list_sub_easy(interaction: discord.Interaction, list_name: str, person: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message(
            "You don't have the required role to remove players from lists.", ephemeral=True
        )
        return

    if lists_col is None:
        await interaction.response.send_message("MongoDB is not configured.", ephemeral=True)
        return

    uid = parse_discord_id(person)
    if uid is None:
        await interaction.response.send_message(
            "Pick a valid user ID from the dropdown list.", ephemeral=True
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

    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$pull": {"players": uid},
            "$unset": {f"invite_data.{uid}": "", f"vouch_data.{uid}": ""},
        },
    )
    await interaction.response.send_message(
        f"Removed `{uid}` (<@{uid}>) from **{label}**.",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listall", description="Show all lists or all unique players")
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
            f"• **{display_list_name(doc)}** [{doc.get('mode', 'normal')}] ({len(set(doc.get('players', [])))} players)"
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


@bot.tree.command(name="pa", description="Count @(...) entries in pasted text")
@app_commands.describe(
    mode="all counts every @(...) entry; no_extras ignores duplicates",
    text="Paste message text containing @(...) entries",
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
@app_commands.describe(text="Lines starting with @username or <@ID>")
async def slash_ft(interaction: discord.Interaction, text: str):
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
        await ctx.reply("No `@(...)` entries found in that message.", delete_after=8)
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


@bot.tree.context_menu(name="PA - All")
async def pa_all_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    total, _ = count_people_mode(message.content, "all")
    label = "person" if total == 1 else "people"
    await interaction.response.send_message(
        f"{total} {label} (all).", ephemeral=True
    )


@bot.tree.context_menu(name="PA - No Extras")
async def pa_no_extras_context_menu(
    interaction: discord.Interaction, message: discord.Message
):
    total, _ = count_people_mode(message.content, "no_extras")
    label = "person" if total == 1 else "people"
    await interaction.response.send_message(
        f"{total} {label} (don't count extras).", ephemeral=True
    )


async def start_health_server():
    global _HEALTH_STARTED
    if _HEALTH_STARTED:
        return
    _HEALTH_STARTED = True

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

    backoff = 120
    while True:
        try:
            print("Attempting Discord login...", flush=True)
            async with bot:
                await bot.start(token)
            break
        except discord.RateLimited as exc:
            wait_s = max(float(getattr(exc, "retry_after", backoff)), 60.0) + random.uniform(5, 20)
            print(f"Discord RateLimited. Sleeping {wait_s:.1f}s...", flush=True)
            await asyncio.sleep(wait_s)
            backoff = min(backoff * 2, 1800)
        except discord.HTTPException as exc:
            retry_after = getattr(exc, "response", None)
            hdr = retry_after.headers.get("Retry-After") if retry_after else None
            print(f"Discord HTTPException status={exc.status} retry_after={hdr}: {exc}", flush=True)
            if exc.status == 429:
                wait_s = float(hdr) + random.uniform(5, 20) if hdr else backoff
                wait_s = max(wait_s, 60.0)
                print(f"Rate limited (429). Sleeping {wait_s:.1f}s...", flush=True)
                await asyncio.sleep(wait_s)
                backoff = min(backoff * 2, 1800)
            else:
                await asyncio.sleep(30)
        except Exception as exc:
            print(f"Unexpected login error: {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(45)


if __name__ == "__main__":
    asyncio.run(main())
