"""Parse '<amount> <name> [type]' messages. No dependencies.

    250 pizza                    -> (250.0, 'Pizza', None)      type left empty -> the bot auto-categorizes
    250 pizza food               -> (250.0, 'Pizza', 'Food')    typing a type still always wins
    120 "cafe coffee day"        -> (120.0, 'Cafe Coffee Day', None)    (quotes keep a multi-word name)
    50 tea biscuit               -> (50.0, 'Tea Biscuit', None)         'biscuit' isn't one of your types -> part of the name
    250 pizza #eating out        -> (250.0, 'Pizza', 'Eating Out')      '#' creates/forces a brand-new type
    5000 salary income           -> (5000.0, 'Salary', 'Income')
    +5000 salary                 -> (5000.0, 'Salary', 'Income')        leading '+' means income

How trailing words are treated is decided by `resolve`, a function that returns the proper spelling
of a type you already use (or None). Without `resolve` the old behaviour applies: everything after
the name is the type, and a missing type becomes 'Other'.
"""
import re
import shlex

AMOUNT_RE = re.compile(r"^[+\-]?[₹]?\d[\d,]*(\.\d+)?$")
TYPE_ALIASES = {"i": "Income", "inc": "Income", "income": "Income",
                "t": "Transfer", "trf": "Transfer", "transfer": "Transfer"}
DEFAULT_TYPE = "Other"


class ParseError(ValueError):
    pass


def parse_message(text: str, resolve=None):
    """Returns (amount, name, type). type is None when it should be auto-detected (needs `resolve`)."""
    try:
        words = shlex.split(text.strip().replace("’", "'"))
    except ValueError:               # unbalanced quote -> plain split
        words = text.strip().split()
    if len(words) < 2:
        raise ParseError("Send: <amount> <name>   e.g.  250 pizza   (type is optional, I'll work it out)")
    if not AMOUNT_RE.match(words[0]):
        raise ParseError("Start with the amount. Example: 250 pizza")

    plus = words[0].startswith("+")
    amount = abs(float(words[0].replace("₹", "").replace(",", "").replace("+", "")))
    if amount == 0:
        raise ParseError("Amount must be more than 0.")
    amount = round(amount, 2)
    rest = words[1:]

    # ---- legacy mode: first word is the name, everything after it is the type
    if resolve is None:
        name = rest[0].strip().title()
        type_words = rest[1:]
        if type_words:
            raw = " ".join(type_words).strip()
            return amount, name, TYPE_ALIASES.get(raw.lower(), raw.title())
        return amount, name, ("Income" if plus else DEFAULT_TYPE)

    # ---- smart mode
    hashes = [i for i, w in enumerate(rest) if w.startswith("#")]
    if hashes:                                            # '250 pizza #eating out' -> explicit (maybe new) type
        i = hashes[0]
        name = " ".join(rest[:i]).strip().title()
        raw = " ".join([rest[i].lstrip("#")] + rest[i + 1:]).strip()
        if not name or not raw:
            raise ParseError("Use:  250 pizza #eating out   (name first, then #type)")
        return amount, name, TYPE_ALIASES.get(raw.lower(), raw.title())

    for k in range(1, len(rest)):                         # longest trailing run of words that IS a known type
        raw = " ".join(rest[k:]).strip()
        found = TYPE_ALIASES.get(raw.lower()) or resolve(raw)
        if found:
            return amount, " ".join(rest[:k]).strip().title(), found

    return amount, " ".join(rest).strip().title(), ("Income" if plus else None)