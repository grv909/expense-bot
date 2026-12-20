"""Spending analysis. Pure Python (stdlib only): takes rows, returns text. Easy to test offline.

rows = [(date 'YYYY-MM-DD', name, amount, type), ...]
"""
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from categorizer import name_key

ONE_OFF_LIMIT = 2000                    # a single entry at/above this is a "one-off", not daily life
DELIVERY = re.compile(r"swiggy|zomato|dunzo|blinkit|zepto|instamart", re.I)
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _d(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def _inr(x):
    return f"₹{x:,.0f}"


def _window(rows, start, end):
    return [r for r in rows if start <= _d(r[0]) <= end]


def split_one_offs(rows, limit=ONE_OFF_LIMIT):
    everyday = [r for r in rows if r[2] < limit]
    one_offs = [r for r in rows if r[2] >= limit]
    return everyday, one_offs


def recurring(rows, min_amount=500):
    """Bills that come back roughly monthly with a similar amount -> [(name, amount, last_date, next_due)]."""
    groups = defaultdict(list)
    for d, n, a, t in rows:
        if a >= min_amount:
            groups[name_key(n)].append((_d(d), a, n))
    out = []
    for key, items in groups.items():
        items.sort()
        if len(items) < 2:
            continue
        gaps = [(b[0] - a[0]).days for a, b in zip(items, items[1:])]
        amts = [x[1] for x in items]
        if all(24 <= g <= 38 for g in gaps) and max(amts) <= min(amts) * 1.25:
            last = items[-1]
            out.append((last[2], sum(amts) / len(amts), last[0], last[0] + timedelta(days=round(sum(gaps) / len(gaps)))))
    return sorted(out, key=lambda x: -x[1])


def report(rows, is_spending, today=None, days=30):
    """The /insights message."""
    today = today or date.today()
    spend = [r for r in rows if is_spending(r[3])]
    if not spend:
        return "Not enough data yet. Log a few more entries first."

    start = today - timedelta(days=days - 1)
    prev_start, prev_end = start - timedelta(days=days), start - timedelta(days=1)
    cur, prev = _window(spend, start, today), _window(spend, prev_start, prev_end)
    if not cur:
        return f"Nothing logged in the last {days} days."

    first = min(_d(r[0]) for r in spend)
    span = min(days, (today - first).days + 1)          # don't dilute the average before you started logging
    ev, big = split_one_offs(cur)
    ev_prev, _ = split_one_offs(prev)
    ev_total, big_total = sum(r[2] for r in ev), sum(r[2] for r in big)

    L = [f"🔎 Insights – last {span} days", ""]
    L.append(f"Total spent: {_inr(ev_total + big_total)}")
    if big:
        names = ", ".join(f"{r[1]} {_inr(r[2])}" for r in sorted(big, key=lambda r: -r[2])[:4])
        L.append(f"• One-offs (≥{_inr(ONE_OFF_LIMIT)}): {_inr(big_total)}  [{names}]")
    L.append(f"• Everyday: {_inr(ev_total)}  →  {_inr(ev_total / span)}/day")
    if ev_prev and (today - first).days >= days + 7:
        p = sum(r[2] for r in ev_prev)
        ch = (ev_total - p) / p
        L.append(f"• Everyday vs previous {days} days: {'+' if ch >= 0 else '−'}{abs(ch):.0%} ({_inr(p)} before)")

    cats = defaultdict(float)
    for r in ev:
        cats[r[3]] += r[2]
    if cats:
        L += ["", "Where everyday money goes:"]
        for c, a in sorted(cats.items(), key=lambda x: -x[1])[:5]:
            L.append(f"• {c}: {_inr(a)} ({a / ev_total:.0%})")

    other = sum(a for c, a in cats.items() if c.strip().lower() == "other")
    if ev_total and other / ev_total >= 0.10:
        L.append(f"❓ {_inr(other)} ({other / ev_total:.0%}) is still uncategorised ('Other'). Run /clean to sort it out.")

    small = [r for r in ev if r[2] < 100]
    if len(small) >= 10:
        s = sum(r[2] for r in small)
        L += ["", f"🪙 Small spends: {len(small)} entries under ₹100 = {_inr(s)} ({s / ev_total:.0%} of everyday spend)."]

    names = defaultdict(lambda: [0, 0.0])
    for r in ev:
        k = name_key(r[1])
        names[k][0] += 1
        names[k][1] += r[2]
    show = {name_key(r[1]): r[1] for r in ev}
    habits = [(show[k], c, a) for k, (c, a) in names.items() if c >= 5]
    habits.sort(key=lambda x: -x[2])
    if habits:
        L += ["", "🔁 Habits (5+ times):"]
        for n, c, a in habits[:4]:
            L.append(f"• {n}: {c}× = {_inr(a)}  (avg {_inr(a / c)})")

    deliv = [r for r in ev if DELIVERY.search(r[1])]
    if len(deliv) >= 3:
        a = sum(r[2] for r in deliv)
        L.append(f"\n🛵 Delivery apps: {len(deliv)} orders = {_inr(a)} (avg {_inr(a / len(deliv))}).")

    per_day = defaultdict(float)
    for r in ev:
        per_day[_d(r[0])] += r[2]
    wd = defaultdict(list)
    for d, a in per_day.items():
        wd[d.weekday()].append(a)
    if len(per_day) >= 14:
        avg = {k: sum(v) / len(v) for k, v in wd.items() if len(v) >= 2}
        if len(avg) >= 4:
            hi, lo = max(avg, key=avg.get), min(avg, key=avg.get)
            L.append(f"\n📅 Priciest weekday: {WEEKDAYS[hi]} (avg {_inr(avg[hi])}); cheapest: {WEEKDAYS[lo]} ({_inr(avg[lo])}).")

    rec = recurring(spend)
    if rec:
        L += ["", "📌 Recurring:"]
        for n, a, last, nxt in rec[:3]:
            L.append(f"• {n}: ~{_inr(a)} monthly, last {last:%d %b}, next around {nxt:%d %b}")

    logged = {_d(r[0]) for r in rows if start <= _d(r[0]) <= today}
    missing = [(start + timedelta(i)) for i in range(span) if (start + timedelta(i)) not in logged]
    if len(missing) >= 3:
        L.append(f"\n📝 No entries on {len(missing)} of the last {span} days, so totals may be a bit low.")
    return "\n".join(L)