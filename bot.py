import ast
import asyncio
from datetime import datetime, timedelta, timezone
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

AUDIT_RETENTION_DAYS = 7
LOG_PAGE_SIZE = 5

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
    "slap",
    "kill",
)

mongo_client: Optional[AsyncIOMotorClient] = None
lists_col = None
invite_archive_col = None
vouch_archive_col = None
audit_log_col = None
counters_col = None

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

SLAP_LINES = (
    "{actor} slaps {target}!! Deserves it!",
    "{actor} gives {target} a massive open-palm wake-up call!",
    "{actor} slap-combos {target} straight into next week!",
    "{actor} lands a crisp slap on {target}!",
)

KILL_LINES = (
    "{actor} eliminates {target} in one hit!! GG!",
    "{actor} drops an anvil on {target}!",
    "{actor} sends {target} back to the lobby!",
    "{actor} hits {target} with a critical strike!",
)

SLAP_MEDIA: tuple[str, ...] = (
    "https://cdn.weeb.sh/images/rJgTQ1tvb.gif",
    "https://cdn.weeb.sh/images/ByTR7kFwW.gif",
    "https://cdn.weeb.sh/images/ByHUMRNR-.gif",
)
KILL_MEDIA: tuple[str, ...] = ()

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
    "listlog": {
        "usage": "`/listlog [person|all]`",
        "desc": f"Shows 7-day list edit logs with paging and per-transaction undo. Undo requires `{ALLOWED_MODIFY_ROLE_ID}`.",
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
    "slap": {
        "usage": "`/slap <player>`",
        "desc": "Anyone can use: OwO-style slap embed with animated GIFs.",
    },
    "kill": {
        "usage": "`/kill <player>`",
        "desc": "Anyone can use: OwO-style takedown embed.",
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


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_expired(created_at: Optional[datetime]) -> bool:
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return (_utc_now() - created_at) > timedelta(days=AUDIT_RETENTION_DAYS)


async def _next_tx_number() -> int:
    if counters_col is None:
        return 0
    doc = await counters_col.find_one_and_update(
        {"_id": "list_tx_seq"},
        {"$inc": {"seq": 1}},
        upsert=True,
        return_document=True,
    )
    return int((doc or {}).get("seq", 1))


async def record_list_audit(
    actor_id: int,
    action: str,
    list_name: str,
    summary: str,
    snapshot: dict,
) -> Optional[int]:
    if audit_log_col is None:
        return None
    tx_num = await _next_tx_number()
    now = _utc_now()
    await audit_log_col.insert_one(
        {
            "tx_num": tx_num,
            "actor_id": int(actor_id),
            "action": action,
            "list_name": list_name,
            "summary": summary,
            "snapshot": snapshot,
            "reverted": False,
            "created_at": now,
            "expires_at": now + timedelta(days=AUDIT_RETENTION_DAYS),
        }
    )
    return tx_num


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
    return await has_full_modify_role(user, guild) or await has_limited_staff_role(user, guild)


def normalize_list_name(name: str) -> str:
    return " ".join(name.strip().split())


def normalize_list_key(name: str) -> str:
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
    for query in ({"_id": clean}, {"key": key}, {"_id": key}):
        doc = await lists_col.find_one(query, projection)
        if doc:
            return doc
    return None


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


async def _revert_audit_doc(log_doc: dict) -> tuple[bool, str]:
    if lists_col is None or audit_log_col is None:
        return False, "MongoDB is not connected."

    if log_doc.get("reverted"):
        return False, f"Transaction `#{log_doc.get('tx_num')}` has already been undone."

    if _is_expired(log_doc.get("created_at")):
        return False, "unrevertable"

    action = log_doc.get("action", "")
    snap = log_doc.get("snapshot") or {}
    tx_num = log_doc.get("tx_num")

    if action == "create":
        doc_id = snap.get("_id")
        if doc_id is not None:
            await lists_col.delete_one({"_id": doc_id})
            invalidate_list_cache()
    elif action == "delete":
        doc_copy = dict(snap)
        if "_id" in doc_copy:
            await lists_col.replace_one({"_id": doc_copy["_id"]}, doc_copy, upsert=True)
            invalidate_list_cache()
    elif action == "rename":
        old_doc = snap.get("old_doc")
        new_id = snap.get("new_id")
        if old_doc and new_id is not None:
            await lists_col.replace_one({"_id": old_doc["_id"]}, old_doc, upsert=True)
            await lists_col.delete_one({"_id": new_id})
            invalidate_list_cache()
    elif action == "mode":
        doc_id = snap.get("_id")
        if doc_id is not None:
            await lists_col.update_one(
                {"_id": doc_id}, {"$set": {"mode": snap.get("old_mode", "normal")}}
            )
    elif action in ("add_player", "remove_player", "invite_edit", "vouch_edit"):
        doc_id = snap.get("_id")
        if doc_id is not None:
            update_fields: dict = {}
            if "players" in snap:
                update_fields["players"] = snap["players"]
            if "invite_data" in snap:
                update_fields["invite_data"] = snap["invite_data"]
            if "vouch_data" in snap:
                update_fields["vouch_data"] = snap["vouch_data"]
            if update_fields:
                await lists_col.update_one({"_id": doc_id}, {"$set": update_fields})
    else:
        return False, "unrevertable"

    await audit_log_col.update_one(
        {"_id": log_doc["_id"]},
        {"$set": {"reverted": True, "reverted_at": _utc_now()}},
    )
    return True, f"Undid transaction `#{tx_num}` ({log_doc.get('summary', action)})."


class ListLogView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        filter_mode: str,
        target_actor_id: Optional[int],
        page: int,
        total_pages: int,
        page_docs: list[dict],
    ):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.filter_mode = filter_mode
        self.target_actor_id = target_actor_id
        self.page = page
        self.total_pages = max(1, total_pages)
        self.page_docs = page_docs

        prev_btn = discord.ui.Button(
            label="Prev", style=discord.ButtonStyle.secondary, disabled=(page <= 0)
        )
        prev_btn.callback = self._on_prev
        self.add_item(prev_btn)

        next_btn = discord.ui.Button(
            label="Next",
            style=discord.ButtonStyle.secondary,
            disabled=(page >= self.total_pages - 1),
        )
        next_btn.callback = self._on_next
        self.add_item(next_btn)

        for doc in page_docs[:LOG_PAGE_SIZE]:
            tx_num = doc.get("tx_num", "?")
            btn = discord.ui.Button(
                emoji="🗑️",
                label=f"Undo #{tx_num}",
                style=discord.ButtonStyle.danger,
                disabled=bool(doc.get("reverted")),
            )
            btn.callback = self._make_undo_callback(doc["_id"])
            self.add_item(btn)

    async def _query_page(self, new_page: int):
        query: dict = {}
        if self.filter_mode == "person" and self.target_actor_id is not None:
            query["actor_id"] = self.target_actor_id
        total = await audit_log_col.count_documents(query)
        total_pages = max(1, (total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
        clamped = max(0, min(new_page, total_pages - 1))
        cursor = (
            audit_log_col.find(query)
            .sort("tx_num", -1)
            .skip(clamped * LOG_PAGE_SIZE)
            .limit(LOG_PAGE_SIZE)
        )
        docs = [d async for d in cursor]
        return docs, clamped, total, total_pages

    def _build_embed(
        self, docs: list[dict], page: int, total: int, total_pages: int
    ) -> discord.Embed:
        scope = "all" if self.filter_mode == "all" else f"<@{self.target_actor_id}>"
        embed = discord.Embed(
            title=f"List Audit Log ({scope})",
            description=f"Page {page + 1}/{total_pages} • {total} log(s) (kept for {AUDIT_RETENTION_DAYS} days)",
            color=discord.Color.blurple(),
        )
        if not docs:
            embed.add_field(name="Empty", value="No list edits found.", inline=False)
            return embed
        for doc in docs:
            tx = doc.get("tx_num", "?")
            actor = doc.get("actor_id", 0)
            summary = doc.get("summary", doc.get("action", "edit"))
            created = doc.get("created_at")
            ts_str = (
                created.strftime("%Y-%m-%d %H:%M UTC")
                if isinstance(created, datetime)
                else "unknown"
            )
            expired = _is_expired(created)
            status = (
                " (UNDONE)"
                if doc.get("reverted")
                else (" (EXPIRED)" if expired else "")
            )
            embed.add_field(
                name=f"#{tx} • <@{actor}> • {ts_str}{status}",
                value=summary[:1024],
                inline=False,
            )
        return embed

    async def _on_prev(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the requester can turn pages.", ephemeral=True
            )
            return
        docs, clamped, total, total_pages = await self._query_page(self.page - 1)
        new_view = ListLogView(
            self.owner_id,
            self.filter_mode,
            self.target_actor_id,
            clamped,
            total_pages,
            docs,
        )
        await interaction.response.edit_message(
            embed=self._build_embed(docs, clamped, total, total_pages), view=new_view
        )

    async def _on_next(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the requester can turn pages.", ephemeral=True
            )
            return
        docs, clamped, total, total_pages = await self._query_page(self.page + 1)
        new_view = ListLogView(
            self.owner_id,
            self.filter_mode,
            self.target_actor_id,
            clamped,
            total_pages,
            docs,
        )
        await interaction.response.edit_message(
            embed=self._build_embed(docs, clamped, total, total_pages), view=new_view
        )

    def _make_undo_callback(self, doc_id):
        async def _callback(interaction: discord.Interaction):
            if not await has_full_modify_role(interaction.user, interaction.guild):
                await interaction.response.send_message(
                    "Only full admins can undo list transactions.", ephemeral=True
                )
                return
            log_doc = await audit_log_col.find_one({"_id": doc_id})
            if not log_doc:
                await interaction.response.send_message("unrevertable", ephemeral=True)
                return
            ok, msg = await _revert_audit_doc(log_doc)
            if not ok:
                await interaction.response.send_message(msg, ephemeral=True)
                return
            docs, clamped, total, total_pages = await self._query_page(self.page)
            new_view = ListLogView(
                self.owner_id,
                self.filter_mode,
                self.target_actor_id,
                clamped,
                total_pages,
                docs,
            )
            await interaction.response.edit_message(
                embed=self._build_embed(docs, clamped, total, total_pages), view=new_view
            )
            await interaction.followup.send(msg, ephemeral=True)

        return _callback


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

        doc = await lists_col.find_one({"_id": self.doc_id})
        if not doc:
            await interaction.response.send_message("List not found.", ephemeral=True)
            return

        prev_snapshot = {
            "_id": doc["_id"],
            "players": list(doc.get("players", [])),
            "invite_data": normalize_invite_map(doc),
            "vouch_data": normalize_vouch_map(doc),
        }

        ids_to_remove = [int(v) for v in self.values]
        unset_fields = {
            **{f"invite_data.{uid}": "" for uid in ids_to_remove},
            **{f"vouch_data.{uid}": "" for uid in ids_to_remove},
        }
        update_doc: dict = {"$pull": {"players": {"$in": ids_to_remove}}}
        if unset_fields:
            update_doc["$unset"] = unset_fields

        await lists_col.update_one({"_id": self.doc_id}, update_doc)
        await record_list_audit(
            interaction.user.id,
            "remove_player",
            self.list_label,
            f"Removed {len(ids_to_remove)} player(s) from **{self.list_label}**.",
            prev_snapshot,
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
        "listlog",
        "slap",
        "kill",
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


def _format_target_label(player: str, guild: Optional[discord.Guild]) -> str:
    raw = player.strip()
    uid = parse_discord_id(raw)
    if uid is not None:
        member = guild.get_member(uid) if guild else None
        user = member or bot.get_user(uid)
        return user.display_name if user else str(uid)
    return raw[:120]


async def _send_owo_action(
    interaction: discord.Interaction,
    player: str,
    lines: tuple[str, ...],
    media_pool: tuple[str, ...],
):
    target_label = _format_target_label(player, interaction.guild)
    actor_name = interaction.user.display_name
    phrase = random.choice(lines).format(actor=actor_name, target=target_label)

    embed = discord.Embed(description=phrase, color=discord.Color.from_rgb(43, 45, 49))
    embed.set_author(name=actor_name, icon_url=interaction.user.display_avatar.url)
    if media_pool:
        embed.set_image(url=random.choice(media_pool))

    await interaction.response.send_message(
        embed=embed, allowed_mentions=discord.AllowedMentions.none()
    )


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
    global mongo_client, lists_col, invite_archive_col, vouch_archive_col, audit_log_col, counters_col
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
        audit_log_col = db["list_audit_log"]
        counters_col = db["counters"]
        await lists_col.create_index("_id")
        await lists_col.create_index("key")
        await invite_archive_col.create_index("_id")
        await vouch_archive_col.create_index("_id")
        await audit_log_col.create_index("tx_num")
        await audit_log_col.create_index("actor_id")
        await audit_log_col.create_index("expires_at", expireAfterSeconds=0)
        print(
            f"Connected to MongoDB (db={db_name}, collections=lists,invite_archive,vouch_archive,list_audit_log).",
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


@bot.tree.command(name="slap", description="Slap a player (OwO style)")
@app_commands.describe(player="Mention, user ID, or name to slap")
async def slash_slap(interaction: discord.Interaction, player: str):
    await _send_owo_action(interaction, player, SLAP_LINES, SLAP_MEDIA)


@bot.tree.command(name="kill", description="Take out a player (OwO style)")
@app_commands.describe(player="Mention, user ID, or name to take out")
async def slash_kill(interaction: discord.Interaction, player: str):
    await _send_owo_action(interaction, player, KILL_LINES, KILL_MEDIA)


@bot.tree.command(name="listlog", description="View 7-day list edit logs with paging and undo")
@app_commands.describe(person="User ID/mention, or leave blank / 'all' for everyone")
async def slash_listlog(interaction: discord.Interaction, person: Optional[str] = None):
    if audit_log_col is None:
        await interaction.response.send_message("MongoDB is not connected.", ephemeral=True)
        return

    filter_mode = "all"
    target_actor_id: Optional[int] = None
    query: dict = {}

    if person and person.strip().lower() != "all":
        uid = parse_discord_id(person)
        if uid is None:
            await interaction.response.send_message(
                "Enter a valid user ID, mention, or `all`.", ephemeral=True
            )
            return
        filter_mode = "person"
        target_actor_id = uid
        query["actor_id"] = uid

    total = await audit_log_col.count_documents(query)
    total_pages = max(1, (total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
    cursor = audit_log_col.find(query).sort("tx_num", -1).limit(LOG_PAGE_SIZE)
    docs = [d async for d in cursor]

    view = ListLogView(
        interaction.user.id, filter_mode, target_actor_id, 0, total_pages, docs
    )
    await interaction.response.send_message(
        embed=view._build_embed(docs, 0, total, total_pages), view=view
    )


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

    new_doc = {
        "_id": clean,
        "name": clean,
        "key": key,
        "mode": "normal",
        "players": [],
        "invite_data": {},
        "vouch_data": {},
    }
    await lists_col.insert_one(new_doc)
    await record_list_audit(
        interaction.user.id,
        "create",
        clean,
        f"Created list **{clean}**.",
        {"_id": clean},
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

    old_doc_copy = dict(doc)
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
    await record_list_audit(
        interaction.user.id,
        "rename",
        clean_new,
        f"Renamed list **{old_label}** to **{clean_new}**.",
        {"old_doc": old_doc_copy, "new_id": clean_new},
    )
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

    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message(
            f"List **{normalize_list_name(list_name)}** not found.", ephemeral=True
        )
        return

    label = display_list_name(doc)
    snapshot = dict(doc)
    await lists_col.delete_one({"_id": doc["_id"]})
    await record_list_audit(
        interaction.user.id,
        "delete",
        label,
        f"Deleted list **{label}**.",
        snapshot,
    )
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
    old_mode = doc.get("mode", "normal")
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
    await record_list_audit(
        interaction.user.id,
        "mode",
        label,
        f"Changed **{label}** mode from `{old_mode}` to `{mode.value}`.",
        {"_id": doc["_id"], "old_mode": old_mode},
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
    prev_snapshot = {
        "_id": doc["_id"],
        "players": list(doc.get("players", [])),
        "invite_data": normalize_invite_map(doc),
        "vouch_data": normalize_vouch_map(doc),
    }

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
            summary = f"Added +{qty} invite(s) to <@{uid}> in **{label}**."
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
            summary = f"Subtracted -{qty} invite(s) from <@{uid}> in **{label}**."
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
        summary = f"Set <@{uid}> rank to {rank.value} in **{label}**."

    if vouch_rank is not None:
        msg += f"\nVouch rank: **{vouch_rank.value}**"
    if details is not None and details.strip():
        msg += f"\nDetails saved: `{details.strip()}`"

    await record_list_audit(interaction.user.id, "invite_edit", label, summary, prev_snapshot)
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
    prev_snapshot = {
        "_id": doc["_id"],
        "players": list(doc.get("players", [])),
        "invite_data": normalize_invite_map(doc),
        "vouch_data": normalize_vouch_map(doc),
    }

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
            summary = f"Added +{qty} vouch(es) to <@{uid}> in **{label}**."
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
            summary = f"Subtracted -{qty} vouch(es) from <@{uid}> in **{label}**."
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
        summary = f"Set <@{uid}> vouch rank to {vouch_rank.value} in **{label}**."

    if details is not None and details.strip():
        msg += f"\nDetails saved: `{details.strip()}`"

    await record_list_audit(interaction.user.id, "vouch_edit", label, summary, prev_snapshot)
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

    prev_snapshot = {
        "_id": doc["_id"],
        "players": list(doc.get("players", [])),
        "invite_data": normalize_invite_map(doc),
        "vouch_data": normalize_vouch_map(doc),
    }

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
    await record_list_audit(
        interaction.user.id,
        "add_player",
        label,
        f"Added <@{uid}> to **{label}**.",
        prev_snapshot,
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

    prev_snapshot = {
        "_id": doc["_id"],
        "players": list(doc.get("players", [])),
        "invite_data": normalize_invite_map(doc),
        "vouch_data": normalize_vouch_map(doc),
    }

    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$pull": {"players": uid},
            "$unset": {f"invite_data.{uid}": "", f"vouch_data.{uid}": ""},
        },
    )
    await record_list_audit(
        interaction.user.id,
        "remove_player",
        label,
        f"Removed <@{uid}> from **{label}**.",
        prev_snapshot,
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

    prev_snapshot = {
        "_id": doc["_id"],
        "players": list(doc.get("players", [])),
        "invite_data": normalize_invite_map(doc),
        "vouch_data": normalize_vouch_map(doc),
    }

    await lists_col.update_one(
        {"_id": doc["_id"]},
        {
            "$pull": {"players": uid},
            "$unset": {f"invite_data.{uid}": "", f"vouch_data.{uid}": ""},
        },
    )
    await record_list_audit(
        interaction.user.id,
        "remove_player",
        label,
        f"Removed `{uid}` from **{label}**.",
        prev_snapshot,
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

    if
