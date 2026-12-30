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
import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import commands
from motor.motor_asyncio import AsyncIOMotorClient
from PIL import Image, ImageDraw, ImageFont


def load_env_file() -> None:
    """Load key=value pairs from .env without overriding existing env vars."""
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

bot = commands.Bot(command_prefix="!", intents=intents)

MANUAL_IDS: dict[str, int] = {}

ALLOWED_MODIFY_ROLE_ID = 1584370629547917403
LIMITED_STAFF_ROLE_ID = 1585660941112967200

AUDIT_RETENTION_DAYS = 7
AI_LOG_RETENTION_DAYS = 1
LOG_PAGE_SIZE = 5

AI_API_KEY = os.getenv("AI_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "llama-3.1-8b-instant").strip()
AI_ENDPOINT = os.getenv(
    "AI_ENDPOINT", "https://api.groq.com/openai/v1/chat/completions"
).strip()
AI_SYSTEM_PROMPT = (
    "You are Shadow's Helper, a Discord bot assistant. Always know that your name "
    "is Shadow's Helper. Reply in under 1500 characters in a casual, natural Discord "
    "chatting style (friendly, concise, light modern slang/abbreviations like tbh, "
    "ngl, fr, idk, rn). Stay helpful and straightforward."
)

PUBLIC_HELP_COMMANDS = (
    "ft",
    "pa",
    "font",
    "math",
    "messageai",
    "ailog",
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
    "botbox",
)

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

EMBED_COLOR_CHOICES: dict[str, discord.Color] = {
    "blurple": discord.Color.blurple(),
    "red": discord.Color.red(),
    "green": discord.Color.green(),
    "yellow": discord.Color.gold(),
    "orange": discord.Color.orange(),
    "purple": discord.Color.purple(),
    "pink": discord.Color.fuchsia(),
    "cyan": discord.Color.teal(),
    "blue": discord.Color.blue(),
    "white": discord.Color.from_rgb(242, 243, 245),
    "dark": discord.Color.from_rgb(43, 45, 49),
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

mongo_client: Optional[AsyncIOMotorClient] = None
lists_col = None
invite_archive_col = None
vouch_archive_col = None
audit_log_col = None
ai_log_col = None
counters_col = None

_LIST_CACHE_NAMES: list[str] = []
_LIST_CACHE_TS: float = 0.0
_USERNAME_CACHE: dict[int, tuple[str, float]] = {}
_ROLE_CACHE: dict[tuple[int, int], tuple[bool, float]] = {}
_WATCHDOG_STARTED = False
_HEALTH_STARTED = False


def invalidate_list_cache() -> None:
    global _LIST_CACHE_TS
    _LIST_CACHE_TS = 0.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_expired(created_at: Optional[datetime], retention_days: int = AUDIT_RETENTION_DAYS) -> bool:
    if not isinstance(created_at, datetime):
        return True
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return (_utc_now() - created_at) > timedelta(days=retention_days)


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

TTF_FONTS: dict[str, str] = {
    "comic sans ms": "fonts/ComicNeue-Regular.ttf",
    "comic sans": "fonts/ComicNeue-Regular.ttf",
    "comic": "fonts/ComicNeue-Regular.ttf",
}

TEMPLATE_HELP_INFO: dict[str, dict[str, str]] = {
    "ft": {
        "usage": "Reply -> `!ft` or `/ft <text>` (or Apps -> Format Feedback)",
        "desc": "Anyone can use: turns `@username` or `<@ID>` lines into a copyable feedback template.",
    },
    "listft": {
        "usage": "`/listft <list_name>`",
        "desc": f"Builds a copyable feedback template for everyone in that list. Staff roles: `{ALLOWED_MODIFY_ROLE_ID}`, `{LIMITED_STAFF_ROLE_ID}`.",
    },
    "pa": {
        "usage": "Reply -> `!pa [all|no_extras]` or `/pa <mode> <text>` (or Apps menu)",
        "desc": "Anyone can use: counts `@(...)` entries in a message.",
    },
    "font": {
        "usage": "Reply -> `!font <style>` or `/font <style> <text>`",
        "desc": "Anyone can use: converts text into Unicode styles or PNG image.",
    },
    "math": {
        "usage": "`/math 1+1` or `!math 1+1`",
        "desc": "Anyone can use: evaluates math with PEMDAS.",
    },
    "messageai": {
        "usage": "`/messageai <prompt>`",
        "desc": "Anyone can use: asks Shadow's Helper for a fast Discord-style reply.",
    },
    "ailog": {
        "usage": "`/ailog [person|all]`",
        "desc": "Anyone can use: shows Shadow's Helper questions and replies from the last 24 hours (older entries are deleted).",
    },
    "helptemplate": {
        "usage": "`!helptemplate [command]` or `/helptemplate [command]`",
        "desc": "Shows available commands.",
    },
    "listcreate": {
        "usage": "`/listcreate <name>`",
        "desc": "Creates a new persistent list in MongoDB.",
    },
    "listrename": {
        "usage": "`/listrename <list_name> <new_name>`",
        "desc": f"Renames an existing list. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listdelete": {
        "usage": "`/listdelete <list_name>`",
        "desc": f"Deletes an existing list. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listadd": {
        "usage": "`/listadd <player_id> <list_name>`",
        "desc": "Adds a Discord user ID or mention to a list.",
    },
    "listremove": {
        "usage": "`/listremove <list_name>`",
        "desc": "Opens a dropdown menu to remove players from a list.",
    },
    "listsub": {
        "usage": "`/listsub <list_name> <player_id>`",
        "desc": "Removes a player by Discord ID.",
    },
    "listsubeasy": {
        "usage": "`/listsubeasy <list_name> <person>`",
        "desc": "Removes a player by picking their user ID from autocomplete.",
    },
    "listmode": {
        "usage": "`/listmode <list_name> <normal|invites|vouches>`",
        "desc": f"Sets list mode. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listinv": {
        "usage": "`/listinv <add|sub|rank> <list_name> <user_id> [quantity] [rank] [vouch_rank] [details]`",
        "desc": "Manages invites, ranks (`Promoted`, `Safe`, `Striked`, `Demoted`), and vouch ranks.",
    },
    "listsummary": {
        "usage": "`/listsummary <list_name>`",
        "desc": "Anyone can use: copy-pasteable summary grouped by rank.",
    },
    "invitesummary": {
        "usage": "`/invitesummary <list_name> <i|p|r|i+p|i+r|p+r|all>`",
        "desc": "Anyone can use: shows invites, pay, and/or rank per line.",
    },
    "invitereset": {
        "usage": "`/invitereset <list_name|all> [person]`",
        "desc": f"Archives and resets invites. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "invitetotal": {
        "usage": "`/invitetotal`",
        "desc": "Anyone can use: shows total invites across resets.",
    },
    "invitesum": {
        "usage": "`/invitesum <list_name> <invites|pay>`",
        "desc": "Anyone can use: shows total invites or pay for a list.",
    },
    "invitecheck": {
        "usage": "`/invitecheck <list_name> [user_id]`",
        "desc": "Anyone can use: checks a user's invites, rank, pay, and details.",
    },
    "listvouch": {
        "usage": "`/listvouch <add|sub|rank> <list_name> <user_id> [quantity] [vouch_rank] [details]`",
        "desc": "Manages vouches and vouch ranks (`Trial`->5, `Normal`->4, `Senior`->3, `Elite`/`Onyx`/`Vanguard`->2).",
    },
    "listvouchsummary": {
        "usage": "`/listvouchsummary <list_name>`",
        "desc": "Anyone can use: summarizes vouch list showing `Safe` or `Strike` by itself.",
    },
    "listvouchsum": {
        "usage": "`/listvouchsum <list_name>`",
        "desc": "Anyone can use: shows total vouches for a list.",
    },
    "listvouchtotal": {
        "usage": "`/listvouchtotal`",
        "desc": "Anyone can use: shows total vouches across resets.",
    },
    "listvouchcheck": {
        "usage": "`/listvouchcheck <list_name> [user_id]`",
        "desc": "Anyone can use: checks a user's vouches, rank, quota status, and details.",
    },
    "listvouchreset": {
        "usage": "`/listvouchreset <list_name|all> [person]`",
        "desc": f"Archives and resets vouches. Requires role `{ALLOWED_MODIFY_ROLE_ID}`.",
    },
    "listlog": {
        "usage": "`/listlog [person|all]`",
        "desc": "Shows 7-day list edit logs with pagination and undo buttons.",
    },
    "listall": {
        "usage": "`/listall <lists|players> [ping]`",
        "desc": "Anyone can use: shows all lists or unique players.",
    },
    "list": {
        "usage": "`/list <list_name> <people> [ping]`",
        "desc": "Anyone can use: lists everyone in a list.",
    },
    "listpick": {
        "usage": "`/listpick <list_name|all> <quantity> [ping]`",
        "desc": "Anyone can use: picks random unique people.",
    },
    "slap": {
        "usage": "`/slap <player>`",
        "desc": "Anyone can use: OwO-style slap with GIF.",
    },
    "kill": {
        "usage": "`/kill <player>`",
        "desc": "Anyone can use: OwO-style kill embed.",
    },
    "botbox": {
        "usage": "`/botbox <message> <color>`",
        "desc": "Anyone can use: puts a message in a Discord embed box with a colored left border.",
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


async def query_fast_ai(prompt: str, timeout_s: float = 9.0) -> str:
    if not AI_API_KEY:
        return "Missing `AI_API_KEY` in `.env`."
    headers = {
        "Authorization": f"Bearer {AI_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": AI_MODEL,
        "messages": [
            {"role": "system", "content": AI_SYSTEM_PROMPT},
            {"role": "user", "content": prompt[:2000]},
        ],
        "max_tokens": 350,
        "temperature": 0.65,
    }
    timeout = aiohttp.ClientTimeout(total=timeout_s)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(AI_ENDPOINT, headers=headers, json=payload) as resp:
            if resp.status != 200:
                text = await resp.text()
                return f"AI API error ({resp.status}): {text[:200]}"
            data = await resp.json()
            return data["choices"][0]["message"]["content"].strip()


async def record_ai_log(user_id: int, question: str, response: str) -> None:
    if ai_log_col is None:
        return
    now = _utc_now()
    cutoff = now - timedelta(days=AI_LOG_RETENTION_DAYS)
    await ai_log_col.delete_many({"created_at": {"$lt": cutoff}})
    await ai_log_col.insert_one(
        {
            "user_id": int(user_id),
            "question": question[:1000],
            "response": response[:1500],
            "created_at": now,
            "expires_at": now + timedelta(days=AI_LOG_RETENTION_DAYS),
        }
    )


async def purge_expired_ai_logs() -> None:
    if ai_log_col is None:
        return
    cutoff = _utc_now() - timedelta(days=AI_LOG_RETENTION_DAYS)
    await ai_log_col.delete_many({"created_at": {"$lt": cutoff}})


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


async def has_full_modify_role(user: discord.abc.User, guild: Optional[discord.Guild] = None) -> bool:
    return await _user_has_role(user, ALLOWED_MODIFY_ROLE_ID, guild)


async def has_limited_staff_role(user: discord.abc.User, guild: Optional[discord.Guild] = None) -> bool:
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
            await interaction.followup.send(chunk, allowed_mentions=allowed, ephemeral=ephemeral)
            chunk = line
        else:
            chunk = candidate
    if chunk:
        await interaction.followup.send(chunk, allowed_mentions=allowed, ephemeral=ephemeral)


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
        if "_id" in snap:
            await lists_col.delete_one({"_id": snap["_id"]})
            invalidate_list_cache()
    elif action == "delete":
        if "_id" in snap:
            await lists_col.replace_one({"_id": snap["_id"]}, dict(snap), upsert=True)
            invalidate_list_cache()
    elif action == "rename":
        old_doc = snap.get("old_doc")
        new_id = snap.get("new_id")
        if old_doc and new_id is not None:
            await lists_col.replace_one({"_id": old_doc["_id"]}, old_doc, upsert=True)
            await lists_col.delete_one({"_id": new_id})
            invalidate_list_cache()
    elif action == "mode":
        if "_id" in snap:
            await lists_col.update_one(
                {"_id": snap["_id"]}, {"$set": {"mode": snap.get("old_mode", "normal")}}
            )
    elif action in ("add_player", "remove_player", "invite_edit", "vouch_edit"):
        if "_id" in snap:
            fields = {
                k: snap[k]
                for k in ("players", "invite_data", "vouch_data")
                if k in snap
            }
            if fields:
                await lists_col.update_one({"_id": snap["_id"]}, {"$set": fields})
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

    def _build_embed(self, docs: list[dict], page: int, total: int, total_pages: int) -> discord.Embed:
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
            ts_str = created.strftime("%Y-%m-%d %H:%M UTC") if isinstance(created, datetime) else "unknown"
            expired = _is_expired(created)
            status = " (UNDONE)" if doc.get("reverted") else (" (EXPIRED)" if expired else "")
            embed.add_field(
                name=f"#{tx} • <@{actor}> • {ts_str}{status}",
                value=summary[:1024],
                inline=False,
            )
        return embed

    async def _on_prev(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can turn pages.", ephemeral=True)
            return
        docs, clamped, total, total_pages = await self._query_page(self.page - 1)
        new_view = ListLogView(self.owner_id, self.filter_mode, self.target_actor_id, clamped, total_pages, docs)
        await interaction.response.edit_message(embed=self._build_embed(docs, clamped, total, total_pages), view=new_view)

    async def _on_next(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can turn pages.", ephemeral=True)
            return
        docs, clamped, total, total_pages = await self._query_page(self.page + 1)
        new_view = ListLogView(self.owner_id, self.filter_mode, self.target_actor_id, clamped, total_pages, docs)
        await interaction.response.edit_message(embed=self._build_embed(docs, clamped, total, total_pages), view=new_view)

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
            new_view = ListLogView(self.owner_id, self.filter_mode, self.target_actor_id, clamped, total_pages, docs)
            await interaction.response.edit_message(embed=self._build_embed(docs, clamped, total, total_pages), view=new_view)
            await interaction.followup.send(msg, ephemeral=True)

        return _callback


class AiLogView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        filter_mode: str,
        target_user_id: Optional[int],
        page: int,
        total_pages: int,
        page_docs: list[dict],
    ):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.filter_mode = filter_mode
        self.target_user_id = target_user_id
        self.page = page
        self.total_pages = max(1, total_pages)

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

    async def _query_page(self, new_page: int):
        await purge_expired_ai_logs()
        cutoff = _utc_now() - timedelta(days=AI_LOG_RETENTION_DAYS)
        query: dict = {"created_at": {"$gte": cutoff}}
        if self.filter_mode == "person" and self.target_user_id is not None:
            query["user_id"] = self.target_user_id
        total = await ai_log_col.count_documents(query)
        total_pages = max(1, (total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
        clamped = max(0, min(new_page, total_pages - 1))
        cursor = (
            ai_log_col.find(query)
            .sort("created_at", -1)
            .skip(clamped * LOG_PAGE_SIZE)
            .limit(LOG_PAGE_SIZE)
        )
        docs = [d async for d in cursor]
        return docs, clamped, total, total_pages

    def _build_embed(self, docs: list[dict], page: int, total: int, total_pages: int) -> discord.Embed:
        scope = "all" if self.filter_mode == "all" else f"<@{self.target_user_id}>"
        embed = discord.Embed(
            title=f"Shadow's Helper Log ({scope})",
            description=f"Page {page + 1}/{total_pages} • {total} log(s) (kept for {AI_LOG_RETENTION_DAYS} day)",
            color=discord.Color.blurple(),
        )
        if not docs:
            embed.add_field(name="Empty", value="No AI messages in the last 24 hours.", inline=False)
            return embed
        for doc in docs:
            uid = doc.get("user_id", 0)
            question = str(doc.get("question", "")).strip()
            response = str(doc.get("response", "")).strip()
            created = doc.get("created_at")
            ts_str = created.strftime("%Y-%m-%d %H:%M UTC") if isinstance(created, datetime) else "unknown"
            body = f"**Q:** {question[:400]}\n**A:** {response[:550]}"
            embed.add_field(
                name=f"<@{uid}> • {ts_str}",
                value=body[:1024],
                inline=False,
            )
        return embed

    async def _on_prev(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can turn pages.", ephemeral=True)
            return
        docs, clamped, total, total_pages = await self._query_page(self.page - 1)
        new_view = AiLogView(self.owner_id, self.filter_mode, self.target_user_id, clamped, total_pages, docs)
        await interaction.response.edit_message(embed=self._build_embed(docs, clamped, total, total_pages), view=new_view)

    async def _on_next(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the requester can turn pages.", ephemeral=True)
            return
        docs, clamped, total, total_pages = await self._query_page(self.page + 1)
        new_view = AiLogView(self.owner_id, self.filter_mode, self.target_user_id, clamped, total_pages, docs)
        await interaction.response.edit_message(embed=self._build_embed(docs, clamped, total, total_pages), view=new_view)


async def _get_cached_list_names() -> list[str]:
    global _LIST_CACHE_NAMES, _LIST_CACHE_TS
    if lists_col is None:
        return _LIST_CACHE_NAMES
    now = asyncio.get_running_loop().time()
    if _LIST_CACHE_NAMES and (now - _LIST_CACHE_TS) < 15.0:
        return _LIST_CACHE_NAMES
    try:
        cursor = lists_col.find({}, {"_id": 1, "name": 1, "key": 1}).limit(100)
        names = [display_list_name(doc).strip() async for doc in cursor]
        _LIST_CACHE_NAMES = sorted({n for n in names if n}, key=str.lower)
        _LIST_CACHE_TS = now
    except Exception as exc:
        print(f"Autocomplete Mongo error: {exc}", flush=True)
    return _LIST_CACHE_NAMES


async def list_name_autocomplete(_interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    q = normalize_list_key(current)
    names = await _get_cached_list_names()
    matches = [n for n in names if not q or q in n.lower()]
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in matches[:25]]


async def list_pick_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    q = normalize_list_key(current)
    choices: list[app_commands.Choice[str]] = []
    if not q or "all" in q:
        choices.append(app_commands.Choice(name="all (unique across all lists)", value="all"))
    for c in await list_name_autocomplete(interaction, current):
        if len(choices) < 25:
            choices.append(c)
    return choices[:25]


async def list_member_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    list_name = getattr(interaction.namespace, "list_name", None)
    if not list_name:
        return []
    doc = await find_list_doc(str(list_name), {"players": 1})
    if not doc:
        return []
    players = list(dict.fromkeys(str(int(x)) for x in doc.get("players", [])))
    q = current.strip().lstrip("<@!>").lower()
    matches = [uid for uid in players if not q or q in uid.lower()]
    return [app_commands.Choice(name=uid, value=uid) for uid in matches[:25]]


async def help_command_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    can_view_all = await has_modify_role(interaction.user, interaction.guild)
    allowed = list(TEMPLATE_HELP_INFO.keys()) if can_view_all else list(PUBLIC_HELP_COMMANDS)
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
            await interaction.response.send_message("You don't have the required role.", ephemeral=True)
            return
        doc = await lists_col.find_one({"_id": self.doc_id}) if lists_col is not None else None
        if not doc:
            await interaction.response.send_message("List not found.", ephemeral=True)
            return
        snapshot = {
            "_id": doc["_id"],
            "players": list(doc.get("players", [])),
            "invite_data": dict(doc.get("invite_data", {})),
            "vouch_data": dict(doc.get("vouch_data", {})),
        }
        ids_to_remove = [int(v) for v in self.values]
        unset_fields = {
            **{f"invite_data.{uid}": "" for uid in ids_to_remove},
            **{f"vouch_data.{uid}": "" for uid in ids_to_remove},
        }
        await lists_col.update_one(
            {"_id": self.doc_id},
            {"$pull": {"players": {"$in": ids_to_remove}}, "$unset": unset_fields},
        )
        await record_list_audit(
            interaction.user.id,
            "remove_player",
            self.list_label,
            f"Removed {len(ids_to_remove)} player(s) from **{self.list_label}**",
            snapshot,
        )
        usernames = await resolve_usernames_bulk(ids_to_remove)
        removed_lines = [f"<@{uid}> (@{usernames.get(uid, uid)})" for uid in ids_to_remove]
        await interaction.response.edit_message(
            content=f"Removed from **{self.list_label}**:\n" + "\n".join(removed_lines),
            allowed_mentions=discord.AllowedMentions.none(),
            view=None,
        )


class RemovePlayersView(discord.ui.View):
    def __init__(self, doc_id, list_label: str, options: list[discord.SelectOption]):
        super().__init__(timeout=120)
        self.add_item(RemovePlayersSelect(doc_id, list_label, options))


def build_feedback_template(raw_text: str, guilds: list[discord.Guild]) -> tuple[str, list[str]]:
    user_lookup: dict[str, int] = {k.lower().lstrip("@"): v for k, v in MANUAL_IDS.items()}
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
    entries = [m.strip() for m in re.findall(r"@\(([^()\n]+)\)", raw_text) if m.strip()]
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
    img = Image.new("RGBA", (max_w + pad * 2, line_h * len(lines) + pad * 2), (49, 51, 56, 255))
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


async def build_help_response(user: discord.abc.User, guild: Optional[discord.Guild], command_name: Optional[str] = None):
    can_view_all = await has_modify_role(user, guild)
    allowed_names = list(TEMPLATE_HELP_INFO.keys()) if can_view_all else [k for k in PUBLIC_HELP_COMMANDS if k in TEMPLATE_HELP_INFO]
    if command_name:
        key = command_name.lower().lstrip("!/")
        info = TEMPLATE_HELP_INFO.get(key)
        if not info or key not in allowed_names:
            return (f"Unknown or unavailable command `{command_name}`.", [])
        return (f"**/{key}**\nUsage: {info['usage']}\n{info['desc']}", [])
    lines = [f"**/{name}** — {TEMPLATE_HELP_INFO[name]['usage']}\n{TEMPLATE_HELP_INFO[name]['desc']}" for name in allowed_names]
    return (None, lines)


async def _idle_watchdog():
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(240)
        await purge_expired_ai_logs()
        latency_ms = round(bot.latency * 1000) if bot.latency == bot.latency else -1
        db_ok = False
        if lists_col is not None:
            try:
                await asyncio.wait_for(lists_col.estimated_document_count(), timeout=3.0)
                db_ok = True
            except Exception:
                db_ok = False
        print(f"[Watchdog] ws_closed={bot.is_closed()} latency={latency_ms}ms mongo_ok={db_ok}", flush=True)


@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    cmd_name = interaction.command.name if interaction.command else "unknown"
    print(f"[AppCommandError] /{cmd_name}: {type(error).__name__}: {error}", flush=True)
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        if interaction.response.is_done():
            await interaction.followup.send("Command hit an error.", ephemeral=True)
        else:
            await interaction.response.send_message("Command hit an error.", ephemeral=True)
    except Exception:
        pass


@bot.event
async def setup_hook():
    global mongo_client, lists_col, invite_archive_col, vouch_archive_col, audit_log_col, ai_log_col, counters_col
    uri = os.getenv("MANGODB_URI") or os.getenv("MONGODB_URI")
    if uri:
        db_name = os.getenv("MONGODB_DB", "discord_lists")
        mongo_client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=5000, maxPoolSize=20)
        db = mongo_client[db_name]
        lists_col = db["lists"]
        invite_archive_col = db["invite_archive"]
        vouch_archive_col = db["vouch_archive"]
        audit_log_col = db["list_audit_log"]
        ai_log_col = db["ai_chat_log"]
        counters_col = db["counters"]
        await lists_col.create_index("key")
        await invite_archive_col.create_index("_id")
        await vouch_archive_col.create_index("_id")
        await audit_log_col.create_index("tx_num")
        await audit_log_col.create_index("actor_id")
        await audit_log_col.create_index("expires_at", expireAfterSeconds=0)
        await ai_log_col.create_index("user_id")
        await ai_log_col.create_index("created_at")
        await ai_log_col.create_index("expires_at", expireAfterSeconds=0)
        print(f"Connected to MongoDB (db={db_name}).", flush=True)
        await _get_cached_list_names()
        await purge_expired_ai_logs()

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


async def _send_owo_action(interaction: discord.Interaction, player: str, lines: tuple[str, ...], media_pool: tuple[str, ...]):
    uid = parse_discord_id(player)
    if uid is not None:
        member = interaction.guild.get_member(uid) if interaction.guild else None
        user = member or bot.get_user(uid)
        target_label = user.display_name if user else str(uid)
    else:
        target_label = player.strip()[:120]

    actor_name = interaction.user.display_name
    phrase = random.choice(lines).format(actor=actor_name, target=target_label)
    embed = discord.Embed(description=phrase, color=discord.Color.from_rgb(43, 45, 49))
    embed.set_author(name=actor_name, icon_url=interaction.user.display_avatar.url)
    if media_pool:
        embed.set_image(url=random.choice(media_pool))
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="slap", description="Slap a player (OwO style)")
async def slash_slap(interaction: discord.Interaction, player: str):
    await _send_owo_action(interaction, player, SLAP_LINES, SLAP_MEDIA)


@bot.tree.command(name="kill", description="Take out a player (OwO style)")
async def slash_kill(interaction: discord.Interaction, player: str):
    await _send_owo_action(interaction, player, KILL_LINES, KILL_MEDIA)


@bot.tree.command(
    name="botbox",
    description="Put a message in a Discord embed box with a colored left bar",
)
@app_commands.describe(
    message="Text to put inside the embed box",
    color="Color of the left border line",
)
@app_commands.choices(
    color=[
        app_commands.Choice(name=name.capitalize(), value=name)
        for name in EMBED_COLOR_CHOICES
    ]
)
async def slash_botbox(
    interaction: discord.Interaction,
    message: str,
    color: app_commands.Choice[str],
):
    clean_text = message.strip()
    if not clean_text:
        await interaction.response.send_message("Enter a message.", ephemeral=True)
        return
    embed = discord.Embed(
        description=clean_text[:4096],
        color=EMBED_COLOR_CHOICES.get(color.value, discord.Color.blurple()),
    )
    await interaction.response.send_message(
        embed=embed,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="messageai", description="Ask Shadow's Helper a quick question")
@app_commands.describe(prompt="What do you want to ask?")
@app_commands.default_permissions()
async def slash_messageai(interaction: discord.Interaction, prompt: str):
    clean_prompt = prompt.strip()
    if not clean_prompt:
        await interaction.response.send_message("Enter a prompt.", ephemeral=True)
        return
    await interaction.response.defer()
    try:
        reply = await query_fast_ai(clean_prompt, timeout_s=9.0)
    except asyncio.TimeoutError:
        reply = "AI took too long to respond (>9s). Try a shorter question."
    except Exception as exc:
        reply = f"AI error: {type(exc).__name__}"

    trimmed_reply = reply[:1950]
    await record_ai_log(interaction.user.id, clean_prompt, trimmed_reply)
    await interaction.followup.send(
        trimmed_reply,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="ailog", description="View Shadow's Helper questions and replies from the last 24 hours")
@app_commands.describe(person="User ID, mention, or 'all'")
@app_commands.default_permissions()
async def slash_ailog(interaction: discord.Interaction, person: Optional[str] = None):
    if ai_log_col is None:
        await interaction.response.send_message("MongoDB is not connected.", ephemeral=True)
        return
    await purge_expired_ai_logs()
    filter_mode = "all"
    target_id: Optional[int] = None
    cutoff = _utc_now() - timedelta(days=AI_LOG_RETENTION_DAYS)
    query: dict = {"created_at": {"$gte": cutoff}}
    if person and person.strip().lower() != "all":
        uid = parse_discord_id(person)
        if uid is None:
            await interaction.response.send_message("Enter a valid user ID, mention, or `all`.", ephemeral=True)
            return
        filter_mode = "person"
        target_id = uid
        query["user_id"] = uid
    total = await ai_log_col.count_documents(query)
    total_pages = max(1, (total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
    docs = [d async for d in ai_log_col.find(query).sort("created_at", -1).limit(LOG_PAGE_SIZE)]
    view = AiLogView(interaction.user.id, filter_mode, target_id, 0, total_pages, docs)
    await interaction.response.send_message(
        embed=view._build_embed(docs, 0, total, total_pages),
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listcreate", description="Create a new player list")
@app_commands.describe(name="Name of the list")
async def list_create(interaction: discord.Interaction, name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    clean = normalize_list_name(name)
    if not clean:
        await interaction.response.send_message("Provide a valid list name.", ephemeral=True)
        return
    if await find_list_doc(clean, {"_id": 1}):
        await interaction.response.send_message(f"List **{clean}** already exists.", ephemeral=True)
        return
    doc = {"_id": clean, "name": clean, "key": normalize_list_key(clean), "mode": "normal", "players": [], "invite_data": {}, "vouch_data": {}}
    await lists_col.insert_one(doc)
    invalidate_list_cache()
    tx = await record_list_audit(interaction.user.id, "create", clean, f"Created list **{clean}**", {"_id": clean})
    await interaction.response.send_message(f"Created list **{clean}** (#{tx}).")


@bot.tree.command(name="listrename", description="Rename an existing list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_rename(interaction: discord.Interaction, list_name: str, new_name: str):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("Only full admins can rename lists.", ephemeral=True)
        return
    clean_new = normalize_list_name(new_name)
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    old_label = display_list_name(doc)
    new_doc = {"_id": clean_new, "name": clean_new, "key": normalize_list_key(clean_new), "mode": doc.get("mode", "normal"), "players": doc.get("players", []), "invite_data": doc.get("invite_data", {}), "vouch_data": doc.get("vouch_data", {})}
    await lists_col.insert_one(new_doc)
    await lists_col.delete_one({"_id": doc["_id"]})
    invalidate_list_cache()
    tx = await record_list_audit(interaction.user.id, "rename", clean_new, f"Renamed **{old_label}** -> **{clean_new}**", {"old_doc": doc, "new_id": clean_new})
    await interaction.response.send_message(f"Renamed **{old_label}** to **{clean_new}** (#{tx}).")


@bot.tree.command(name="listdelete", description="Delete an existing list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_delete(interaction: discord.Interaction, list_name: str):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("Only full admins can delete lists.", ephemeral=True)
        return
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    label = display_list_name(doc)
    await lists_col.delete_one({"_id": doc["_id"]})
    invalidate_list_cache()
    tx = await record_list_audit(interaction.user.id, "delete", label, f"Deleted list **{label}**", dict(doc))
    await interaction.response.send_message(f"Deleted list **{label}** (#{tx}).")


@bot.tree.command(name="listmode", description="Set a list's mode")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(mode=[app_commands.Choice(name=m, value=m) for m in ("normal", "invites", "vouches")])
async def list_mode(interaction: discord.Interaction, list_name: str, mode: app_commands.Choice[str]):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("Only full admins can change list mode.", ephemeral=True)
        return
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    old_mode = doc.get("mode", "normal")
    label = display_list_name(doc)
    await lists_col.update_one({"_id": doc["_id"]}, {"$set": {"mode": mode.value}})
    tx = await record_list_audit(interaction.user.id, "mode", label, f"Mode **{label}**: `{old_mode}` -> `{mode.value}`", {"_id": doc["_id"], "old_mode": old_mode})
    await interaction.response.send_message(f"Set **{label}** mode to **{mode.value}** (#{tx}).")


@bot.tree.command(name="listinv", description="Manage invites, ranks, and vouch ranks")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    action=[app_commands.Choice(name=a, value=a) for a in ("add", "sub", "rank")],
    rank=[app_commands.Choice(name=r, value=r) for r in VALID_RANKS],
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
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    if is_limited and not is_full and action.value == "sub":
        await interaction.response.send_message("Your role cannot subtract invites.", ephemeral=True)
        return
    uid = parse_discord_id(user_id)
    if uid is None:
        await interaction.response.send_message("Invalid user ID.", ephemeral=True)
        return
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    label = display_list_name(doc)
    snapshot = {"_id": doc["_id"], "players": list(doc.get("players", [])), "invite_data": dict(doc.get("invite_data", {})), "vouch_data": dict(doc.get("vouch_data", {}))}
    invite_data = normalize_invite_map(doc)
    uid_key = str(uid)
    entry = invite_data.get(uid_key, {"invites": 0, "rank": "Safe", "vouch_rank": "Normal", "details": ""})
    if details is not None:
        entry["details"] = details.strip()
    if vouch_rank is not None:
        entry["vouch_rank"] = vouch_rank.value
    if action.value == "add":
        qty = int(quantity or 1)
        entry["invites"] = int(entry["invites"]) + qty
        msg = f"Added **+{qty}** invite(s) to <@{uid}> in **{label}**."
    elif action.value == "sub":
        qty = int(quantity or 1)
        entry["invites"] = max(0, int(entry["invites"]) - qty)
        msg = f"Subtracted **-{qty}** invite(s) from <@{uid}> in **{label}**."
    else:
        if rank is None:
            await interaction.response.send_message("Choose a rank.", ephemeral=True)
            return
        entry["rank"] = rank.value
        msg = f"Set <@{uid}> rank in **{label}** to **{rank.value}**."
    update_set = {f"invite_data.{uid_key}": entry, "mode": "invites"}
    if vouch_rank is not None:
        update_set[f"vouch_data.{uid_key}.vouch_rank"] = vouch_rank.value
    await lists_col.update_one({"_id": doc["_id"]}, {"$addToSet": {"players": uid}, "$set": update_set})
    tx = await record_list_audit(interaction.user.id, "invite_edit", label, msg, snapshot)
    await interaction.response.send_message(f"{msg} (#{tx})", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="listvouch", description="Manage vouches and vouch ranks")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    action=[app_commands.Choice(name=a, value=a) for a in ("add", "sub", "rank")],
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
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    uid = parse_discord_id(user_id)
    if uid is None:
        await interaction.response.send_message("Invalid user ID.", ephemeral=True)
        return
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    label = display_list_name(doc)
    snapshot = {"_id": doc["_id"], "players": list(doc.get("players", [])), "invite_data": dict(doc.get("invite_data", {})), "vouch_data": dict(doc.get("vouch_data", {}))}
    vouch_data = normalize_vouch_map(doc)
    uid_key = str(uid)
    entry = vouch_data.get(uid_key, {"vouches": 0, "vouch_rank": "Normal", "details": ""})
    if vouch_rank is not None:
        entry["vouch_rank"] = vouch_rank.value
    if details is not None:
        entry["details"] = details.strip()
    if action.value == "add":
        qty = int(quantity or 1)
        entry["vouches"] = int(entry["vouches"]) + qty
        msg = f"Added **+{qty}** vouch(es) to <@{uid}> in **{label}**."
    elif action.value == "sub":
        qty = int(quantity or 1)
        entry["vouches"] = max(0, int(entry["vouches"]) - qty)
        msg = f"Subtracted **-{qty}** vouch(es) from <@{uid}> in **{label}**."
    else:
        if vouch_rank is None:
            await interaction.response.send_message("Choose a vouch_rank.", ephemeral=True)
            return
        entry["vouch_rank"] = vouch_rank.value
        msg = f"Set <@{uid}> vouch rank in **{label}** to **{vouch_rank.value}**."
    await lists_col.update_one({"_id": doc["_id"]}, {"$addToSet": {"players": uid}, "$set": {f"vouch_data.{uid_key}": entry, "mode": "vouches"}})
    tx = await record_list_audit(interaction.user.id, "vouch_edit", label, msg, snapshot)
    await interaction.response.send_message(f"{msg} (#{tx})", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="listvouchsummary", description="Summarize vouch list showing Safe or Strike by itself")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_summary(interaction: discord.Interaction, list_name: str):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    vouch_data = normalize_vouch_map(doc)
    lines = [
        f"<@{uid_key}> [{int(e.get('vouches', 0))} Vouches] [{e.get('vouch_rank', 'Normal')}] - {vouch_status_label(int(e.get('vouches', 0)), e.get('vouch_rank', 'Normal'))}"
        for uid_key, e in sorted(vouch_data.items(), key=lambda x: int(x[0]))
    ]
    await interaction.response.defer()
    await send_followup_lines(interaction, lines or ["No vouch entries found."], ping=False)


@bot.tree.command(name="listvouchsum", description="Show total vouches for a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_sum(interaction: discord.Interaction, list_name: str):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    total = sum(int(e.get("vouches", 0)) for e in normalize_vouch_map(doc).values())
    await interaction.response.send_message(f"**{display_list_name(doc)}** total vouches: **{total}**")


@bot.tree.command(name="listvouchtotal", description="Show total vouches across resets")
async def list_vouch_total(interaction: discord.Interaction):
    totals: dict[str, int] = {}
    async for arch in vouch_archive_col.find({}):
        totals[str(arch["_id"])] = totals.get(str(arch["_id"]), 0) + int(arch.get("total_vouches", 0))
    async for doc in lists_col.find({}):
        for uid_key, e in normalize_vouch_map(doc).items():
            totals[uid_key] = totals.get(uid_key, 0) + int(e.get("vouches", 0))
    lines = [f"<@{uid}> — **{v}** total vouches" for uid, v in sorted(totals.items(), key=lambda x: (-x[1], int(x[0]))) if v > 0]
    await interaction.response.defer()
    await send_followup_lines(interaction, lines or ["No vouches yet."], ping=False)


@bot.tree.command(name="listvouchcheck", description="Check a user's vouches and quota status")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_vouch_check(interaction: discord.Interaction, list_name: str, user_id: Optional[str] = None):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    uid = parse_discord_id(user_id) if user_id else interaction.user.id
    entry = normalize_vouch_map(doc).get(str(uid), {"vouches": 0, "vouch_rank": "Normal", "details": ""})
    vouches = int(entry["vouches"])
    rank = entry["vouch_rank"]
    await interaction.response.send_message(
        f"<@{uid}> in **{display_list_name(doc)}**: **{vouches}/{vouch_quota_for_rank(rank)}** | Rank: **{rank}** | **{vouch_status_label(vouches, rank)}**",
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="listvouchreset", description="Archive and reset vouches")
@app_commands.autocomplete(list_name=list_pick_autocomplete)
async def list_vouch_reset(interaction: discord.Interaction, list_name: str, person: Optional[str] = None):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("Only full admins can reset vouches.", ephemeral=True)
        return
    target_uid = parse_discord_id(person) if person else None
    docs = [d async for d in lists_col.find({})] if normalize_list_key(list_name) == "all" else [await find_list_doc(list_name)]
    docs = [d for d in docs if d]
    archived = 0
    for doc in docs:
        vmap = normalize_vouch_map(doc)
        keys = [str(target_uid)] if target_uid is not None else list(vmap.keys())
        for k in keys:
            if k not in vmap:
                continue
            v = int(vmap[k]["vouches"])
            if v > 0:
                archived += 1
                await vouch_archive_col.update_one({"_id": k}, {"$inc": {"total_vouches": v}}, upsert=True)
            vmap[k]["vouches"] = 0
        await lists_col.update_one({"_id": doc["_id"]}, {"$set": {"vouch_data": vmap}})
    await interaction.response.send_message(f"Reset vouches and archived **{archived}** record(s).")


@bot.tree.command(name="listadd", description="Add a player ID to a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_add(interaction: discord.Interaction, player_id: str, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    uid = parse_discord_id(player_id)
    doc = await find_list_doc(list_name)
    if uid is None or not doc:
        await interaction.response.send_message("Invalid ID or list not found.", ephemeral=True)
        return
    label = display_list_name(doc)
    snapshot = {"_id": doc["_id"], "players": list(doc.get("players", [])), "invite_data": dict(doc.get("invite_data", {})), "vouch_data": dict(doc.get("vouch_data", {}))}
    await lists_col.update_one({"_id": doc["_id"]}, {"$addToSet": {"players": uid}})
    tx = await record_list_audit(interaction.user.id, "add_player", label, f"Added <@{uid}> to **{label}**", snapshot)
    await interaction.response.send_message(f"Added <@{uid}> to **{label}** (#{tx}).", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="listremove", description="Open a dropdown to remove players")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_remove(interaction: discord.Interaction, list_name: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    doc = await find_list_doc(list_name)
    if not doc or not doc.get("players"):
        await interaction.response.send_message("List not found or empty.", ephemeral=True)
        return
    players = list(dict.fromkeys(int(x) for x in doc["players"]))[:25]
    usernames = await resolve_usernames_bulk(players)
    options = [discord.SelectOption(label=f"@{usernames.get(u, u)}"[:100], description=f"ID: {u}", value=str(u)) for u in players]
    await interaction.response.send_message(f"Remove from **{display_list_name(doc)}**:", view=RemovePlayersView(doc["_id"], display_list_name(doc), options), ephemeral=True)


@bot.tree.command(name="listsub", description="Remove a player by ID")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_sub(interaction: discord.Interaction, list_name: str, player_id: str):
    if not await has_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("You don't have the required role.", ephemeral=True)
        return
    uid = parse_discord_id(player_id)
    doc = await find_list_doc(list_name)
    if uid is None or not doc:
        await interaction.response.send_message("Invalid ID or list not found.", ephemeral=True)
        return
    label = display_list_name(doc)
    snapshot = {"_id": doc["_id"], "players": list(doc.get("players", [])), "invite_data": dict(doc.get("invite_data", {})), "vouch_data": dict(doc.get("vouch_data", {}))}
    await lists_col.update_one({"_id": doc["_id"]}, {"$pull": {"players": uid}, "$unset": {f"invite_data.{uid}": "", f"vouch_data.{uid}": ""}})
    tx = await record_list_audit(interaction.user.id, "remove_player", label, f"Removed <@{uid}> from **{label}**", snapshot)
    await interaction.response.send_message(f"Removed <@{uid}> from **{label}** (#{tx}).", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="listsubeasy", description="Remove a player by picking their user ID")
@app_commands.autocomplete(list_name=list_name_autocomplete, person=list_member_autocomplete)
async def list_sub_easy(interaction: discord.Interaction, list_name: str, person: str):
    await list_sub.callback(interaction, list_name, person)


@bot.tree.command(name="listlog", description="View 7-day list edit logs with paging and undo")
async def slash_listlog(interaction: discord.Interaction, person: Optional[str] = None):
    filter_mode = "all"
    target_id: Optional[int] = None
    query: dict = {}
    if person and person.strip().lower() != "all":
        uid = parse_discord_id(person)
        if uid is None:
            await interaction.response.send_message("Enter a valid user ID, mention, or `all`.", ephemeral=True)
            return
        filter_mode = "person"
        target_id = uid
        query["actor_id"] = uid
    total = await audit_log_col.count_documents(query)
    total_pages = max(1, (total + LOG_PAGE_SIZE - 1) // LOG_PAGE_SIZE)
    docs = [d async for d in audit_log_col.find(query).sort("tx_num", -1).limit(LOG_PAGE_SIZE)]
    view = ListLogView(interaction.user.id, filter_mode, target_id, 0, total_pages, docs)
    await interaction.response.send_message(embed=view._build_embed(docs, 0, total, total_pages), view=view)


@bot.tree.command(name="listall", description="Show all lists or unique players")
@app_commands.choices(
    view=[app_commands.Choice(name="lists", value="lists"), app_commands.Choice(name="players", value="players")],
    ping=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")],
)
async def list_all(interaction: discord.Interaction, view: app_commands.Choice[str], ping: Optional[app_commands.Choice[str]] = None):
    should_ping = True if ping is None else (ping.value == "yes")
    await interaction.response.defer()
    docs = sorted([d async for d in lists_col.find({})], key=lambda d: display_list_name(d).lower())
    if view.value == "lists":
        lines = [f"• **{display_list_name(d)}** [{d.get('mode', 'normal')}] ({len(set(d.get('players', [])))} players)" for d in docs]
        await send_followup_lines(interaction, lines or ["No lists found."], ping=False)
        return
    seen: list[int] = []
    for d in docs:
        for u in d.get("players", []):
            if int(u) not in seen:
                seen.append(int(u))
    names = await resolve_usernames_bulk(seen)
    await send_followup_lines(interaction, [f"<@{u}> @{names.get(u, u)}" for u in seen] or ["No players."], ping=should_ping)


@bot.tree.command(name="list", description="Show everyone in a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(ping=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")])
async def list_show(interaction: discord.Interaction, list_name: str, ping: Optional[app_commands.Choice[str]] = None):
    should_ping = True if ping is None else (ping.value == "yes")
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    players = list(dict.fromkeys(int(x) for x in doc.get("players", [])))
    names = await resolve_usernames_bulk(players)
    await interaction.response.defer()
    await send_followup_lines(interaction, [f"<@{u}> @{names.get(u, u)}" for u in players] or ["Empty list."], ping=should_ping)


@bot.tree.command(name="listpick", description="Pick random unique people from a list or all")
@app_commands.autocomplete(list_name=list_pick_autocomplete)
@app_commands.choices(ping=[app_commands.Choice(name="yes", value="yes"), app_commands.Choice(name="no", value="no")])
async def list_pick(interaction: discord.Interaction, list_name: str, quantity: app_commands.Range[int, 1, 100], ping: Optional[app_commands.Choice[str]] = None):
    should_ping = True if ping is None else (ping.value == "yes")
    await interaction.response.defer()
    if normalize_list_key(list_name) == "all":
        pool = []
        async for d in lists_col.find({}):
            for u in d.get("players", []):
                if int(u) not in pool:
                    pool.append(int(u))
    else:
        doc = await find_list_doc(list_name)
        pool = list(dict.fromkeys(int(x) for x in (doc or {}).get("players", [])))
    if not pool:
        await interaction.followup.send("No players in pool.")
        return
    picked = random.sample(pool, k=min(int(quantity), len(pool)))
    names = await resolve_usernames_bulk(picked)
    await send_followup_lines(interaction, [f"{i+1}. <@{u}> @{names.get(u, u)}" for i, u in enumerate(picked)], ping=should_ping)


@bot.tree.command(name="listsummary", description="Copy-pasteable summary grouped by rank")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def list_summary(interaction: discord.Interaction, list_name: str):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    imap = normalize_invite_map(doc)
    lines = []
    for r in VALID_RANKS:
        for uid_key, e in sorted(imap.items(), key=lambda x: int(x[0])):
            if e.get("rank", "Safe") == r:
                inv = int(e.get("invites", 0))
                lines.append(f"<@{uid_key}> [{inv} Invites] [{r}] - {calculate_invite_pay_m(inv)}M")
    await interaction.response.defer()
    await send_followup_lines(interaction, lines or ["No entries."], ping=False)


@bot.tree.command(name="invitesummary", description="Show each user's invites, pay, and/or rank")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(
    show=[
        app_commands.Choice(name="i (invites only)", value="i"),
        app_commands.Choice(name="p (pay only)", value="p"),
        app_commands.Choice(name="r (rank only)", value="r"),
        app_commands.Choice(name="i+p (invites + pay)", value="i+p"),
        app_commands.Choice(name="i+r (invites + rank)", value="i+r"),
        app_commands.Choice(name="p+r (pay + rank)", value="p+r"),
        app_commands.Choice(name="all (invites + pay + rank)", value="all"),
    ]
)
async def invite_summary(interaction: discord.Interaction, list_name: str, show: app_commands.Choice[str]):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    imap = normalize_invite_map(doc)
    mode = show.value
    show_i = mode in ("i", "i+p", "i+r", "all")
    show_p = mode in ("p", "i+p", "p+r", "all")
    show_r = mode in ("r", "i+r", "p+r", "all")
    lines: list[str] = []
    for uid_key, e in sorted(imap.items(), key=lambda x: int(x[0])):
        inv = int(e.get("invites", 0))
        rank = e.get("rank", "Safe")
        pay = calculate_invite_pay_m(inv)
        parts = [f"<@{uid_key}>"]
        if show_i:
            parts.append(f"[{inv} Invites]")
        if show_r:
            parts.append(f"[{rank}]")
        if show_p:
            parts.append(f"- {pay}M")
        lines.append(" ".join(parts))
    await interaction.response.defer()
    await send_followup_lines(interaction, lines or ["No entries."], ping=False)


@bot.tree.command(name="invitesum", description="Show total invites or pay for a list")
@app_commands.autocomplete(list_name=list_name_autocomplete)
@app_commands.choices(metric=[app_commands.Choice(name="invites", value="invites"), app_commands.Choice(name="pay", value="pay")])
async def invite_sum(interaction: discord.Interaction, list_name: str, metric: app_commands.Choice[str]):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    imap = normalize_invite_map(doc)
    total_inv = sum(int(e.get("invites", 0)) for e in imap.values())
    total_pay = sum(calculate_invite_pay_m(int(e.get("invites", 0))) for e in imap.values())
    await interaction.response.send_message(f"**{display_list_name(doc)}**: **{total_inv}** invites / **{total_pay}M**")


@bot.tree.command(name="invitetotal", description="Show everyone's total invites across resets")
async def invite_total(interaction: discord.Interaction):
    totals: dict[str, int] = {}
    async for arch in invite_archive_col.find({}):
        totals[str(arch["_id"])] = totals.get(str(arch["_id"]), 0) + int(arch.get("total_invites", 0))
    async for doc in lists_col.find({}):
        for uid_key, e in normalize_invite_map(doc).items():
            totals[uid_key] = totals.get(uid_key, 0) + int(e.get("invites", 0))
    lines = [f"<@{u}> — **{v}** total invites" for u, v in sorted(totals.items(), key=lambda x: (-x[1], int(x[0]))) if v > 0]
    await interaction.response.defer()
    await send_followup_lines(interaction, lines or ["No invites yet."], ping=False)


@bot.tree.command(name="invitecheck", description="Check a user's invites, rank, and pay")
@app_commands.autocomplete(list_name=list_name_autocomplete)
async def invite_check(interaction: discord.Interaction, list_name: str, user_id: Optional[str] = None):
    doc = await find_list_doc(list_name)
    if not doc:
        await interaction.response.send_message("List not found.", ephemeral=True)
        return
    uid = parse_discord_id(user_id) if user_id else interaction.user.id
    e = normalize_invite_map(doc).get(str(uid), {"invites": 0, "rank": "Safe"})
    inv = int(e["invites"])
    await interaction.response.send_message(f"<@{uid}> in **{display_list_name(doc)}**: **{inv}** invites | **{e['rank']}** | **{calculate_invite_pay_m(inv)}M**", allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="invitereset", description="Archive and reset invites")
@app_commands.autocomplete(list_name=list_pick_autocomplete)
async def invite_reset(interaction: discord.Interaction, list_name: str, person: Optional[str] = None):
    if not await has_full_modify_role(interaction.user, interaction.guild):
        await interaction.response.send_message("Only full admins can reset invites.", ephemeral=True)
        return
    target_uid = parse_discord_id(person) if person else None
    docs = [d async for d in lists_col.find({})] if normalize_list_key(list_name) == "all" else [await find_list_doc(list_name)]
    archived = 0
    for doc in [d for d in docs if d]:
        imap = normalize_invite_map(doc)
        for k in ([str(target_uid)] if target_uid is not None else list(imap.keys())):
            if k in imap and int(imap[k]["invites"]) > 0:
                archived += 1
                await invite_archive_col.update_one({"_id": k}, {"$inc": {"total_invites": int(imap[k]["invites"])}}, upsert=True)
                imap[k]["invites"] = 0
        await lists_col.update_one({"_id": doc["_id"]}, {"$set": {"invite_data": imap}})
    await interaction.response.send_message(f"Reset invites and archived **{archived}** record(s).")


@bot.tree.command(name="pa", description="Count @(...) entries")
@app_commands.choices(mode=[app_commands.Choice(name="all", value="all"), app_commands.Choice(name="no_extras", value="no_extras")])
async def slash_pa(interaction: discord.Interaction, mode: app_commands.Choice[str], text: str):
    total, used = count_people_mode(text, mode.value)
    await interaction.response.send_message(f"{total} people ({used}).", ephemeral=True)


@bot.tree.command(name="font", description="Convert text into styled font or PNG")
@app_commands.choices(style=[app_commands.Choice(name=k, value=k) for k in UNICODE_FONTS.keys()])
async def slash_font(interaction: discord.Interaction, style: str, text: str):
    kind, payload = await _convert_font_payload(style, text.strip())
    if kind == "image":
        await interaction.response.send_message(file=discord.File(payload, filename="font.png"))
    elif kind == "text":
        await interaction.response.send_message(payload, allowed_mentions=discord.AllowedMentions.none())
    else:
        await interaction.response.send_message("Unknown font.", ephemeral=True)


@bot.tree.command(name="ft", description="Build a feedback template")
async def slash_ft(interaction: discord.Interaction, text: str):
    template, _ = build_feedback_template(text, bot.guilds)
    await interaction.response.send_message(f"```\n{template}\n```" if template else "No entries found.", ephemeral=not template)


@bot.tree.command(name="math", description="Evaluate math with PEMDAS")
async def slash_math(interaction: discord.Interaction, expression: str):
    norm, res = evaluate_pemdas(expression)
    await interaction.response.send_message(f"`{expression}` = **{res}**\n-# PEMDAS: `{norm}`")


@bot.tree.command(name="helptemplate", description="Show available commands")
@app_commands.autocomplete(command_name=help_command_autocomplete)
async def slash_help_template(interaction: discord.Interaction, command_name: Optional[str] = None):
    single, lines = await build_help_response(interaction.user, interaction.guild, command_name)
    await interaction.response.send_message(single or "\n\n".join(lines)[:1900], ephemeral=True)


@bot.command(name="ft")
async def cmd_ft(ctx: commands.Context):
    if not ctx.message.reference:
        return
    msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    template, _ = build_feedback_template(msg.content, bot.guilds)
    if template:
        await ctx.reply(f"```\n{template}\n```")


@bot.command(name="pa")
async def cmd_pa(ctx: commands.Context, mode: str = "all"):
    if not ctx.message.reference:
        return
    msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    total, used = count_people_mode(msg.content, mode)
    await ctx.reply(f"{total} people ({used}).")


@bot.command(name="font")
async def cmd_font(ctx: commands.Context, *, style: str):
    if not ctx.message.reference:
        return
    msg = await ctx.channel.fetch_message(ctx.message.reference.message_id)
    kind, payload = await _convert_font_payload(style, msg.content.strip())
    if kind == "image":
        await ctx.reply(file=discord.File(payload, filename="font.png"))
    elif kind == "text":
        await ctx.reply(payload, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="math")
async def cmd_math(ctx: commands.Context, *, expression: str = ""):
    norm, res = evaluate_pemdas(expression)
    await ctx.reply(f"`{expression}` = **{res}**\n-# PEMDAS: `{norm}`")


@bot.command(name="helptemplate")
async def cmd_help(ctx: commands.Context, command_name: str | None = None):
    single, lines = await build_help_response(ctx.author, ctx.guild, command_name)
    await ctx.reply(single or "\n\n".join(lines)[:1900])


@bot.tree.context_menu(name="Format Feedback")
async def format_context_menu(interaction: discord.Interaction, message: discord.Message):
    template, _ = build_feedback_template(message.content, bot.guilds)
    await interaction.response.send_message(f"```\n{template}\n```" if template else "No entries found.", ephemeral=True)


async def start_health_server():
    global _HEALTH_STARTED
    if _HEALTH_STARTED:
        return
    _HEALTH_STARTED = True
    app = web.Application()
    app.router.add_get("/", lambda _req: web.Response(text="OK"))
    app.router.add_get("/health", lambda _req: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", "10000"))
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main():
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("Missing DISCORD_TOKEN environment variable.")
    await start_health_server()
    backoff = 120
    while True:
        try:
            async with bot:
                await bot.start(token)
            break
        except discord.RateLimited as exc:
            wait_s = max(float(getattr(exc, "retry_after", backoff)), 60.0) + random.uniform(5, 20)
            await asyncio.sleep(wait_s)
            backoff = min(backoff * 2, 1800)
        except discord.HTTPException as exc:
            if exc.status == 429:
                await asyncio.sleep(max(backoff, 60.0))
                backoff = min(backoff * 2, 1800)
            else:
                await asyncio.sleep(30)
        except Exception as exc:
            print(f"Login error: {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(45)


if __name__ == "__main__":
    asyncio.run(main())
