import os
import re
import uuid
import asyncio
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon import utils as tg_utils
from telethon.tl.types import MessageEntityTextUrl

import config_manager as cm

load_dotenv()

REQUIRED_ENV = ["TG_API_ID", "TG_API_HASH", "TG_SESSION_STRING", "DISCORD_TOKEN", "GIST_ID", "GITHUB_TOKEN"]
_missing = [name for name in REQUIRED_ENV if not os.getenv(name, "").strip()]
if _missing:
    raise SystemExit(f"❌ Missing required secrets: {', '.join(_missing)}. Add them in the Space settings.")

TG_API_ID = int(os.getenv("TG_API_ID").strip())
TG_API_HASH = os.getenv("TG_API_HASH").strip()
TG_SESSION_STRING = os.getenv("TG_SESSION_STRING").strip()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN").strip()

PORT = int(os.getenv("PORT", "7860"))
DOWNLOAD_DIR = "/tmp/downloads"
# Optional keep-alive: HF sets SPACE_HOST automatically. For a private Space,
# add an HF_TOKEN secret (read-only token) so the self-ping is authorized.
SPACE_HOST = os.getenv("SPACE_HOST", "").strip()
HF_TOKEN = os.getenv("HF_TOKEN", "").strip()

URL_REGEX = re.compile(r"https?://[^\s<>\"']+")

intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)

try:
    _tg_session = StringSession(TG_SESSION_STRING)
except Exception:
    raise SystemExit("❌ TG_SESSION_STRING is not a valid Telethon session string (check for missing characters or quotes).")
tg_client = TelegramClient(_tg_session, TG_API_ID, TG_API_HASH)


def short_id() -> str:
    return uuid.uuid4().hex[:6]


TUNIS = timezone(timedelta(hours=1))  # Tunisia is UTC+1 all year (no DST)


def parse_send_time(raw: str):
    """'21:00' -> '21:00' (zero-padded), or None if invalid/empty."""
    raw = (raw or "").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", raw)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return f"{h:02d}:{mi:02d}"


DAY_NAMES = {
    "الإثنين": 0, "الاثنين": 0, "الأثنين": 0,
    "الثلاثاء": 1,
    "الأربعاء": 2, "الاربعاء": 2,
    "الخميس": 3,
    "الجمعة": 4,
    "السبت": 5,
    "الأحد": 6, "الاحد": 6,
}


def day_from_text(text: str):
    """Weekday (Monday=0) named first in the post text, e.g. 'الخميس' -> 3, else None."""
    best = None
    for name, dow in DAY_NAMES.items():
        pos = text.find(name)
        if pos != -1 and (best is None or pos < best[0]):
            best = (pos, dow)
    return best[1] if best else None


def extract_urls(message, text: str) -> list:
    """Visible URLs plus hidden hyperlinks (text with a URL behind it), in order, no duplicates."""
    urls = []
    for u in URL_REGEX.findall(text):
        if u not in urls:
            urls.append(u)
    for ent in (getattr(message, "entities", None) or []):
        if isinstance(ent, MessageEntityTextUrl) and ent.url.startswith(("http://", "https://")) and ent.url not in urls:
            urls.append(ent.url)
    return urls


def split_list(raw: str) -> list:
    """'a | b|c' -> ['a', 'b', 'c']"""
    return [x.strip() for x in (raw or "").split("|") if x.strip()]


def text_has_keyword(rule, text: str) -> bool:
    """Link relays: no keywords = every post; otherwise the post must contain at least one."""
    keywords = rule.get("keywords") or []
    if not keywords:
        return True
    low = (text or "").lower()
    return any(k.lower() in low for k in keywords)


def file_name_matches(rule, name: str) -> bool:
    filters = rule.get("file_filters") or split_list(rule.get("file_filter", "*")) or ["*"]
    low = (name or "").lower()
    return any(f == "*" or f.lower() in low for f in filters)


AR_DAYS = ["الإثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]
EN_DAYS = {"mon": 0, "monday": 0, "tue": 1, "tuesday": 1, "wed": 2, "wednesday": 2, "thu": 3, "thursday": 3,
           "fri": 4, "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6}


def day_index(name: str):
    name = name.strip().lower()
    if name in EN_DAYS:
        return EN_DAYS[name]
    for ar, idx in DAY_NAMES.items():
        if name == ar or name == ar[2:]:  # with or without "ال"
            return idx
    return None


def parse_days(raw: str):
    """'الأحد-الخميس' (range, wraps around the week) or 'الأحد | الثلاثاء' (list) -> sorted weekday
    numbers (Monday=0). Returns None for empty input, or raises ValueError."""
    raw = (raw or "").strip()
    if not raw:
        return None
    range_parts = re.split(r"\s*(?:-|–|—|إلى|الى|to)\s*", raw)
    if "|" not in raw and len(range_parts) == 2:
        a, b = day_index(range_parts[0]), day_index(range_parts[1])
        if a is None or b is None:
            raise ValueError(raw)
        days, d = [a], a
        while d != b:
            d = (d + 1) % 7
            days.append(d)
        return sorted(days)
    days = []
    for part in split_list(raw.replace(",", "|").replace("،", "|")):
        idx = day_index(part)
        if idx is None:
            raise ValueError(part)
        days.append(idx)
    return sorted(set(days))


def in_days(rule, day) -> bool:
    days = rule.get("days")
    return not days or day.weekday() in days


def days_label(days) -> str:
    return "، ".join(AR_DAYS[d] for d in sorted(days, key=lambda x: (x + 1) % 7)) if days else "every day"


def parse_date(raw: str):
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


def in_date_range(rule, day) -> bool:
    """day = Tunisia date of the Telegram post. Empty from/to = no limit on that side."""
    f, t = parse_date(rule.get("from_date") or ""), parse_date(rule.get("to_date") or "")
    return (f is None or day >= f) and (t is None or day <= t)


def file_display_name(message) -> str:
    name = message.file.name
    if not name:
        name = f"telegram_file{message.file.ext or ''}"
    return name


async def send_file(message, original_name, rules) -> bool:
    """Download once, upload to each rule's channel with the original name, delete the temp file."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    local_path = None
    ok = True
    try:
        local_path = await message.download_media(
            file=os.path.join(DOWNLOAD_DIR, f"{short_id()}_{os.path.basename(original_name)}"))
        for rule in rules:
            target_ch = bot.get_channel(rule.get("discord_channel_id") or rule.get("file_channel_id"))
            if target_ch:
                await target_ch.send(file=discord.File(local_path, filename=original_name))
    except Exception as e:
        ok = False
        print(f"[File Relay Error]: {e}")
    finally:
        if local_path and os.path.exists(local_path):
            os.remove(local_path)
    return ok


def pick_template(rule, templates, msg_date, idx, dow=None):
    """Return (template, next_idx). Weekday mode: Monday-first list, picked by the
    weekday named in the post (if any), else by the post's own Tunisia date.
    Otherwise plain rotation."""
    if rule.get("by_weekday") and len(templates) == 7:
        return templates[dow if dow is not None else msg_date.weekday()], idx
    idx = idx % len(templates)
    return templates[idx], (idx + 1) % len(templates)


def parse_templates(raw_templates: str) -> list[str]:
    items = [t.strip() for t in raw_templates.split("|") if t.strip()]
    normalized = []
    for item in items:
        if "{link}" not in item:
            normalized.append(f"{item} {{link}}")
        else:
            normalized.append(item)
    return normalized


def matches_telegram_chat(chat_id, username, configured_id: str) -> bool:
    configured_id = str(configured_id).strip()
    chat_id = str(chat_id)
    if configured_id == chat_id:
        return True
    if chat_id.startswith("-100") and configured_id == chat_id[4:]:
        return True
    if username and configured_id.lstrip("@").lower() == username.lower():
        return True
    return False


# ==========================================
# SLASH COMMANDS: ACTION 1 (LINK RELAY)
# ==========================================
@tree.command(name="add_link_relay", description="Action 1: Relay Telegram links with a rotating daily text list")
@app_commands.describe(
    tg_channel_id="Telegram channel ID (e.g. -1001234567890) or @username",
    discord_channel="Target Discord channel where formatted links will be sent",
    templates="Texts separated by '|' (e.g. 'استمارة يوم الإثنين {link} | استمارة يوم الثلاثاء {link}')",
    send_time="Optional HH:MM in Tunisia time (e.g. 21:00). Earlier links are held until then; later ones go out instantly",
    by_weekday="Pick the text by the link's weekday (needs exactly 7 texts, Monday first) instead of rotating",
    keywords="Optional: only posts containing one of these words, separated by '|' (e.g. 'استمارة المتابعة اليومية')"
)
async def add_link_relay(
    interaction: discord.Interaction,
    tg_channel_id: str,
    discord_channel: discord.TextChannel,
    templates: str,
    send_time: str = "",
    by_weekday: bool = False,
    keywords: str = ""
):
    template_list = parse_templates(templates)
    if not template_list:
        await interaction.response.send_message("❌ Please provide at least one text template.", ephemeral=True)
        return
    send_time_norm = parse_send_time(send_time) if send_time.strip() else None
    if send_time.strip() and not send_time_norm:
        await interaction.response.send_message("❌ send_time must look like `21:00` (24h, Tunisia time).", ephemeral=True)
        return
    if by_weekday and len(template_list) != 7:
        await interaction.response.send_message(
            f"❌ by_weekday needs exactly 7 texts (Monday first); you gave {len(template_list)}.", ephemeral=True)
        return

    cfg = cm.load_config()
    rule = {
        "id": short_id(),
        "tg_channel_id": tg_channel_id.strip(),
        "discord_channel_id": discord_channel.id,
        "templates": template_list,
        "current_index": 0,
        "send_time": send_time_norm,
        "by_weekday": bool(by_weekday),
        "keywords": split_list(keywords),
        "pending": []
    }
    cfg["link_relays"].append(rule)
    cm.save_config(cfg)
    await interaction.response.send_message(
        f"✅ **Rotating Link Relay Added** (ID: `{rule['id']}`)\n"
        f"• **Telegram Source:** `{rule['tg_channel_id']}`\n"
        f"• **Discord Target:** {discord_channel.mention}\n"
        f"• **Templates Loaded:** {len(template_list)} "
        + ("(chosen by the link's weekday, Monday first)" if by_weekday else f"(cycles 1 → {len(template_list)} → 1)")
        + "\n"
        + (f"• **Send time:** `{send_time_norm}` Tunisia time (earlier links are held until then, later ones go out instantly)\n"
           if send_time_norm else "• **Send time:** instantly\n")
        + (f"• **Only posts containing:** {', '.join('`' + k + '`' for k in rule['keywords'])}\n"
           if rule["keywords"] else "• **Only posts containing:** any post with a link\n")
        + (f"• **Labels:** Monday → `{template_list[0]}` … Sunday → `{template_list[6]}`"
           if by_weekday else f"• **First Template:** `{template_list[0]}`")
    )


# ==========================================
# SLASH COMMANDS: ACTION 2 (FILE RELAY)
# ==========================================
@tree.command(name="add_file_relay", description="Action 2: Send files from Telegram to a Discord channel with their original name")
@app_commands.describe(
    tg_channel_id="Telegram channel ID (e.g. -1001234567890) or @username",
    file_filter="Filename keywords/extensions separated by '|' (e.g. 'الدرس | .pdf'), or '*' for all files",
    discord_channel="Discord channel where the files will be uploaded",
    days="Optional weekly days, e.g. 'الأحد-الخميس' (range) or 'الأحد | الثلاثاء'. Repeats every week",
    from_date="Optional YYYY-MM-DD: also send matching files posted since this day (past days are backfilled)",
    to_date="Optional YYYY-MM-DD: stop relaying files posted after this day"
)
async def add_file_relay(
    interaction: discord.Interaction,
    tg_channel_id: str,
    file_filter: str,
    discord_channel: discord.TextChannel,
    days: str = "",
    from_date: str = "",
    to_date: str = ""
):
    filters = split_list(file_filter) or ["*"]
    try:
        day_list = parse_days(days)
    except ValueError as bad:
        await interaction.response.send_message(
            f"❌ Unknown day `{bad}`. Use Arabic or English day names, e.g. `الأحد-الخميس`.", ephemeral=True)
        return
    f_date = parse_date(from_date) if from_date.strip() else None
    t_date = parse_date(to_date) if to_date.strip() else None
    if (from_date.strip() and not f_date) or (to_date.strip() and not t_date):
        await interaction.response.send_message("❌ Dates must look like `2026-11-19` (YYYY-MM-DD).", ephemeral=True)
        return
    if f_date and t_date and t_date < f_date:
        await interaction.response.send_message("❌ to_date is before from_date.", ephemeral=True)
        return

    await interaction.response.defer()  # resolving the channel can take a few seconds
    rule = {
        "id": short_id(),
        "tg_channel_id": tg_channel_id.strip(),
        "file_filter": " | ".join(filters),
        "file_filters": filters,
        "discord_channel_id": discord_channel.id,
        "days": day_list,
        "from_date": f_date.isoformat() if f_date else None,
        "to_date": t_date.isoformat() if t_date else None,
    }
    backfill_note = ""
    today_tn = datetime.now(TUNIS).date()
    if f_date and f_date <= today_tn:
        # Messages up to the channel's current latest one are handled by the backfill;
        # newer ones by the live listener / catch-up. That split avoids duplicates.
        try:
            entity = await resolve_channel(rule["tg_channel_id"])
            latest = await tg_client.get_messages(entity, limit=1)
            rule["backfill_until_id"] = latest[0].id if latest else 0
            rule["backfill_last_id"] = 0
            rule["backfill_done"] = False
            backfill_note = f"\n• **Backfill:** matching files posted since `{rule['from_date']}` will be sent within a few minutes"
        except Exception as e:
            await interaction.followup.send(f"❌ Can't reach Telegram channel `{rule['tg_channel_id']}`: {e}")
            return

    cfg = cm.load_config()
    cfg["file_relays"].append(rule)
    cm.save_config(cfg)
    date_range = (f"`{rule['from_date'] or 'any'}` → `{rule['to_date'] or 'no end'}`"
                  if (f_date or t_date) else "no limit")
    await interaction.followup.send(
        f"✅ **File Relay Added** (ID: `{rule['id']}`)\n"
        f"• **Telegram Source:** `{rule['tg_channel_id']}`\n"
        f"• **File names containing:** {', '.join('`' + f + '`' for f in filters)}\n"
        f"• **Days (every week):** {days_label(day_list)}\n"
        f"• **Posted between:** {date_range}\n"
        f"• **Target Channel:** {discord_channel.mention}"
        f"{backfill_note}"
    )


# ==========================================
# SLASH COMMANDS: ACTION 3 (DAILY LOOP)
# ==========================================
@tree.command(name="add_daily_loop", description="Action 3: Send a rotating list of formatted messages daily in a channel")
@app_commands.describe(
    discord_channel="Discord channel for the daily message",
    hour_utc="Hour of day in UTC (0-23). Note: Tunisia (CET) is UTC+1",
    minute_utc="Minute of hour (0-59)",
    messages="Messages separated by '|' (e.g. 'Day 1 msg | Day 2 msg | Day 3 msg')"
)
async def add_daily_loop(
    interaction: discord.Interaction,
    discord_channel: discord.TextChannel,
    hour_utc: app_commands.Range[int, 0, 23],
    minute_utc: app_commands.Range[int, 0, 59],
    messages: str
):
    msg_list = [m.strip() for m in messages.split("|") if m.strip()]
    if not msg_list:
        await interaction.response.send_message("❌ Please provide at least one message.", ephemeral=True)
        return

    cfg = cm.load_config()
    loop_rule = {
        "id": short_id(),
        "discord_channel_id": discord_channel.id,
        "hour_utc": hour_utc,
        "minute_utc": minute_utc,
        "messages": msg_list,
        "current_index": 0,
        "last_sent_date": None,
        "paused_until": None
    }
    cfg["daily_loops"].append(loop_rule)
    cm.save_config(cfg)
    await interaction.response.send_message(
        f"✅ **Daily Message Loop Added** (ID: `{loop_rule['id']}`)\n"
        f"• **Channel:** {discord_channel.mention}\n"
        f"• **Schedule:** `{hour_utc:02d}:{minute_utc:02d} UTC` daily\n"
        f"• **Messages Loaded:** {len(msg_list)} (cycles 1 → {len(msg_list)} → 1)"
    )


# ==========================================
# PAUSE & RULE MANAGEMENT COMMANDS
# ==========================================
@tree.command(name="pause_bot", description="Pause ALL automation (relays + daily loops) for X days (0 = resume now)")
async def pause_bot(interaction: discord.Interaction, days: app_commands.Range[int, 0, 365]):
    resume_iso = cm.set_global_pause(days)
    if not resume_iso:
        await interaction.response.send_message("▶️ **All automation resumed immediately.**")
    else:
        await interaction.response.send_message(
            f"⏸️ **Entire bot paused for {days} day(s).** Auto-resumes at `{resume_iso[:16].replace('T', ' ')} UTC`."
        )


@tree.command(name="pause_daily", description="Pause a specific daily message loop for X days (0 = resume now)")
async def pause_daily(interaction: discord.Interaction, loop_id: str, days: app_commands.Range[int, 0, 365]):
    cfg = cm.load_config()
    for loop in cfg["daily_loops"]:
        if loop["id"] == loop_id.strip():
            if days <= 0:
                loop["paused_until"] = None
                cm.save_config(cfg)
                await interaction.response.send_message(f"▶️ Daily loop `{loop_id}` resumed.")
                return
            resume_dt = datetime.now(timezone.utc) + timedelta(days=days)
            loop["paused_until"] = resume_dt.isoformat()
            cm.save_config(cfg)
            await interaction.response.send_message(
                f"⏸️ Daily loop `{loop_id}` paused for **{days} day(s)** (resumes `{resume_dt.strftime('%Y-%m-%d %H:%M UTC')}`)."
            )
            return
    await interaction.response.send_message(f"❌ No daily loop found with ID `{loop_id}`.", ephemeral=True)


@tree.command(name="list_rules", description="List all configured Telegram relays and Daily loops")
async def list_rules(interaction: discord.Interaction):
    cfg = cm.load_config()
    lines = []
    if cm.is_globally_paused(cfg):
        lines.append(f"⏸️ **GLOBAL PAUSE ACTIVE** until `{cfg['global_paused_until']}`\n")

    lines.append("**🔗 Link Relays:**")
    if not cfg["link_relays"]:
        lines.append("• None")
    for r in cfg["link_relays"]:
        templates = r.get("templates") or [r.get("template", "{link}")]
        idx = r.get("current_index", 0) % len(templates)
        mode = "weekday mode" if r.get("by_weekday") else f"Next (#{idx + 1}/{len(templates)}): `{templates[idx]}`"
        when = f"send {r['send_time']} TN" if r.get("send_time") else "instant"
        held = f" | ⏳ {len(r['pending'])} held" if r.get("pending") else ""
        kw = f" | keywords: {', '.join(r['keywords'])}" if r.get("keywords") else ""
        lines.append(f"• `{r['id']}` | TG `{r['tg_channel_id']}` → <#{r['discord_channel_id']}> | {mode} | {when}{kw}{held}")

    lines.append("\n**📎 File Relays:**")
    if not cfg["file_relays"]:
        lines.append("• None")
    for r in cfg["file_relays"]:
        target_ch = r.get("discord_channel_id") or r.get("file_channel_id")
        rng = f" | {r.get('from_date') or 'any'} → {r.get('to_date') or 'no end'}" if (r.get("from_date") or r.get("to_date")) else ""
        dl = f" | {days_label(r['days'])}" if r.get("days") else ""
        bf = " | ⏳ backfilling" if r.get("backfill_until_id") is not None and not r.get("backfill_done") else ""
        lines.append(f"• `{r['id']}` | TG `{r['tg_channel_id']}` (`{r['file_filter']}`) → <#{target_ch}>{dl}{rng}{bf}")

    lines.append("\n**☀️ Daily Loops:**")
    if not cfg["daily_loops"]:
        lines.append("• None")
    for l in cfg["daily_loops"]:
        status = f"⏸️ paused until {l['paused_until'][:10]}" if cm.is_timestamp_paused(l.get("paused_until")) else "▶️ active"
        lines.append(
            f"• `{l['id']}` | <#{l['discord_channel_id']}> at `{l['hour_utc']:02d}:{l['minute_utc']:02d} UTC` "
            f"| Next: #{l['current_index'] + 1}/{len(l['messages'])} | {status}"
        )

    await interaction.response.send_message("\n".join(lines)[:1950])


@tree.command(name="remove_rule", description="Delete any rule by its 6-character ID")
async def remove_rule(interaction: discord.Interaction, rule_id: str):
    rid = rule_id.strip()
    cfg = cm.load_config()
    for section in ("link_relays", "file_relays", "daily_loops"):
        before = len(cfg[section])
        cfg[section] = [item for item in cfg[section] if item["id"] != rid]
        if len(cfg[section]) < before:
            cm.save_config(cfg)
            await interaction.response.send_message(f"🗑️ Removed rule `{rid}` from `{section}`.")
            return
    await interaction.response.send_message(f"❌ Rule ID `{rid}` not found.", ephemeral=True)


# ==========================================
# BACKGROUND SCHEDULER: DAILY LOOPS
# ==========================================
DAILY_CATCHUP_WINDOW = timedelta(hours=6)


async def flush_pending_links():
    """Send held links once their send time has come (or their day has passed)."""
    async with tg_lock:
        cfg = cm.load_config()
        if cm.is_globally_paused(cfg):
            return
        now_tn = datetime.now(TUNIS)
        today = now_tn.date().isoformat()
        hhmm = now_tn.strftime("%H:%M")
        for rule in cfg["link_relays"]:
            pending = rule.get("pending") or []
            if not pending:
                continue
            send_time = rule.get("send_time") or "00:00"
            channel = bot.get_channel(rule["discord_channel_id"])
            templates = rule.get("templates") or [rule.get("template", "{link}")]
            if not channel or not templates:
                continue
            idx = rule.get("current_index", 0)
            sent_keys = []
            for item in pending:
                if not (item["date"] < today or (item["date"] == today and hhmm >= send_time)):
                    continue
                tpl, next_idx = pick_template(rule, templates, datetime.fromisoformat(item["date"]).date(), idx, item.get("dow"))
                try:
                    await channel.send(tpl.replace("{link}", item["url"]))
                except Exception as e:
                    print(f"[Pending Send Error] {rule['id']}: {e}")
                    break  # keep order: retry next minute
                idx = next_idx
                sent_keys.append(item["k"])
            if sent_keys:
                def apply(c, rid=rule["id"], keys=set(sent_keys), new_idx=idx):
                    for r in c["link_relays"]:
                        if r["id"] == rid:
                            r["pending"] = [p for p in r.get("pending", []) if p["k"] not in keys]
                            r["current_index"] = new_idx
                cm.update_config(apply)


@tasks.loop(minutes=1)
async def daily_loop_scheduler():
    try:
        await flush_pending_links()
    except Exception as e:
        print(f"[Pending Flush Error] {e}")
    cfg = cm.load_config()
    if cm.is_globally_paused(cfg):
        return

    now_utc = datetime.now(timezone.utc)
    today_str = now_utc.strftime("%Y-%m-%d")

    for loop in cfg["daily_loops"]:
        if cm.is_timestamp_paused(loop.get("paused_until")):
            continue
        if loop.get("last_sent_date") == today_str:
            continue
        scheduled = now_utc.replace(hour=loop["hour_utc"], minute=loop["minute_utc"], second=0, microsecond=0)
        # Send at the scheduled minute, or late (within 6h) if the bot was asleep/restarting then.
        if not (scheduled <= now_utc < scheduled + DAILY_CATCHUP_WINDOW):
            continue
        channel = bot.get_channel(loop["discord_channel_id"])
        messages = loop.get("messages", [])
        if channel and messages:
            idx = loop.get("current_index", 0) % len(messages)
            try:
                await channel.send(messages[idx])
            except Exception as e:
                print(f"[Daily Loop Error] {loop['id']}: {e}")
                continue

            def apply(c, loop_id=loop["id"], new_idx=(idx + 1) % len(messages)):
                for l in c["daily_loops"]:
                    if l["id"] == loop_id:
                        l["current_index"] = new_idx
                        l["last_sent_date"] = today_str
            cm.update_config(apply)


# ==========================================
# TELEGRAM PROCESSING (ACTIONS 1 & 2)
# ==========================================
# Every processed message ID is stored per channel in the Gist ("tg_last_ids"),
# so after a restart/sleep the catch-up task relays anything that was missed,
# and nothing is ever relayed twice.
tg_lock = asyncio.Lock()
CATCHUP_EVERY_MINUTES = 3
CATCHUP_MAX_MESSAGES = 200


def chat_key(chat_id) -> str:
    return str(chat_id)


async def process_message(message, username) -> None:
    async with tg_lock:
        cfg = cm.load_config()
        key = chat_key(message.chat_id)
        if not any(
            matches_telegram_chat(message.chat_id, username, r["tg_channel_id"])
            for r in cfg["link_relays"] + cfg["file_relays"]
        ):
            return  # not a watched channel: don't touch the Gist
        if message.id <= cfg.get("tg_last_ids", {}).get(key, 0):
            return  # already handled

        index_updates = {}
        pending_additions = {}
        if not cm.is_globally_paused(cfg):
            text = message.raw_text or ""

            # --- ACTION 1: LINK RELAYS (ROTATING / WEEKDAY TEMPLATES, OPTIONAL SEND TIME) ---
            urls = extract_urls(message, text)
            if urls:
                post_dow = day_from_text(text)
                msg_dt = message.date.astimezone(TUNIS)
                now_tn = datetime.now(TUNIS)
                for rule in cfg["link_relays"]:
                    if matches_telegram_chat(message.chat_id, username, rule["tg_channel_id"]) and text_has_keyword(rule, text):
                        send_time = rule.get("send_time")
                        hold = bool(
                            send_time
                            and msg_dt.date() == now_tn.date()
                            and now_tn.strftime("%H:%M") < send_time
                        )
                        if hold:
                            pending_additions.setdefault(rule["id"], []).extend(
                                {"k": short_id(), "url": u, "date": msg_dt.date().isoformat(), "dow": post_dow} for u in urls
                            )
                            continue
                        channel = bot.get_channel(rule["discord_channel_id"])
                        templates = rule.get("templates") or [rule.get("template", "{link}")]
                        if channel and templates:
                            idx = rule.get("current_index", 0)
                            for url in urls:
                                tpl, next_idx = pick_template(rule, templates, msg_dt.date(), idx, post_dow)
                                try:
                                    await channel.send(tpl.replace("{link}", url))
                                    idx = next_idx
                                except Exception as e:
                                    print(f"[Link Relay Error] {rule['id']}: {e}")
                            index_updates[rule["id"]] = idx

            # --- ACTION 2: FILE RELAYS (ORIGINAL FILENAME, KEYWORD LIST, DATE RANGE) ---
            if message.file:
                original_name = file_display_name(message)
                post_day = message.date.astimezone(TUNIS).date()
                matching_rules = [
                    r for r in cfg["file_relays"]
                    if matches_telegram_chat(message.chat_id, username, r["tg_channel_id"])
                    and file_name_matches(r, original_name)
                    and in_date_range(r, post_day)
                    and in_days(r, post_day)
                    and message.id > (r.get("backfill_until_id") or 0)  # older ones belong to the backfill
                ]
                if matching_rules:
                    await send_file(message, original_name, matching_rules)

        # Save progress by re-reading the latest config, so rules added via
        # slash commands while we were sending are never overwritten.
        def apply(c):
            c.setdefault("tg_last_ids", {})
            c["tg_last_ids"][key] = max(message.id, c["tg_last_ids"].get(key, 0))
            for r in c["link_relays"]:
                if r["id"] in index_updates:
                    r["current_index"] = index_updates[r["id"]]
                if r["id"] in pending_additions:
                    r.setdefault("pending", []).extend(pending_additions[r["id"]])
        cm.update_config(apply)


@tg_client.on(events.NewMessage)
async def on_telegram_message(event):
    if not event.is_channel:
        return
    chat = await event.get_chat()
    await process_message(event.message, getattr(chat, "username", None))


def watched_channel_ids(cfg) -> set[str]:
    return {r["tg_channel_id"] for r in cfg["link_relays"] + cfg["file_relays"]}


async def resolve_channel(configured_id: str):
    cid = configured_id.strip()
    if cid.lstrip("-").isdigit():
        num = int(cid)
        if num > 0:
            num = int(f"-100{num}")
        return await tg_client.get_entity(num)
    return await tg_client.get_entity(cid if cid.startswith("@") else f"@{cid}")


async def catch_up_once():
    cfg = cm.load_config()
    for configured_id in watched_channel_ids(cfg):
        try:
            entity = await resolve_channel(configured_id)
        except Exception as e:
            print(f"[Catch-up] Can't resolve Telegram channel {configured_id}: {e}")
            continue
        username = getattr(entity, "username", None)
        key = chat_key(tg_utils.get_peer_id(entity))
        last_id = cm.load_config().get("tg_last_ids", {}).get(key)

        if last_id is None:
            # First time we see this channel: start from now, don't replay its history.
            latest = await tg_client.get_messages(entity, limit=1)
            start_id = latest[0].id if latest else 0

            def apply(c, key=key, start_id=start_id):
                c.setdefault("tg_last_ids", {})
                c["tg_last_ids"].setdefault(key, start_id)
            cm.update_config(apply)
            continue

        missed = 0
        async for msg in tg_client.iter_messages(entity, min_id=last_id, reverse=True, limit=CATCHUP_MAX_MESSAGES):
            await process_message(msg, username)
            missed += 1
        if missed:
            print(f"[Catch-up] Processed {missed} message(s) from {configured_id}")


BACKFILL_BATCH = 30


async def backfill_file_rule(rule):
    """Send matching files posted from from_date up to the message that was latest when
    the rule was created. Runs in batches each catch-up cycle until done."""
    entity = await resolve_channel(rule["tg_channel_id"])
    until_id = rule.get("backfill_until_id") or 0
    progress = rule.get("backfill_last_id") or 0
    f_date = parse_date(rule.get("from_date") or "")
    kwargs = {"reverse": True, "limit": BACKFILL_BATCH * 10}
    if progress:
        kwargs["min_id"] = progress
    elif f_date:
        start = datetime(f_date.year, f_date.month, f_date.day, tzinfo=TUNIS)
        kwargs["offset_date"] = start.astimezone(timezone.utc)

    sent, scanned, last_seen = 0, 0, progress
    finished = True  # becomes False if we stop early for any reason
    async for msg in tg_client.iter_messages(entity, **kwargs):
        if msg.id > until_id:
            break  # reached the part the live listener handles
        scanned += 1
        msg_day = msg.date.astimezone(TUNIS).date()
        if msg.file and in_date_range(rule, msg_day) and in_days(rule, msg_day):
            name = file_display_name(msg)
            if file_name_matches(rule, name):
                if not await send_file(msg, name, [rule]):
                    finished = False  # retry this message next cycle
                    break
                sent += 1
        last_seen = msg.id
        if sent >= BACKFILL_BATCH and msg.id < until_id:
            finished = False  # batch full, continue next cycle
            break
    else:
        if scanned >= kwargs["limit"] and last_seen < until_id:
            finished = False  # scan limit reached, continue next cycle

    def apply(c, rid=rule["id"], last_seen=last_seen, finished=finished):
        for r in c["file_relays"]:
            if r["id"] == rid:
                r["backfill_last_id"] = last_seen
                r["backfill_done"] = finished
    cm.update_config(apply)
    if sent:
        print(f"[Backfill] {rule['id']}: sent {sent} file(s){' (done)' if finished else ''}")


async def run_backfills():
    cfg = cm.load_config()
    if cm.is_globally_paused(cfg):
        return
    for rule in cfg["file_relays"]:
        if rule.get("backfill_until_id") is not None and not rule.get("backfill_done"):
            try:
                await backfill_file_rule(rule)
            except Exception as e:
                print(f"[Backfill Error] {rule['id']}: {e}")


async def catch_up_loop():
    while True:
        try:
            await catch_up_once()
        except Exception as e:
            print(f"[Catch-up Error] {e}")
        try:
            await run_backfills()
        except Exception as e:
            print(f"[Backfill Error] {e}")
        await asyncio.sleep(CATCHUP_EVERY_MINUTES * 60)


@bot.event
async def on_ready():
    await tree.sync()
    if not daily_loop_scheduler.is_running():
        daily_loop_scheduler.start()
    print(f"✅ Discord bot online as {bot.user} | Slash commands synced.")


# ==========================================
# HEALTH CHECK SERVER (required by HF Spaces)
# ==========================================
async def health(_request):
    return web.Response(text="OK")


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"✅ Health-check server listening on port {PORT}")


async def keep_alive():
    if not SPACE_HOST:
        return
    url = f"https://{SPACE_HOST}/health"
    headers = {"Authorization": f"Bearer {HF_TOKEN}"} if HF_TOKEN else {}
    await asyncio.sleep(60)
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    print(f"[Keep-alive] {resp.status}")
        except Exception as e:
            print(f"[Keep-alive Error] {e}")
        await asyncio.sleep(20 * 60)


async def main():
    await start_health_server()

    # connect() + is_user_authorized() instead of start(): start() would wait
    # for a phone number on stdin, which hangs forever inside Docker.
    await tg_client.connect()
    if not await tg_client.is_user_authorized():
        raise SystemExit("❌ TG_SESSION_STRING is invalid or expired. Re-export it locally and update the secret.")
    print("✅ Telegram listener active.")

    cm.load_config()  # fail fast if the Gist is unreachable
    print("✅ Config loaded from GitHub Gist.")

    await tg_client.get_dialogs()  # fill the entity cache so channel IDs resolve
    asyncio.create_task(catch_up_loop())
    asyncio.create_task(keep_alive())
    await bot.start(DISCORD_TOKEN)


if __name__ == "__main__":
    asyncio.run(main())
