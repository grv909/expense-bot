"""Learns '<name> -> type' from your own history and predicts the type for new entries.

No dependencies (stdlib only). How a guess is made, strongest evidence first:
  1. Exact name seen before        ('Dosa'  -> Food, because you logged Dosa as Food 24 times)
  2. Near-identical name (typo)    ('Swigy' -> Swiggy)
  3. Words inside the name         ('Swiggy-Food' -> Food, 'Gauri-Medicine' -> Medicine)
  4. Built-in keyword list         (first-ever 'biryani' -> Food), only for types you already use
The amount is used as a tie-breaker when one name has been logged under several types
(e.g. 'Milk' 38 = Grocery, but a Rs 70 'Milk' looks like a Drink).

'Other' is treated as "no label" (it is only the default when you typed no type), so it never
overrides a real category. Typos in old types ('Foood', 'Traveo') are folded into the real type.
"""
import difflib
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

WEAK_TYPES = {"other"}                       # default/unlabelled -> weak evidence only
NOT_PREDICTED = {"income", "transfer"}       # money-in / moving money: only when you say so
STOPWORDS = {"to", "from", "for", "the", "and", "of", "at", "in", "on", "a", "bill", "new"}

# Cold-start keywords. Only used when the target type is one you already use (or a core type).
SEEDS = {
    "Food": "pizza burger biryani dosa idli vada poha paratha thali lunch dinner breakfast meal sandwich "
            "momo momos noodles pasta rice roti curry paneer chicken egg swiggy zomato dominos kfc "
            "mcdonalds restaurant cafe canteen mess tiffin fries samosa pav bhaji chaat shawarma wrap",
    "Drink": "tea chai coffee juice lassi shake milkshake soda cola pepsi coke water bottle bisleri "
             "buttermilk coconut smoothie lemonade sharbat",
    "Snack": "chips kurkure biscuit cookies chocolate icecream kulfi namkeen popcorn bhujia sweets candy "
             "cake pastry puff cutlet",
    "Grocery": "milk banana apple mango vegetables sabzi onion potato tomato dhaniya atta flour dal oil "
               "sugar salt bread curd butter ghee fruits grocery blinkit zepto bigbasket dmart",
    "Travel": "bus auto taxi cab uber ola rapido metro train flight ticket petrol diesel fuel parking toll "
              "ride railway airport",
    "Medicine": "medicine medical apollo pharmacy tablet dawai doctor opd clinic hospital vaccine lab test",
    "Bills": "rent electricity wifi broadband recharge internet gas bill emi subscription netflix",
    "Shopping": "shirt tshirt jeans shoes earbud earphone charger cable headphone bag watch amazon flipkart myntra",
    "Personal Care": "haircut hair trim beard shave shampoo conditioner scrub soap facewash razor salon parlour "
                     "spa moisturizer sunscreen toothpaste deodorant perfume",
    "Home": "sofa clean cleaning maid repair plumber electrician laundry ironing detergent broom mop "
            "furniture decor bucket",
    "Social": "party bday birthday outing treat meet gathering alumni alumini movie cinema",
}
CORE_TYPES = {"Food", "Drink", "Snack", "Grocery", "Travel", "Medicine", "Bills", "Shopping",
              "Personal Care", "Home", "Social"}


# ------------------------------------------------------------------ text helpers
def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


_SEED_INDEX = {}


def _build_seed_index():
    for t, words in SEEDS.items():
        for w in words.split():
            _SEED_INDEX.setdefault(_stem(w), t)


def tokens(name: str) -> list:
    words = re.findall(r"[a-z0-9]+", name.lower())
    return [_stem(w) for w in words if w not in STOPWORDS and not w.isdigit()]


def name_key(name: str) -> str:
    return " ".join(tokens(name))


def canon_types(raw_types):
    """Map every raw type to a clean spelling: case-fixed, typos folded into the nearest real type."""
    counts = Counter(t.strip() for t in raw_types if t and t.strip())
    by_lower = {}
    for t, c in counts.most_common():
        by_lower.setdefault(t.lower(), t.title() if t.islower() or t.isupper() else t)
    solid = [t for t, c in counts.most_common() if c >= 3]
    mapping = {}
    for t in counts:
        low = t.lower()
        target = by_lower[low]
        if counts[t] < 3 and low not in {s.lower() for s in solid}:
            close = [s for s in solid if s[0].lower() == low[0]
                     and difflib.SequenceMatcher(None, s.lower(), low).ratio() >= 0.8]
            if close:
                target = close[0]
        mapping[t] = target
    return mapping


# ------------------------------------------------------------------ model
@dataclass
class Prediction:
    type: str = ""
    confidence: float = 0.0
    reason: str = ""
    alternatives: list = field(default_factory=list)      # other plausible types, best first

    def __bool__(self):
        return bool(self.type)


class Categorizer:
    def __init__(self):
        self.by_name = defaultdict(lambda: defaultdict(list))     # name_key -> type -> [amounts]
        self.by_token = defaultdict(Counter)                      # token -> Counter(type)
        self.type_counts = Counter()
        self.display = {}                                         # lower -> nicely cased type

    # ---- training
    def fit(self, rows):
        """rows: iterable of (date, name, amount, type)."""
        rows = list(rows)
        mapping = canon_types([r[3] for r in rows])
        for _, name, amount, t in rows:
            self.learn(name, amount, mapping.get(t.strip(), t.strip()))
        return self

    def learn(self, name, amount, ttype):
        ttype = (ttype or "").strip()
        if not ttype:
            return
        self.display.setdefault(ttype.lower(), ttype)
        self.type_counts[ttype.lower()] += 1
        key = name_key(name)
        if not key:
            return
        self.by_name[key][ttype.lower()].append(float(amount))
        if ttype.lower() not in WEAK_TYPES and ttype.lower() not in NOT_PREDICTED:
            for tok in set(key.split()):
                self.by_token[tok][ttype.lower()] += 1

    @property
    def known_types(self):
        return [self.display[t] for t, _ in self.type_counts.most_common()]

    def _seed_target(self, seed: str) -> str:
        low = seed.lower()
        if low in self.display:
            return low
        for t in self.display:                           # 'for home' already covers 'Home'
            if low in t.split():
                return t
        return low

    def resolve_type(self, raw: str):
        """User-typed type text -> known type spelling, or None if it isn't a type we know."""
        low = raw.strip().lower()
        if low in self.display:
            return self.display[low]
        for core in CORE_TYPES:                          # brand-new sheet: still understand the basics
            if core.lower() == low:
                return core
        solid = [t for t, c in self.type_counts.items() if c >= 2]
        close = difflib.get_close_matches(low, solid, n=1, cutoff=0.8)
        return self.display[close[0]] if close and close[0][0] == low[0] else None

    # ---- prediction
    @staticmethod
    def _amount_fit(amount, history):
        """1.0 when amount equals the usual amount for this name/type, falling toward 0 as it differs."""
        if not history or amount <= 0:
            return 0.5
        med = sorted(history)[len(history) // 2]
        if med <= 0:
            return 0.5
        return math.exp(-abs(math.log(amount / med)))

    def _from_counts(self, per_type, amount):
        """per_type: {type_lower: [amounts]} -> (best, confidence, ranked list)."""
        strong = {t: a for t, a in per_type.items() if t not in WEAK_TYPES}
        if not strong:                                   # only 'Other' ever recorded
            return "", 0.0, []
        if len(strong) == 1:                             # one candidate: amount can't change the answer
            scores = {t: float(len(a)) for t, a in strong.items()}
        else:                                            # several: let the usual amount for each decide
            scores = {t: len(a) * (0.5 + 0.5 * self._amount_fit(amount, a)) for t, a in strong.items()}
        total = sum(scores.values())
        ranked = sorted(scores, key=scores.get, reverse=True)
        return ranked[0], scores[ranked[0]] / (total + 0.25), ranked

    def predict(self, name, amount=0.0) -> Prediction:
        key = name_key(name)
        toks = key.split()
        if not toks:
            return Prediction()

        # 1) exact name
        if key in self.by_name:
            best, conf, ranked = self._from_counts(self.by_name[key], amount)
            if best:
                n = sum(len(a) for t, a in self.by_name[key].items() if t not in WEAK_TYPES)
                return Prediction(self.display[best], conf, f"you've logged '{name}' {n}x before",
                                  [self.display[t] for t in ranked[1:3]])

        # 2) near-identical name (typo)
        near = difflib.get_close_matches(key, [k for k in self.by_name if k != key], n=1, cutoff=0.85)
        if near:
            best, conf, ranked = self._from_counts(self.by_name[near[0]], amount)
            if best:
                return Prediction(self.display[best], conf * 0.9, f"looks like '{near[0]}'",
                                  [self.display[t] for t in ranked[1:3]])

        # 3) words inside the name (+ keyword list as extra evidence)
        scores, support = Counter(), 0.0
        for tok in toks:
            dist = Counter({t: c for t, c in self.by_token.get(tok, {}).items()})
            if tok in self.display and tok not in WEAK_TYPES:      # name literally contains a type word
                dist[tok] += 4                                      # ('Gauri-Transfer', 'Gauri-Medicine')
            seed = _SEED_INDEX.get(tok)
            target = self._seed_target(seed) if seed else None
            if seed and (target in self.display or seed in CORE_TYPES):
                dist[target] += 2
                self.display.setdefault(target, seed)
            n = sum(dist.values())
            if not n:
                continue
            top_t, top_c = dist.most_common(1)[0]
            purity = top_c / n                           # 'gauri' (mixed) is weak, 'medicine' (pure) strong
            w = purity ** 2 * min(1.0, 0.4 + 0.2 * n)
            for t, c in dist.items():
                scores[t] += w * c / n
            support += w
        if scores and support > 0:
            ranked = [t for t, _ in scores.most_common()]
            share = scores[ranked[0]] / (sum(scores.values()) + 0.1)
            conf = min(0.92, share * min(1.0, support + 0.3))
            if conf >= 0.3:
                return Prediction(self.display[ranked[0]], conf, "based on words in the name",
                                  [self.display[t] for t in ranked[1:3]])

        # 4) only 'Other' history for this exact name
        if key in self.by_name:
            return Prediction("Other", 0.3, "only logged as 'Other' so far")
        return Prediction()

    def suggestions(self, name, amount=0.0, limit=4):
        """Buttons to show when we're unsure: best guess + alternatives + your most-used types."""
        p = self.predict(name, amount)
        out = [t for t in ([p.type] + p.alternatives) if t]
        for t in self.known_types:
            if t.lower() not in WEAK_TYPES and t not in out:
                out.append(t)
        return out[:limit]


_build_seed_index()