"""Telegram -> Google Sheets expense bot.

One-liner:   <amount> <name>            e.g.  250 pizza      (type is worked out from your history)
             <amount> <name> <type>     e.g.  250 pizza food (typing a type always wins)
Buttons:     /add  (asks amount -> name -> tap a type)
Sheet columns: Date | Name | Amount | Type
"""
import asyncio
import json
import logging
import os
import threading
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import calendar

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)

import re

from categorizer import Categorizer, canon_types, name_key
from insights import report as insights_report
from msgparser import AMOUNT_RE, TYPE_ALIASES, ParseError, parse_message

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("expense-bot")

BUDGET_TAB = os.environ.get("BUDGET_TAB", "Budgets")

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_ID = int(os.environ["ALLOWED_USER_ID"])           # only this Telegram user may use the bot
SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
TAB = os.environ.get("SHEET_TAB", "Transactions")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
CREDS_FILE = os.environ.get("GOOGLE_CREDENTIALS_FILE")    # path to the service-account .json
CREDS_JSON = os.environ.get("GOOGLE_CREDENTIALS_JSON")    # or the JSON text itself
AWAKE_START = int(os.environ.get("AWAKE_START", "8"))     # self-ping window (hours, local time)
AWAKE_END = int(os.environ.get("AWAKE_END", "23"))

# Types that are NOT spending (money in, money moved, refundable deposits). Everything else counts as spending.
NOT_SPENDING = tuple(x.strip() for x in os.environ.get("NOT_SPENDING", "Income,Transfer,Caution Money").split(",") if x.strip())
DEFAULT_TYPES = ["Food", "Travel", "Drink", "Snack", "Grocery", "Medicine", "Bills", "Shopping", "Other", "Income", "Transfer"]
AUTO_CONF = float(os.environ.get("AUTO_CONF", "0.70"))     # auto-save when the guess is at least this sure
ASK_AMOUNT, ASK_NAME, ASK_TYPE = range(3)

_ws = None
_model = None                                              # the self-learning categorizer (see categorizer.py)
_saved = {}                                                # sheet row -> (name, amount) of entries saved this session


# ---------------------------------------------------------------- sheet helpers
def sheet():
    """Lazy-connect to the worksheet."""
    global _ws
    if _ws is None:
        if CREDS_FILE:
            gc = gspread.service_account(filename=CREDS_FILE)
        elif CREDS_JSON:
            gc = gspread.service_account_from_dict(json.loads(CREDS_JSON))
        else:
            raise RuntimeError("Set GOOGLE_CREDENTIALS_FILE or GOOGLE_CREDENTIALS_JSON")
        _ws = gc.open_by_key(SHEET_ID).worksheet(TAB)
    return _ws


def reset_sheet():
    global _ws
    _ws = None


def norm_date(v):
    """Sheet date (serial number or text) -> 'YYYY-MM-DD'."""
    if isinstance(v, (int, float)):
        return (date(1899, 12, 30) + timedelta(days=int(v))).strftime("%Y-%m-%d")
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return s


def read_rows():
    """All data rows as (date 'YYYY-MM-DD', name, amount, type)."""
    values = sheet().get_all_values(value_render_option="UNFORMATTED_VALUE")[1:]
    out = []
    for r in values:
        if len(r) >= 4 and r[0] != "":
            try:
                amt = r[2] if isinstance(r[2], (int, float)) else float(str(r[2]).replace("₹", "").replace(",", ""))
                out.append((norm_date(r[0]), str(r[1]), float(amt), str(r[3]).strip()))
            except ValueError:
                continue
    fixed = canon_types([r[3] for r in out])               # 'Foood' -> 'Food', 'food' -> 'Food'
    return [(d, n, a, fixed.get(t, t)) for d, n, a, t in out]


def write_row(name, amount, ttype):
    """Append an entry. Returns (date, sheet row number or None)."""
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    res = sheet().append_row([today, name, amount, ttype], value_input_option="USER_ENTERED")
    row = None
    try:
        m = re.search(r"!?[A-Z]+(\d+)", res["updates"]["updatedRange"])
        row = int(m.group(1)) if m else None
    except Exception:
        pass
    return today, row


def get_model():
    """Categorizer trained on the sheet. Built once, then kept up to date as you log entries."""
    global _model
    if _model is None:
        _model = Categorizer().fit(read_rows())
    return _model


def drop_model():
    global _model
    _model = None


def rupees(x: float) -> str:
    return f"₹{x:,.2f}".replace(".00", "")


def is_spending(t: str) -> bool:
    return t.strip().lower() not in {x.lower() for x in NOT_SPENDING}


def authorised(update: Update) -> bool:
    return update.effective_user is not None and update.effective_user.id == ALLOWED_ID


def frequent_types(limit=8):
    """Types you use most (from the sheet), padded with sensible defaults."""
    try:
        types = get_model().known_types[:limit]
    except Exception:
        log.exception("couldn't read types")
        types = []
    for d in DEFAULT_TYPES:
        if d not in types and len(types) < limit:
            types.append(d)
    return types[:limit]


# ---------------------------------------------------------------- help
HELP = (
    "💸 Expense bot\n\n"
    "Add an entry\n"
    "• Just amount + name:  250 pizza   → I pick the type from your history\n"
    "    80 bus   |   15 tea   |   180 swiggy\n"
    "    120 \"cafe coffee day\"   (quotes for multi-word names)\n"
    "• Not sure? I show buttons with my best guesses (tap one, I learn it)\n"
    "• Typing the type always wins:  250 pizza snack\n"
    "• New type:  250 pizza #eating out\n"
    "• Income:  5000 salary income   or   +5000 salary\n"
    "• /add – guided entry: amount → name → tap a type\n"
    "   (shortcut: /add 250  or  /add 250 pizza)\n\n"
    "View\n"
    "• /today – today's entries and total\n"
    "• /week – this week (Mon–today) by type\n"
    "• /month – this month: spent, income, by type, top names\n"
    "• /last 5 – your last 5 entries (default 5)\n"
    "• /types – types you've used, with counts\n"
    "• /insights – last 30 days: one-offs vs everyday, habits, recurring bills\n"
    "• /guess biryani – what type would I pick? (nothing is saved)\n"
    "• /clean – sort everything under 'Other' into real types\n"
    "• /tidy – fix typo'd types in the sheet (Foood → Food)\n"
    "• /rename Expense Bills – rename a type everywhere\n\n"
    "Medicine reminder\n"
    "• /remind on – every 15 min, 9:00 AM to 1:00 PM, daily, until you turn it off\n"
    "• /remind on Vitamin D – same, with a custom name\n"
    "• /taken (or tap ✅ on a reminder) – stop for today\n"
    "• /remind off – stop completely   |   /remind status\n\n"
    "Budget\n"
    "• /budget Food 3000 – set a monthly limit for a type\n"
    "• /budget 25000 – set your overall monthly budget (every entry then shows what's left)\n"
    "• /budget – status of all budgets with progress bars\n"
    "• /budget Food off – remove a budget\n"
    "• /left – what's left per budget and the per-day allowance\n"
    "• /forecast – projected month-end spend at your current pace\n"
    "• /compare – this month vs last month by type\n"
    "• Warnings appear automatically after you log an entry that reaches 80% or goes over a budget.\n\n"
    "Fix\n"
    "• /undo – delete the last entry\n"
    "• /fix Snack – change the type of the last entry\n"
    "  (auto-categorized entries also have a ✏️ Change button)\n"
    "• /cancel – stop a guided /add\n\n"
    "Income, Transfer and Caution Money aren't counted as spending (change with NOT_SPENDING)."
)

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not authorised(update):
        await update.message.reply_text(f"Not authorised. Your Telegram ID is {update.effective_user.id}")
        return
    await update.message.reply_text(HELP)


# ---------------------------------------------------------------- one-line entry
async def quick_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        model = get_model()
    except Exception:
        log.exception("couldn't build the categorizer")
        model = None
    try:
        amount, name, ttype = parse_message(update.message.text, resolve=model.resolve_type if model else None)
    except ParseError as e:
        await update.message.reply_text(f"⚠️ {e}\nTip: /add lets you enter it with buttons, /help lists everything.")
        return
    if ttype:                                              # you typed the type -> always respected
        await save_and_reply(update.message, amount, name, ttype)
        return
    if model is None:                                      # sheet unreachable for learning -> old behaviour
        await save_and_reply(update.message, amount, name, "Other")
        return
    guess = model.predict(name, amount)
    if guess and guess.confidence >= AUTO_CONF:            # confident -> no questions asked
        await save_and_reply(update.message, amount, name, guess.type, auto=True, reason=guess.reason)
    else:                                                  # unsure -> one tap
        await ask_type(update.message, ctx, amount, name, guess)


async def ask_type(message, ctx, amount, name, guess=None):
    """Not sure about the type: show the best guesses first and let you tap."""
    key = str(int(time.time() * 1000))[-9:]
    pend = ctx.user_data.setdefault("pending", {})
    if len(pend) > 20:
        pend.clear()
    pend[key] = (amount, name)
    first = guess_types(name, amount)
    real = guess and guess.type.lower() != "other"
    hint = f"My best guess is {guess.type}, but I'm not sure." if real else "I haven't seen this one before."
    await message.reply_text(f"{rupees(amount)} – {name}\n{hint} Tap a type:",
                             reply_markup=type_keyboard(prefix=f"pk:{key}:", first=first, cancel_data=f"pk:{key}:-"))


def guess_types(name, amount):
    """The bot's real guesses for this entry (best first). Empty when it has no idea, so no misleading ⭐."""
    try:
        p = get_model().predict(name, amount)
        return [t for t in ([p.type] + p.alternatives) if t and t.lower() != "other"] if p else []
    except Exception:
        return []


async def save_and_reply(message, amount, name, ttype, auto=False, reason=""):
    try:
        d, row = write_row(name, amount, ttype)
    except Exception:
        log.exception("sheet write failed")
        reset_sheet()
        await message.reply_text("❌ Couldn't write to the sheet. Try again in a moment.")
        return False
    try:
        get_model().learn(name, amount, ttype)             # learns from this entry immediately
    except Exception:
        drop_model()
    markup = None
    text = f"✅ {ttype}: {rupees(amount)} – {name} ({d})"
    if auto:
        text += f"\n🤖 Auto-categorized ({reason})"
        if row:
            _saved[row] = (name, amount)
            if len(_saved) > 200:
                _saved.pop(next(iter(_saved)))
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Wrong? Change type", callback_data=f"ch:{row}")]])
    await message.reply_text(text, reply_markup=markup)
    note = budget_alert(ttype, amount)
    if note:
        await message.reply_text(note)
    return True


async def on_pick(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Tap on the 'not sure' keyboard:  pk:<key>:<type>"""
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return
    await q.answer()
    _, key, ttype = q.data.split(":", 2)
    entry = ctx.user_data.get("pending", {}).pop(key, None)
    if ttype == "-":
        await q.edit_message_text("Skipped, nothing saved.")
        return
    if entry is None:
        await q.edit_message_text("That entry expired. Please send it again.")
        return
    await q.edit_message_reply_markup(reply_markup=None)
    await save_and_reply(q.message, entry[0], entry[1], ttype)


async def on_change(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """'✏️ Change type' button under an auto-categorized entry:  ch:<row>"""
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return
    await q.answer()
    row = int(q.data[3:])
    name, amount = _saved.get(row, (None, None))
    if name is None:
        await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_text("I can't change that one from here any more. Use /fix <type> for the latest entry.")
        return
    await q.edit_message_reply_markup(
        reply_markup=type_keyboard(prefix=f"fx:{row}:", first=guess_types(name, amount), cancel_data=f"fx:{row}:-"))


async def on_fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Type chosen for a correction:  fx:<row>:<type>"""
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return
    await q.answer()
    _, row, ttype = q.data.split(":", 2)
    row = int(row)
    if ttype == "-":
        await q.edit_message_reply_markup(reply_markup=None)
        return
    name, amount = _saved.get(row, (None, None))
    try:
        vals = sheet().row_values(row)
        same = name is not None and len(vals) >= 3 and vals[1] == name and abs(float(vals[2]) - amount) < 0.01
    except Exception:
        log.exception("fix lookup failed")
        same = False
    if not same:                                           # rows shift after /undo, so never edit blindly
        await q.edit_message_reply_markup(reply_markup=None)
        await q.message.reply_text("That row has changed, so I left it alone. Use /fix <type> for the latest entry.")
        return
    sheet().update_cell(row, 4, ttype)
    drop_model()                                           # relearn without the wrong label
    await q.edit_message_text(f"✅ {ttype}: {rupees(amount)} – {name}  (corrected)")


async def fix(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/fix <type>  -> change the type of your most recent entry."""
    if not ctx.args:
        await update.message.reply_text("Use:  /fix Snack   (changes the type of your last entry)")
        return
    raw = " ".join(ctx.args).strip()
    try:
        known = get_model().resolve_type(raw)
    except Exception:
        known = None
    ttype = TYPE_ALIASES.get(raw.lower()) or known or raw.title()
    ws = sheet()
    values = ws.get_all_values()
    if len(values) <= 1:
        await update.message.reply_text("Nothing to fix.")
        return
    last_row = values[-1] + [""] * 4
    ws.update_cell(len(values), 4, ttype)
    drop_model()
    await update.message.reply_text(f"✏️ {last_row[1]} ({last_row[3] or 'no type'}) → {ttype}")


async def guess(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/guess biryani   or   /guess 180 biryani   -> what would I file it under? (nothing is saved)"""
    args = ctx.args or []
    amount = 0.0
    if args and AMOUNT_RE.match(args[0]):
        amount = float(args[0].replace("₹", "").replace(",", "").replace("+", "").replace("-", ""))
        args = args[1:]
    if not args:
        await update.message.reply_text("Use:  /guess biryani   or   /guess 180 biryani")
        return
    name = " ".join(args).title()
    p = get_model().predict(name, amount)
    if not p:
        await update.message.reply_text(f"🤷 No idea about '{name}' yet. I'd ask you to tap a type.")
        return
    verdict = "would save it automatically" if p.confidence >= AUTO_CONF else "would ask you to confirm"
    alts = f"\nOther candidates: {', '.join(p.alternatives)}" if p.alternatives else ""
    await update.message.reply_text(f"🤖 {name} → {p.type}  ({p.confidence:.0%} sure, {p.reason})\nI {verdict}.{alts}")


async def insights(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(insights_report(read_rows(), is_spending, today=_now().date()))


# ---------------------------------------------------------------- sheet clean-up tools
def apply_type_changes(decide):
    """decide(sheet_row) -> new type or None. Rewrites column D for the changed rows in ONE batch call."""
    ws = sheet()
    values = ws.get_all_values()
    data = []
    for i, row in enumerate(values[1:], start=2):
        if len(row) >= 4:
            new = decide(row)
            if new and new != row[3]:
                data.append({"range": f"D{i}", "values": [[new]]})
    if data:
        ws.batch_update(data, value_input_option="USER_ENTERED")
    drop_model()                                           # relearn from the corrected sheet
    _saved.clear()
    return len(data)


def other_groups():
    """Everything still typed 'Other', grouped by name, biggest money first."""
    groups = {}
    for row in sheet().get_all_values()[1:]:
        if len(row) >= 4 and row[3].strip().lower() == "other" and row[1].strip():
            try:
                amt = float(str(row[2]).replace("₹", "").replace(",", ""))
            except ValueError:
                continue
            g = groups.setdefault(name_key(row[1]), {"name": row[1], "n": 0, "total": 0.0, "amts": []})
            g["n"] += 1
            g["total"] += amt
            g["amts"].append(amt)
    return sorted(groups.items(), key=lambda kv: -kv[1]["total"])


async def clean(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/clean -> walk through everything filed under 'Other', one name at a time (biggest first)."""
    groups = other_groups()
    if not groups:
        await update.message.reply_text("🎉 Nothing is filed under 'Other'. Everything has a real type.")
        return
    ctx.user_data["clean"] = groups
    total = sum(g["total"] for _, g in groups)
    await update.message.reply_text(
        f"🧹 {sum(g['n'] for _, g in groups)} entries ({rupees(total)}) are under 'Other', "
        f"across {len(groups)} names. Tap a type for each; it applies to ALL entries with that name.")
    await clean_next(update.message, ctx)


async def clean_next(message, ctx):
    groups = ctx.user_data.get("clean") or []
    if not groups:
        await message.reply_text("✅ All done. I'll file these automatically from now on.")
        return
    key, g = groups[0]
    amts = sorted(g["amts"])
    ctx.user_data["clean_id"] = ctx.user_data.get("clean_id", 0) + 1
    cid = ctx.user_data["clean_id"]
    guess_ = [t for t in guess_types(g["name"], amts[len(amts) // 2]) if t.lower() != "other"]
    hint = f"Suggested: {guess_[0]}" if guess_ else "No suggestion"
    await message.reply_text(
        f"{g['name']}  ·  {g['n']}× = {rupees(g['total'])}   ({len(groups)} left)\n{hint}",
        reply_markup=type_keyboard(prefix=f"cl:{cid}:", first=guess_, cancel_data=f"cl:{cid}:!", skip_data=f"cl:{cid}:-"))


async def on_clean(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """cl:<id>:<type>   ('-' = skip this name, '!' = stop)"""
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return
    await q.answer()
    _, cid, ttype = q.data.split(":", 2)
    groups = ctx.user_data.get("clean") or []
    if not groups or str(ctx.user_data.get("clean_id")) != cid:
        await q.edit_message_text("That review step expired. Send /clean to start again.")
        return
    key, g = groups[0]
    if ttype == "!":
        ctx.user_data.pop("clean", None)
        await q.edit_message_text(f"Stopped. {len(groups)} names are still under 'Other'. /clean continues any time.")
        return
    if ttype == "-":
        groups.pop(0)
        await q.edit_message_text(f"⏭ Skipped {g['name']}")
    else:
        n = apply_type_changes(lambda r: ttype if r[3].strip().lower() == "other" and name_key(r[1]) == key else None)
        groups.pop(0)
        await q.edit_message_text(f"✅ {g['name']} → {ttype}  ({n} entries)")
    await clean_next(q.message, ctx)


async def tidy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/tidy -> fix spelling variants of types in the sheet itself (Foood -> Food, food -> Food)."""
    values = sheet().get_all_values()[1:]
    raw = [r[3].strip() for r in values if len(r) >= 4 and r[3].strip()]
    mapping = {t: m for t, m in canon_types(raw).items() if m != t}
    if not mapping:
        await update.message.reply_text("✨ Types are already tidy. Nothing to fix.")
        return
    counts = Counter(raw)
    apply_type_changes(lambda r: mapping.get(r[3].strip()))
    await update.message.reply_text("🧽 Fixed:\n" + "\n".join(f"• {t} → {m}  ({counts[t]})" for t, m in mapping.items()))


async def rename(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/rename Expense Bills   (quotes for two words:  /rename "Caution Money" Deposit)"""
    import shlex
    try:
        parts = shlex.split(" ".join(ctx.args or []))
    except ValueError:
        parts = []
    if len(parts) != 2:
        await update.message.reply_text('Use:  /rename Expense Bills\n(quotes for two words:  /rename "Caution Money" Deposit)')
        return
    old, new = parts[0].strip(), parts[1].strip()
    new = new.title() if new.islower() else new
    n = apply_type_changes(lambda r: new if r[3].strip().lower() == old.lower() else None)
    if not n:
        await update.message.reply_text(f"No entries with type '{old}'. (/types shows what you have.)")
        return
    await update.message.reply_text(
        f"✅ {n} entries: {old} → {new}\n"
        f"Note: budgets are matched by type name, so if '{old}' had a budget, set it again: /budget {new} <amount>")


# ---------------------------------------------------------------- guided /add
def type_keyboard(prefix="t:", first=None, cancel_data="cancel", skip_data=None):
    """Type buttons. `first` (best guesses) go at the front, marked with a star. 'Other' is never offered:
    the point is to give every entry a real type (you can still type 'other' yourself if you must)."""
    first = [t for t in (first or []) if t and t.lower() != "other"]
    types = first + [t for t in frequent_types(limit=12) if t not in first and t.lower() != "other"]
    types = types[:9]
    buttons = [InlineKeyboardButton(("⭐ " if first and t == first[0] else "") + t, callback_data=f"{prefix}{t}")
               for t in types]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    last_row = [InlineKeyboardButton("✖ Cancel", callback_data=cancel_data)]
    if skip_data:
        last_row.insert(0, InlineKeyboardButton("⏭ Skip", callback_data=skip_data))
    rows.append(last_row)
    return InlineKeyboardMarkup(rows)


async def add_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    args = ctx.args or []
    if args and AMOUNT_RE.match(args[0]):
        try:
            ctx.user_data["amount"] = parse_message(f"{args[0]} x")[0]
        except ParseError as e:
            await update.message.reply_text(f"⚠️ {e}")
            return ConversationHandler.END
        if len(args) >= 2:                       # /add 250 pizza  -> straight to the type buttons
            ctx.user_data["name"] = args[1].title()
            await update.message.reply_text(
                f"{rupees(ctx.user_data['amount'])} – {ctx.user_data['name']}\nPick a type (or type your own):",
                reply_markup=type_keyboard(first=guess_types(ctx.user_data['name'], ctx.user_data['amount'])))
            return ASK_TYPE
        await update.message.reply_text(f"{rupees(ctx.user_data['amount'])}. What's it for? (a name, e.g. pizza)")
        return ASK_NAME
    await update.message.reply_text("How much? (e.g. 250)   /cancel to stop")
    return ASK_AMOUNT


async def got_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    try:                                          # whole one-liner typed here? just save it
        amount, name, ttype = parse_message(text)
        if len(text.split()) >= 3:
            await save_and_reply(update.message, amount, name, ttype)
            ctx.user_data.clear()
            return ConversationHandler.END
    except ParseError:
        pass
    if not AMOUNT_RE.match(text):
        await update.message.reply_text("Please send just the amount, like 250   (/cancel to stop)")
        return ASK_AMOUNT
    amount = float(text.replace("₹", "").replace(",", "").replace("+", "").replace("-", ""))
    if amount == 0:
        await update.message.reply_text("Amount must be more than 0.")
        return ASK_AMOUNT
    ctx.user_data["amount"] = round(amount, 2)
    await update.message.reply_text(f"{rupees(ctx.user_data['amount'])}. What's it for? (a name, e.g. pizza)")
    return ASK_NAME


async def got_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["name"] = update.message.text.strip().title()
    await update.message.reply_text(
        f"{rupees(ctx.user_data['amount'])} – {ctx.user_data['name']}\nPick a type (or type your own):",
        reply_markup=type_keyboard(first=guess_types(ctx.user_data['name'], ctx.user_data['amount'])))
    return ASK_TYPE


async def got_type_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return ConversationHandler.END
    await q.answer()
    if q.data == "cancel":
        ctx.user_data.clear()
        await q.edit_message_text("Cancelled.")
        return ConversationHandler.END
    ttype = q.data[2:]
    amount, name = ctx.user_data.get("amount"), ctx.user_data.get("name")
    if amount is None or not name:
        await q.edit_message_text("That entry expired. Send /add to start again.")
        return ConversationHandler.END
    await q.edit_message_reply_markup(reply_markup=None)
    await save_and_reply(q.message, amount, name, ttype)
    ctx.user_data.clear()
    return ConversationHandler.END


async def got_type_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.strip()
    ttype = {"i": "Income", "inc": "Income", "t": "Transfer", "trf": "Transfer"}.get(raw.lower(), raw.title())
    amount, name = ctx.user_data.get("amount"), ctx.user_data.get("name")
    if amount is None or not name:
        await update.message.reply_text("That entry expired. Send /add to start again.")
        return ConversationHandler.END
    await save_and_reply(update.message, amount, name, ttype)
    ctx.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


# ---------------------------------------------------------------- views
async def today(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    d = datetime.now(TZ).strftime("%Y-%m-%d")
    rows = [r for r in read_rows() if r[0] == d]
    if not rows:
        await update.message.reply_text("Nothing logged today.")
        return
    lines = [f"{n} – {rupees(a)} ({t})" for _, n, a, t in rows]
    spent = sum(a for _, _, a, t in rows if is_spending(t))
    await update.message.reply_text("Today:\n" + "\n".join(lines) + f"\n\nSpent: {rupees(spent)}")


def summarise(rows, title):
    cats, names = defaultdict(float), defaultdict(float)
    income = transfer = excluded = 0.0
    for _, n, a, t in rows:
        if t == "Income":
            income += a
        elif t == "Transfer":
            transfer += a
        elif not is_spending(t):
            excluded += a                                   # e.g. refundable deposits
        else:
            cats[t] += a
            names[n] += a
    spent = sum(cats.values())
    msg = [title, f"Spent: {rupees(spent)}", f"Income: {rupees(income)}",
           f"Transfers: {rupees(transfer)}", f"Net (income − spent): {rupees(income - spent)}"]
    if excluded:
        msg.append(f"Not counted as spending: {rupees(excluded)}")
    if cats:
        msg.append("\nBy type:")
        msg += [f"• {c}: {rupees(a)}" for c, a in sorted(cats.items(), key=lambda x: -x[1])]
    return msg, names


async def month(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    prefix = datetime.now(TZ).strftime("%Y-%m")
    rows = [r for r in read_rows() if r[0].startswith(prefix)]
    if not rows:
        await update.message.reply_text("Nothing logged this month.")
        return
    msg, names = summarise(rows, f"{datetime.now(TZ):%B %Y}")
    if names:
        msg.append("\nTop spends:")
        msg += [f"• {n}: {rupees(a)}" for n, a in sorted(names.items(), key=lambda x: -x[1])[:5]]
    await update.message.reply_text("\n".join(msg))


async def week(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    now = datetime.now(TZ)
    monday = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    rows = [r for r in read_rows() if monday <= r[0] <= now.strftime("%Y-%m-%d")]
    if not rows:
        await update.message.reply_text("Nothing logged this week.")
        return
    msg, _ = summarise(rows, f"This week (from {monday})")
    await update.message.reply_text("\n".join(msg))


async def last(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        n = max(1, min(int(ctx.args[0]), 30)) if ctx.args else 5
    except ValueError:
        n = 5
    rows = read_rows()[-n:]
    if not rows:
        await update.message.reply_text("No entries yet.")
        return
    await update.message.reply_text(
        f"Last {len(rows)}:\n" + "\n".join(f"{d}  {nm} – {rupees(a)} ({t})" for d, nm, a, t in reversed(rows)))


async def types(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    counts = Counter(t for _, _, _, t in read_rows() if t)
    if not counts:
        await update.message.reply_text("No types yet.")
        return
    await update.message.reply_text("Types used:\n" + "\n".join(f"• {t}: {c}" for t, c in counts.most_common(30)))


async def undo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ws = sheet()
    values = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if len(values) <= 1:
        await update.message.reply_text("Nothing to undo.")
        return
    lastrow = values[-1] + [""] * 4
    ws.delete_rows(len(values))
    _saved.pop(len(values), None)
    drop_model()
    await update.message.reply_text(f"↩️ Removed: {lastrow[1]} – {lastrow[2]} ({lastrow[3]}, {norm_date(lastrow[0])})")


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("handler error", exc_info=ctx.error)
    reset_sheet()
    if isinstance(update, Update) and update.effective_message and update.effective_user \
            and update.effective_user.id == ALLOWED_ID:
        await update.effective_message.reply_text("❌ Something went wrong (sheet unreachable?). Try again.")


# ---------------------------------------------------------------- keep-awake (hosts that sleep)
def keep_awake(url, every=600):
    def loop():
        while True:
            time.sleep(every)
            if AWAKE_START <= datetime.now(TZ).hour < AWAKE_END:
                try:
                    urllib.request.urlopen(url, timeout=15)
                except Exception:
                    pass          # even a 404 counts as traffic
    threading.Thread(target=loop, daemon=True).start()


# ===================== BUDGET ADD-ON (paste into bot.py, above "# ---- wiring") =====================



def _now():
    return datetime.now(TZ)


def budget_ws():
    """The 'Budgets' tab (Type | Monthly Limit). Created automatically the first time."""
    ss = sheet().spreadsheet
    try:
        return ss.worksheet(BUDGET_TAB)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(BUDGET_TAB, rows=100, cols=2)
        ws.append_row(["Type", "Monthly Limit"])
        return ws


def read_budgets():
    """{'food': ('Food', 3000.0), 'total': ('Total', 20000.0)}"""
    out = {}
    for r in budget_ws().get_all_values(value_render_option="UNFORMATTED_VALUE")[1:]:
        if len(r) >= 2 and str(r[0]).strip() != "":
            try:
                out[str(r[0]).strip().lower()] = (str(r[0]).strip(), float(r[1]))
            except (TypeError, ValueError):
                continue
    return out


def set_budget(btype, limit):
    """limit=None removes it. Returns 'set' / 'removed' / 'missing'."""
    ws = budget_ws()
    values = ws.get_all_values()
    for i, r in enumerate(values[1:], start=2):
        if r and r[0].strip().lower() == btype.lower():
            if limit is None:
                ws.delete_rows(i)
                return "removed"
            ws.update_cell(i, 2, limit)
            return "set"
    if limit is None:
        return "missing"
    ws.append_row([btype, limit])
    return "set"


def month_spend(month_prefix=None):
    """({'food': 2100.0, ...}, total) of spending (not Income/Transfer) in a month 'YYYY-MM'."""
    prefix = month_prefix or _now().strftime("%Y-%m")
    by_type = defaultdict(float)
    for d, _, a, t in read_rows():
        if d.startswith(prefix) and is_spending(t):
            by_type[t.lower()] += a
    return dict(by_type), sum(by_type.values())


def bar(pct, width=10):
    filled = max(0, min(width, round(pct * width)))
    return "▓" * filled + "░" * (width - filled)


def spent_for(key, by_type, total):
    return total if key == "total" else by_type.get(key, 0.0)


def budget_alert(ttype, amount):
    """After every spending entry: how much of the monthly budget is left (plus warnings). Never raises."""
    try:
        if not is_spending(ttype):
            return ""
        budgets = read_budgets()
        if not budgets:
            return ""
        by_type, total = month_spend()
        now = _now()
        days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1     # including today
        keys = [ttype.lower()] + (["total"] if ttype.lower() != "total" else [])
        notes = []
        for key in keys:
            if key not in budgets:
                continue
            label, limit = budgets[key]
            if limit <= 0:
                continue
            spent = spent_for(key, by_type, total)
            left = limit - spent
            if left < 0:
                notes.append(f"🚨 {label} budget: over by {rupees(-left)} ({rupees(spent)} of {rupees(limit)})")
            else:
                icon = "⚠️" if spent / limit >= 0.8 else "💰"
                per_day = f" – about {rupees(round(left / days_left))}/day for {days_left} days" if key == "total" else ""
                notes.append(f"{icon} {label} budget: {rupees(left)} left of {rupees(limit)}{per_day}")
        return "\n".join(notes)
    except Exception:
        log.exception("budget alert failed")
        return ""


async def budget(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args or []
    if len(args) >= 2:                                   # /budget Food 3000   |   /budget Food off
        btype = " ".join(args[:-1]).strip().title()
        last = args[-1].lower()
        if last in ("off", "remove", "delete", "none"):
            res = set_budget(btype, None)
            await update.message.reply_text(
                f"🗑 Removed the {btype} budget." if res == "removed" else f"No budget found for {btype}.")
            return
        if not AMOUNT_RE.match(args[-1]):
            await update.message.reply_text("Use:  /budget Food 3000   (or  /budget Food off)")
            return
        limit = float(args[-1].replace("₹", "").replace(",", "").replace("+", "").replace("-", ""))
        if limit <= 0:
            await update.message.reply_text("Limit must be more than 0. To delete one: /budget Food off")
            return
        set_budget(btype, round(limit, 2))
        await update.message.reply_text(f"✅ {btype} budget set to {rupees(limit)} per month.")
        return
    if len(args) == 1 and AMOUNT_RE.match(args[0]):      # /budget 25000  -> overall monthly budget
        limit = float(args[0].replace("₹", "").replace(",", "").replace("+", "").replace("-", ""))
        if limit <= 0:
            await update.message.reply_text("Limit must be more than 0.")
            return
        set_budget("Total", round(limit, 2))
        await update.message.reply_text(f"✅ Monthly budget set to {rupees(limit)}. Every spending entry now shows what's left.")
        return
    if args:
        await update.message.reply_text("Use:  /budget 25000  (monthly total),  /budget Food 3000,  /budget Food off,  or just /budget")
        return

    budgets = read_budgets()                              # /budget  -> status
    if not budgets:
        await update.message.reply_text(
            "No budgets yet.\nSet one:  /budget Food 3000\nOverall limit:  /budget Total 20000")
        return
    by_type, total = month_spend()
    now = _now()
    dim = calendar.monthrange(now.year, now.month)[1]
    lines = [f"📊 Budget – {now:%B %Y} (day {now.day}/{dim})", ""]
    for key, (label, limit) in sorted(budgets.items(), key=lambda kv: (kv[0] != "total", kv[0])):
        spent = spent_for(key, by_type, total)
        pct = spent / limit if limit else 0
        flag = "🚨" if pct >= 1 else "⚠️" if pct >= 0.8 else "✅"
        left = f"{rupees(limit - spent)} left" if spent <= limit else f"over by {rupees(spent - limit)}"
        lines.append(f"{flag} {label}: {rupees(spent)} / {rupees(limit)}  {pct:.0%}\n    {bar(pct)}  {left}")
    await update.message.reply_text("\n".join(lines))


async def left(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    budgets = read_budgets()
    if not budgets:
        await update.message.reply_text("No budgets yet. Set one:  /budget Food 3000")
        return
    by_type, total = month_spend()
    now = _now()
    days_left = calendar.monthrange(now.year, now.month)[1] - now.day + 1     # including today
    lines = [f"💰 Left this month ({days_left} days incl. today)", ""]
    for key, (label, limit) in sorted(budgets.items(), key=lambda kv: (kv[0] != "total", kv[0])):
        remaining = limit - spent_for(key, by_type, total)
        if remaining >= 0:
            lines.append(f"• {label}: {rupees(remaining)} left  →  {rupees(remaining / days_left)}/day")
        else:
            lines.append(f"• {label}: over by {rupees(-remaining)} 🚨")
    await update.message.reply_text("\n".join(lines))


async def forecast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    by_type, total = month_spend()
    if total == 0:
        await update.message.reply_text("Nothing spent this month yet.")
        return
    now = _now()
    dim = calendar.monthrange(now.year, now.month)[1]
    factor = dim / now.day
    budgets = read_budgets()
    lines = [f"🔮 Month-end forecast (at the current pace, day {now.day}/{dim})", "",
             f"Total: {rupees(total)} so far → ~{rupees(total * factor)}"]
    if "total" in budgets:
        limit = budgets["total"][1]
        lines[-1] += f"  (budget {rupees(limit)}) " + ("🚨" if total * factor > limit else "✅")
    for key, spent in sorted(by_type.items(), key=lambda kv: -kv[1])[:8]:
        line = f"• {key.title()}: {rupees(spent)} → ~{rupees(spent * factor)}"
        if key in budgets:
            line += f"  (budget {rupees(budgets[key][1])}) " + ("🚨" if spent * factor > budgets[key][1] else "✅")
        lines.append(line)
    await update.message.reply_text("\n".join(lines))


async def compare(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    now = _now()
    prev_first = (now.replace(day=1) - timedelta(days=1))
    cur, cur_total = month_spend(now.strftime("%Y-%m"))
    prev, prev_total = month_spend(prev_first.strftime("%Y-%m"))
    if not cur and not prev:
        await update.message.reply_text("No spending in either month.")
        return
    lines = [f"📈 {now:%B} vs {prev_first:%B}", "",
             f"Total: {rupees(cur_total)} vs {rupees(prev_total)}  ({'+' if cur_total >= prev_total else '−'}{rupees(abs(cur_total - prev_total))})"]
    for key in sorted(set(cur) | set(prev), key=lambda k: -(cur.get(k, 0) + prev.get(k, 0)))[:10]:
        c, p = cur.get(key, 0.0), prev.get(key, 0.0)
        lines.append(f"• {key.title()}: {rupees(c)} vs {rupees(p)}  ({'+' if c >= p else '−'}{rupees(abs(c - p))})")
    lines.append("\n(This month is partial, so compare with the day of the month in mind.)")
    await update.message.reply_text("\n".join(lines))
# ===================== END BUDGET ADD-ON =====================


# ---------------------------------------------------------------- wiring
# ---------------------------------------------------------------- medicine reminder
# Every REMIND_EVERY minutes between REMIND_START and REMIND_END (default 09:00 - 13:00, every 15 min),
# every day, until you turn it off. Tapping ✅ Taken silences the rest of TODAY; /remind off stops it for good.
REMIND_START = int(os.environ.get("REMIND_START_HOUR", "9")) * 60
REMIND_END = int(os.environ.get("REMIND_END_HOUR", "13")) * 60            # inclusive: last reminder at 13:00
REMIND_EVERY = int(os.environ.get("REMIND_EVERY_MIN", "15"))
SETTINGS_TAB = "Settings"
REM_DEFAULT_TEXT = "💊 Time to take your medicine"
_rem = None                                                # cached state, mirrored in the 'Settings' sheet tab


def _settings_ws():
    ss = sheet().spreadsheet
    try:
        return ss.worksheet(SETTINGS_TAB)
    except gspread.WorksheetNotFound:
        ws = ss.add_worksheet(SETTINGS_TAB, rows=50, cols=2)
        ws.append_row(["Key", "Value"])
        return ws


def rem_state():
    """{'on': bool, 'text': str, 'done': 'YYYY-MM-DD' or ''} (loaded once, then kept in memory)."""
    global _rem
    if _rem is None:
        _rem = {"on": False, "text": REM_DEFAULT_TEXT, "done": ""}
        try:
            kv = {r[0]: r[1] for r in _settings_ws().get_all_values()[1:] if len(r) >= 2}
            _rem = {"on": kv.get("reminder_on") == "1", "text": kv.get("reminder_text") or REM_DEFAULT_TEXT,
                    "done": kv.get("reminder_done", "")}
        except Exception:
            log.exception("couldn't load reminder settings (starting with reminders off)")
    return _rem


def rem_save(**changes):
    """Update the state in memory and write it through to the sheet (so a restart doesn't forget it)."""
    st = rem_state()
    st.update(changes)
    names = {"on": "reminder_on", "text": "reminder_text", "done": "reminder_done"}
    try:
        ws = _settings_ws()
        keys = ws.col_values(1)
        for k, v in changes.items():
            val = ("1" if v else "0") if k == "on" else v
            if names[k] in keys:
                ws.update_cell(keys.index(names[k]) + 1, 2, val)
            else:
                ws.append_row([names[k], val])
                keys.append(names[k])
    except Exception:
        log.exception("couldn't save reminder settings (kept in memory only)")


def rem_due(now):
    """Is a reminder due at this moment? (on, inside the window, on a 15-min mark, not already taken today)"""
    st = rem_state()
    m = now.hour * 60 + now.minute
    return (st["on"] and st["done"] != now.strftime("%Y-%m-%d")
            and REMIND_START <= m <= REMIND_END and m % REMIND_EVERY == 0)


def _fmt_time(m):
    return datetime(2000, 1, 1, m // 60, m % 60).strftime("%-I:%M %p")


async def reminder_tick(bot, now):
    if not rem_due(now):
        return False
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Taken (stop for today)", callback_data="rm:done"),
                                InlineKeyboardButton("🔕 Turn off", callback_data="rm:off")]])
    await bot.send_message(chat_id=ALLOWED_ID, text=f"{rem_state()['text']}\n🕘 {now.strftime('%-I:%M %p')}", reply_markup=kb)
    return True


async def reminder_loop(app):
    """Wakes up on every 15-minute mark (09:00, 09:15, ...) and sends the reminder if one is due. Never dies."""
    await asyncio.to_thread(rem_state)
    while True:
        try:
            now = _now()
            nxt = ((now.hour * 60 + now.minute) // REMIND_EVERY + 1) * REMIND_EVERY
            target = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(minutes=nxt)
            await asyncio.sleep(max(1.0, (target - now).total_seconds()))
            await reminder_tick(app.bot, _now())
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("reminder loop error (continuing)")
            await asyncio.sleep(30)


def _next_reminder_text(now):
    m = now.hour * 60 + now.minute
    st = rem_state()
    today_ok = st["done"] != now.strftime("%Y-%m-%d")
    nxt = ((m // REMIND_EVERY) + 1) * REMIND_EVERY
    if today_ok and m < REMIND_START:
        return f"today at {_fmt_time(REMIND_START)}"
    if today_ok and nxt <= REMIND_END:
        return f"today at {_fmt_time(nxt)}"
    return f"tomorrow at {_fmt_time(REMIND_START)}"


async def remind(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/remind on [medicine name]  |  /remind off  |  /remind status"""
    args = ctx.args or []
    sub_cmd = args[0].lower() if args else "status"
    now = _now()
    window = f"{_fmt_time(REMIND_START)} to {_fmt_time(REMIND_END)}, every {REMIND_EVERY} min"
    if sub_cmd == "on":
        text = f"💊 Time to take: {' '.join(args[1:]).strip()}" if len(args) > 1 else rem_state()["text"]
        rem_save(on=True, text=text, done="")
        await update.message.reply_text(
            f"🔔 Reminder ON ({window}, daily).\nNext: {_next_reminder_text(now)}.\n"
            "Tap ✅ Taken on a reminder to stop for the day, or /remind off to stop completely.")
    elif sub_cmd == "off":
        rem_save(on=False)
        await update.message.reply_text("🔕 Reminder OFF. Send /remind on to start again.")
    elif sub_cmd in ("status", ""):
        st = rem_state()
        if not st["on"]:
            await update.message.reply_text("🔕 Reminder is OFF.\nTurn on:  /remind on   (or  /remind on Vitamin D)")
        else:
            taken = "  ✅ Taken today, so no more reminders until tomorrow." if st["done"] == now.strftime("%Y-%m-%d") else ""
            await update.message.reply_text(f"🔔 Reminder ON: {st['text']}\n{window}, daily.\nNext: {_next_reminder_text(now)}.{taken}")
    else:
        await update.message.reply_text("Use:  /remind on [name]   |   /remind off   |   /remind status")


async def taken(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/taken -> medicine taken, no more reminders today."""
    rem_save(done=_now().strftime("%Y-%m-%d"))
    await update.message.reply_text("✅ Nice. No more reminders today. They start again tomorrow at "
                                    f"{_fmt_time(REMIND_START)}.")


async def on_reminder_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != ALLOWED_ID:
        await q.answer()
        return
    await q.answer()
    if q.data == "rm:done":
        rem_save(done=_now().strftime("%Y-%m-%d"))
        await q.edit_message_text(f"✅ Taken. No more reminders today (back tomorrow at {_fmt_time(REMIND_START)}).")
    else:
        rem_save(on=False)
        await q.edit_message_text("🔕 Reminder turned off. Send /remind on to start again.")


COMMANDS = [
    ("add", "Add an entry with buttons (or just type: 250 pizza)"),
    ("today", "Today's entries and total"),
    ("week", "This week by type"),
    ("month", "This month: spent, income, breakdown, top spends"),
    ("last", "Last N entries, e.g. /last 10"),
    ("undo", "Delete the last entry"),
    ("fix", "Change the type of the last entry, e.g. /fix Snack"),
    ("budget", "Set or view budgets, e.g. /budget 25000"),
    ("left", "How much is left in each budget"),
    ("forecast", "Projected month-end spending"),
    ("compare", "This month vs last month"),
    ("insights", "30-day analysis: habits, one-offs, recurring bills"),
    ("guess", "What type would I pick? e.g. /guess biryani"),
    ("clean", "Sort everything under 'Other' into real types"),
    ("tidy", "Fix typo'd types in the sheet"),
    ("rename", "Rename a type, e.g. /rename Expense Bills"),
    ("remind", "Medicine reminder: /remind on, /remind off, /remind status"),
    ("taken", "Medicine taken: stop today's reminders"),
    ("types", "Types you use, with counts"),
    ("help", "Show all commands"),
]


async def _post_init(app: Application):
    """Registers the '/' command menu in Telegram automatically (same as doing it in BotFather)."""
    try:
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in COMMANDS])
    except Exception:
        log.exception("couldn't set the command menu (not fatal)")
    app.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(app))      # keep a reference


def build_app() -> Application:
    app = Application.builder().token(TOKEN).post_init(_post_init).build()
    me = filters.User(user_id=ALLOWED_ID)

    app.add_handler(CommandHandler(["start", "help"], start))      # replies to everyone (shows their id)

    conv = ConversationHandler(
        entry_points=[CommandHandler("add", add_start, filters=me)],
        states={
            ASK_AMOUNT: [MessageHandler(me & filters.TEXT & ~filters.COMMAND, got_amount)],
            ASK_NAME: [MessageHandler(me & filters.TEXT & ~filters.COMMAND, got_name)],
            ASK_TYPE: [CallbackQueryHandler(got_type_button, pattern=r"^(t:|cancel$)"),
                       MessageHandler(me & filters.TEXT & ~filters.COMMAND, got_type_text)],
        },
        fallbacks=[CommandHandler("cancel", cancel, filters=me)],
        per_message=False,
    )
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^pk:"))
    app.add_handler(CallbackQueryHandler(on_change, pattern=r"^ch:"))
    app.add_handler(CallbackQueryHandler(on_fix, pattern=r"^fx:"))
    app.add_handler(CallbackQueryHandler(on_clean, pattern=r"^cl:"))
    app.add_handler(CallbackQueryHandler(on_reminder_button, pattern=r"^rm:"))
    for name, fn in (("today", today), ("week", week), ("month", month),
                    ("last", last), ("types", types), ("undo", undo),
                    ("budget", budget), ("left", left),
                    ("forecast", forecast), ("compare", compare),
                    ("fix", fix), ("guess", guess), ("insights", insights),
                    ("clean", clean), ("tidy", tidy), ("rename", rename),
                    ("remind", remind), ("taken", taken)):
        app.add_handler(CommandHandler(name, fn, filters=me))
    app.add_handler(CommandHandler("cancel", cancel, filters=me))
    app.add_handler(MessageHandler(me & filters.TEXT & ~filters.COMMAND, quick_add))
    app.add_error_handler(on_error)
    return app


def main():
    app = build_app()
    base_url = os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if base_url:  # webhook mode: for hosts that sleep when idle (Render, ...)
        port = int(os.environ.get("PORT", "8080"))
        secret = os.environ.get("WEBHOOK_SECRET", "")
        keep_awake(base_url)
        app.run_webhook(
            listen="0.0.0.0", port=port, url_path=TOKEN,
            webhook_url=f"{base_url.rstrip('/')}/{TOKEN}",
            secret_token=secret or None,
        )
    else:         # polling mode: your PC or an always-on server
        app.run_polling()


if __name__ == "__main__":
    main()