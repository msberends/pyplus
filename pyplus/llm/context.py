"""The household's taste profile, as context for dish ideas.

Built purely from the local database (dishes, ratings, week-menu history, order
history, cached promotions): never calls PLUS. Deliberately contains no personal
data (no e-mail, name, address or store), only food.

"High-ranked" combines two explainable signals: the star rating the user gave and
how often the dish actually made it onto a week menu.
"""

from __future__ import annotations

import datetime
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

_MONTHS_NL = (
    "januari", "februari", "maart", "april", "mei", "juni", "juli",
    "augustus", "september", "oktober", "november", "december",
)  # fmt: skip

_HISTORY_WEEKS = 52
_MAX_FAVOURITES = 12
_MAX_FREQUENT_BUYS = 20
_MAX_PROMOS = 50
_MAX_INGREDIENTS_PER_DISH = 8


# Pack/grade noise at the end of a product name: "12 stuks", "500 g", "no 15", "48+".
_NAME_TAIL = re.compile(
    r"(\s+(m|l|xl)\b)?\s+(\d+([.,]\d+)?\s*(x\s*\d+([.,]\d+)?\s*)?"
    r"(st|stuks?|g|gr|gram|kg|ml|cl|l|liter)\b|no\.?\s*\d+|\d+\+).*$",
    re.IGNORECASE,
)
_NAME_PREFIXES = ("biologisch", "plus", "neutraal")


def generic_name(name: str, brand: str = "") -> str:
    """A product name reduced to what it is: the taste signal without the tokens.

    'Neutraal Scharreleieren m 12 stuks' → 'Scharreleieren';
    'Eieren zo nodig (bijv. …)' → 'Eieren'; 'La Molisana Spaghetti no 15' with
    brand 'La Molisana' → 'Spaghetti'.
    """
    n = name.split(" (")[0].strip()
    n = re.sub(r"\s+zo nodig$", "", n, flags=re.IGNORECASE)
    prefixes = tuple(p for p in (brand.strip().casefold(), *_NAME_PREFIXES) if p)
    changed = True
    while changed:
        changed = False
        for prefix in prefixes:
            if n.casefold().startswith(prefix + " "):
                n = n[len(prefix) + 1 :].lstrip()
                changed = True
    n = _NAME_TAIL.sub("", n).strip(" ,-")
    return n[:1].upper() + n[1:] if n else name


@dataclass(frozen=True)
class DishSummary:
    name: str
    rating: float | None
    planned: int  # times on a week menu within the history window
    meat_type: str | None
    starch_type: str | None
    prep_minutes: int | None
    veg_count: int | None
    cooking_methods: tuple[str, ...]
    ingredients: tuple[str, ...]

    @property
    def score(self) -> float:
        """Rating (neutral 3 when unrated) plus a diminishing bonus for being planned."""
        return (self.rating if self.rating is not None else 3.0) + 0.5 * math.log1p(self.planned)


@dataclass
class TasteProfile:
    today: datetime.date
    dishes: list[DishSummary] = field(default_factory=list)
    planned_this_week: list[str] = field(default_factory=list)
    frequent_buys: list[str] = field(default_factory=list)
    promotions: list[str] = field(default_factory=list)

    @property
    def favourites(self) -> list[DishSummary]:
        liked = [
            d
            for d in self.dishes
            if (d.rating is not None and d.rating >= 3.5) or (d.rating is None and d.planned >= 2)
        ]
        return sorted(liked, key=lambda d: (-d.score, d.name))[:_MAX_FAVOURITES]

    @property
    def disliked(self) -> list[DishSummary]:
        return [d for d in self.dishes if d.rating is not None and d.rating <= 2.5]

    def habits(self) -> dict[str, str]:
        """Distribution of meat/starch/prep across what is actually eaten."""
        weighted = [(d, max(d.planned, 1)) for d in self.dishes]
        total = sum(w for _, w in weighted) or 1

        def dist(attr: str) -> str:
            c: Counter[str] = Counter()
            for d, w in weighted:
                v = getattr(d, attr)
                if v:
                    c[str(v)] += w
            return ", ".join(f"{k} {round(100 * v / total)}%" for k, v in c.most_common(6))

        vegs = [(d.veg_count, w) for d, w in weighted if d.veg_count is not None]
        preps = sorted(d.prep_minutes for d, _ in weighted if d.prep_minutes)
        out = {
            "protein": dist("meat_type"),
            "starch": dist("starch_type"),
        }
        if preps:
            out["typical prep time"] = f"≤ {preps[len(preps) // 2]} min (median)"
        if vegs:
            avg = sum(v * w for v, w in vegs) / sum(w for _, w in vegs)
            out["vegetable portions per dish"] = f"{avg:.1f} of 3 on average"
        return {k: v for k, v in out.items() if v}

    def render(self) -> str:
        """Compact, stable plain-text rendering for the prompt."""
        month = _MONTHS_NL[self.today.month - 1]
        lines = [f"Date: {self.today.day} {month} {self.today.year} (the Netherlands)."]

        fav = self.favourites
        if fav:
            lines += ["", "## Favourite dishes (highest rated / most often planned)"]
            for d in fav:
                bits = [f"rating {d.rating:g}/5" if d.rating is not None else "unrated"]
                if d.planned:
                    bits.append(f"planned {d.planned}x")
                for v in (d.meat_type, d.starch_type):
                    if v:
                        bits.append(v)
                if d.prep_minutes:
                    bits.append(f"≤{d.prep_minutes} min")
                if d.cooking_methods:
                    bits.append("/".join(d.cooking_methods))
                lines.append(f"- {d.name} ({', '.join(bits)})")
                if d.ingredients:
                    lines.append(f"  ingredients: {'; '.join(d.ingredients)}")

        if self.disliked:
            lines += ["", "## Rated low (avoid this style)"]
            lines += [f"- {d.name} ({d.rating:g}/5)" for d in self.disliked]

        habits = self.habits()
        if habits:
            lines += ["", "## Eating habits"]
            lines += [f"- {k}: {v}" for k, v in habits.items()]

        if self.dishes:
            lines += ["", "## All existing dishes (do not propose these again)"]
            lines.append("; ".join(sorted(d.name for d in self.dishes)))

        if self.planned_this_week:
            lines += ["", "## Already planned this week"]
            lines.append("; ".join(self.planned_this_week))

        if self.frequent_buys:
            lines += ["", "## Frequently bought products"]
            lines.append("; ".join(self.frequent_buys))

        if self.promotions:
            lines += ["", "## On promotion at their PLUS this week"]
            lines += [f"- {p}" for p in self.promotions]

        return "\n".join(lines)


def _week_start(day: datetime.date) -> datetime.date:
    return day - datetime.timedelta(days=day.weekday())


async def build_profile(
    db: AsyncSession,
    user_id: int,
    *,
    store_number: int = 0,
    include_promotions: bool = False,
    today: datetime.date | None = None,
) -> TasteProfile:
    from pyplus.db import repo
    from pyplus.db.models import OrderCache, OrderItemCache, Weekmenu

    today = today or datetime.date.today()
    profile = TasteProfile(today=today)

    dishes = await repo.get_dishes(db, user_id)
    ingredients = await repo.get_all_dish_ingredients_for_user(db, user_id)
    brands = await _brands_by_sku(
        db, {i.sku for ings in ingredients.values() for i in ings if i.sku}
    )

    cutoff = today - datetime.timedelta(weeks=_HISTORY_WEEKS)
    rows = await db.execute(
        select(Weekmenu.dish_id, Weekmenu.week_start).where(
            Weekmenu.user_id == user_id,
            Weekmenu.week_start >= cutoff,
            Weekmenu.dish_id.is_not(None),
        )
    )
    planned: Counter[int] = Counter()
    this_week: set[int] = set()
    current = _week_start(today)
    for dish_id, week_start in rows.all():
        if week_start <= current:
            planned[dish_id] += 1
        if week_start == current:
            this_week.add(dish_id)

    for d in dishes:
        if d.is_restaurant:
            continue  # eating out says little about what to cook
        try:
            methods = tuple(json.loads(d.cooking_methods or "[]"))
        except ValueError:
            methods = ()
        ings = tuple(
            dict.fromkeys(
                generic_name(i.display_name, brands.get(i.sku, ""))
                for i in ingredients.get(d.id, [])
                if not i.optional and i.display_name
            )
        )[:_MAX_INGREDIENTS_PER_DISH]
        profile.dishes.append(
            DishSummary(
                name=d.name,
                rating=d.rating,
                planned=planned.get(d.id, 0),
                meat_type=d.meat_type,
                starch_type=d.starch_type,
                prep_minutes=d.prep_minutes,
                veg_count=d.veg_count,
                cooking_methods=methods,
                ingredients=ings,
            )
        )
    by_id = {d.id: d.name for d in dishes}
    profile.planned_this_week = sorted(by_id[i] for i in this_week if i in by_id)

    # Frequently bought: summed quantity over dated online orders in the window.
    buys = await db.execute(
        select(OrderItemCache.sku, OrderItemCache.name, func.sum(OrderItemCache.quantity))
        .join(OrderCache, OrderCache.order_id == OrderItemCache.order_id)
        .where(
            OrderItemCache.user_id == user_id,
            OrderCache.user_id == user_id,
            OrderCache.delivery_date >= cutoff,
            OrderItemCache.quantity > 0,
        )
        .group_by(OrderItemCache.sku, OrderItemCache.name)
        .order_by(func.sum(OrderItemCache.quantity).desc())
        .limit(_MAX_FREQUENT_BUYS * 2)  # generic names collapse duplicates
    )
    rows_buys = buys.all()
    buy_brands = await _brands_by_sku(db, {sku for sku, _, _ in rows_buys})
    generic = dict.fromkeys(generic_name(n, buy_brands.get(sku, "")) for sku, n, _ in rows_buys)
    profile.frequent_buys = list(generic)[:_MAX_FREQUENT_BUYS]

    if include_promotions and store_number:
        profile.promotions = await _promotion_lines(store_number, current)
    return profile


async def _brands_by_sku(db: AsyncSession, skus: set[str]) -> dict[str, str]:
    """Brand per sku from the product caches (catalogue first, then purchases)."""
    from pyplus.db.models import ProductCache, PurchasedProductCache

    if not skus:
        return {}
    out: dict[str, str] = {}
    for model in (PurchasedProductCache, ProductCache):
        rows = await db.execute(select(model.sku, model.brand).where(model.sku.in_(skus)))
        out.update({sku: brand for sku, brand in rows.all() if brand})
    return out


async def _promotion_lines(store_number: int, week_start: datetime.date) -> list[str]:
    from plus.models import Promotion
    from pyplus.services.promos import _load_payload

    data = await _load_payload(store_number, week_start)
    if not data:
        return []
    out: list[str] = []
    for raw in data.get("promotions") or []:
        try:
            p = Promotion(**raw)
        except TypeError:
            continue
        if p.is_free_delivery:
            continue
        what = p.name or p.subtitle.removeprefix("Bijv. ") or p.category_label
        if not what:
            continue
        label = f" [{p.label}]" if p.label else ""
        out.append(f"{p.brand + ' ' if p.brand else ''}{what}{label}".strip())
        if len(out) >= _MAX_PROMOS:
            break
    return out
