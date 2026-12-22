"""Dish ideas: from taste profile to a reviewable dish draft.

Sketch first, detail on demand, so the slow part (model output) is spent only
on what the user actually picks. All steps follow an explicit user action:

1. :func:`generate_ideas` — one call returning a few short sketches grounded in
   the household's favourites (name, pitch, metadata, main ingredients).
2. :func:`build_draft` — for the sketch the user picks: one call writes the
   recipe (amounts, search terms, steps) from the sketch alone; then real
   products are found in the locally synced store catalogue. Candidates are
   ranked deterministically (used in the household's dishes > bought before >
   available > name fit); with *smart product choice* on, the model picks among
   the top candidates and sets pack counts. A failure there falls back to the
   deterministic choice.

Nothing is saved here: the draft opens in the dish editor and the user decides.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import math
import re
from dataclasses import dataclass, field
from typing import Callable

from pyplus.llm.providers import (
    Effort,
    LLMError,
    LLMResult,
    Provider,
    Usage,
    make_provider,
)
from pyplus.llm.schema import DishRecipe, DishSketch, DishSketches, IngredientIdea, ProductPicks

log = logging.getLogger(__name__)

_CANDIDATES_PER_INGREDIENT = 6
_SEARCH_LIMIT = 30
_MAX_PACKS = 12

# One generation per user at a time: a double tap must not double the bill.
_user_locks: dict[int, asyncio.Lock] = {}


def _lock_for(user_id: int) -> asyncio.Lock:
    return _user_locks.setdefault(user_id, asyncio.Lock())


# ── Configuration ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AssistantConfig:
    provider: str
    model: str
    effort: Effort
    servings: int
    instructions: str
    smart_products: bool
    api_key: str = field(default="", repr=False)
    base_url: str = ""

    def make_provider(self) -> Provider:
        return make_provider(self.provider, api_key=self.api_key, base_url=self.base_url)


def config_from_settings(settings) -> AssistantConfig | None:
    """The usable assistant configuration, or None when off or incomplete."""
    from pyplus.security import secrets

    if not getattr(settings, "llm_enabled", False):
        return None
    provider = settings.llm_provider
    model = {
        "anthropic": settings.llm_model_anthropic,
        "openai": settings.llm_model_openai,
        "ollama": settings.llm_model_ollama,
    }.get(provider, "")
    if not model:
        return None
    api_key = ""
    base_url = ""
    if provider in ("anthropic", "openai"):
        enc = (
            settings.llm_anthropic_key_enc
            if provider == "anthropic"
            else settings.llm_openai_key_enc
        )
        api_key = (secrets.decrypt(enc) or "") if enc else ""
        if not api_key:
            return None
    elif provider == "ollama":
        base_url = settings.llm_ollama_url.strip()
        if not base_url:
            return None
    else:
        return None
    effort = settings.llm_effort if settings.llm_effort in ("low", "medium", "high") else "medium"
    return AssistantConfig(
        provider=provider,
        model=model,
        effort=effort,
        servings=max(1, min(12, int(settings.llm_servings or 2))),
        instructions=settings.llm_instructions or "",
        smart_products=bool(settings.llm_smart_products),
        api_key=api_key,
        base_url=base_url,
    )


async def _call(
    user_id: int, cfg: AssistantConfig, purpose: str, *, system: str, prompt: str, schema
) -> LLMResult:
    """One provider call, always recorded in the usage log (success or failure)."""
    from pyplus.db import repo
    from pyplus.db.engine import AsyncSessionLocal

    started = datetime.datetime.now()
    try:
        result = await cfg.make_provider().generate(
            model=cfg.model, system=system, prompt=prompt, schema=schema, effort=cfg.effort
        )
    except LLMError as exc:
        seconds = (datetime.datetime.now() - started).total_seconds()
        log.warning("LLM %s call failed (%s/%s): %s", purpose, cfg.provider, cfg.model, exc)
        async with AsyncSessionLocal() as db:
            await repo.log_llm_call(
                db, user_id, provider=cfg.provider, model=cfg.model, purpose=purpose,
                seconds=seconds, ok=False, error_kind=exc.kind,
            )  # fmt: skip
        raise
    async with AsyncSessionLocal() as db:
        await repo.log_llm_call(
            db, user_id, provider=cfg.provider, model=result.model, purpose=purpose,
            input_tokens=result.usage.input_tokens, output_tokens=result.usage.output_tokens,
            seconds=result.seconds,
        )  # fmt: skip
    log.info(
        "LLM %s call ok (%s/%s): %d+%d tokens in %.1fs",
        purpose, cfg.provider, result.model, result.usage.input_tokens,
        result.usage.output_tokens, result.seconds,
    )  # fmt: skip
    return result


# ── Step 1: ideas ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class IdeaRequest:
    wish: str = ""
    tags: tuple[str, ...] = ()
    count: int = 3
    exclude: tuple[str, ...] = ()


@dataclass
class IdeasOutcome:
    ideas: list[DishSketch]
    usage: Usage
    model: str
    seconds: float


async def render_request(
    user_id: int, store_number: int, cfg: AssistantConfig, req: IdeaRequest
) -> tuple[str, str]:
    """(system, prompt) exactly as they would be sent: also used for 'show prompt'."""
    from pyplus.db.engine import AsyncSessionLocal
    from pyplus.llm.context import build_profile
    from pyplus.llm.prompts import ideas_prompt, ideas_system

    async with AsyncSessionLocal() as db:
        profile = await build_profile(
            db, user_id, store_number=store_number, include_promotions="aanbieding" in req.tags
        )
    system = ideas_system(cfg.instructions)
    prompt = ideas_prompt(
        profile.render(),
        count=req.count,
        tags=list(req.tags),
        wish=req.wish,
        exclude=list(req.exclude),
    )
    return system, prompt


def _clean_ideas(ideas: list[DishSketch], existing: dict[str, str]) -> list[DishSketch]:
    """Drop exact duplicates of existing dishes; keep only real `inspired_by` names."""
    out: list[DishSketch] = []
    seen: set[str] = set()
    for idea in ideas:
        key = idea.name.strip().casefold()
        if not key or key in existing or key in seen:
            continue
        seen.add(key)
        # `inspired_by` must name a real dish; unknown names are dropped.
        real = [existing.get(n.strip().casefold()) for n in idea.inspired_by]
        real = list(dict.fromkeys(n for n in real if n))
        out.append(idea.model_copy(update={"inspired_by": real}))
    return out


async def generate_ideas(
    user_id: int, store_number: int, cfg: AssistantConfig, req: IdeaRequest
) -> IdeasOutcome:
    from pyplus.db import repo
    from pyplus.db.engine import AsyncSessionLocal

    lock = _lock_for(user_id)
    if lock.locked():
        raise LLMError("config", "busy")
    async with lock:
        system, prompt = await render_request(user_id, store_number, cfg, req)
        result = await _call(
            user_id, cfg, "ideas", system=system, prompt=prompt, schema=DishSketches
        )
        async with AsyncSessionLocal() as db:
            dishes = await repo.get_dishes(db, user_id, include_archived=True)
        existing = {d.name.strip().casefold(): d.name for d in dishes}
        ideas = _clean_ideas(result.value.ideas, existing)
        if not ideas:
            raise LLMError("output", "no usable ideas")
        return IdeasOutcome(ideas, result.usage, result.model, result.seconds)


# ── Step 2: draft with real products ───────────────────────────────────────────


@dataclass
class Candidate:
    sku: str
    name: str
    subtitle: str
    price: float
    image_url: str
    available: bool
    used: bool  # in one of the household's dishes
    bought: bool  # in their purchase history
    score: float = 0.0
    raw: object = field(default=None, repr=False, compare=False)  # plus.models.Product


@dataclass
class DraftIngredient:
    label: str  # what the recipe asks for, e.g. "500 g kipdijfilet"
    amount: float
    unit: str
    product: Candidate | None = None
    packs: int = 1
    pack_size: float | None = None
    pack_unit: str | None = None


@dataclass
class DishDraft:
    name: str
    notes: str
    meta: dict
    ingredients: list[DraftIngredient]
    source: str  # model id; the dialog replaces it with a display label
    products_by_model: bool = False


_TO_BASE = {
    "g": ("g", 1.0),
    "kg": ("g", 1000.0),
    "ml": ("ml", 1.0),
    "cl": ("ml", 10.0),
    "l": ("ml", 1000.0),
    "stuks": ("stuks", 1.0),
}


def packs_needed(amount: float, unit: str, pack_size: float | None, pack_unit: str | None) -> int:
    """Packs covering `amount unit`, with 5% slack so 520 g fits a 500 g pack."""
    a = _TO_BASE.get(unit)
    p = _TO_BASE.get(pack_unit or "")
    if not a or not p or a[0] != p[0] or not pack_size or amount <= 0:
        return 1
    need = amount * a[1] / (pack_size * p[1])
    return max(1, min(_MAX_PACKS, math.ceil(need - 0.05)))


_LEADING_AMOUNT = re.compile(
    r"^\s*\d+(?:[.,]\d+)?\s*"
    r"(?:g|gr|gram|kg|ml|cl|l|liter|el|eetlepels?|tl|theelepels?|teen|tenen|teentjes?|"
    r"stuks?|plakjes?|plak|takjes?|snufje|mok)?\.?\s+",
    re.IGNORECASE,
)


def _bare_name(name: str) -> str:
    """Ingredient name without an amount the model may have repeated in it."""
    return _LEADING_AMOUNT.sub("", name).strip() or name.strip()


def _fmt_amount(amount: float, unit: str) -> str:
    num = f"{amount:g}".replace(".", ",")
    return f"{num} {unit}" if unit != "stuks" else num


def _forms(word: str) -> set[str]:
    """A Dutch noun and its common plural forms: citroen → citroenen, ui → uien."""
    return {word, word + "en", word + "s", word + "n", word + "'s"}


def score_candidate(c: Candidate, query: str) -> float:
    """Explainable ranking: household history first, then availability and name fit."""
    name = c.name.casefold()
    tokens = [t for t in re.findall(r"\w+", query.casefold()) if len(t) > 1]
    words = set(re.findall(r"\w+", name))
    s = 0.0
    s += 4.0 if c.used else 0.0
    s += 2.0 if c.bought else 0.0
    s += 2.0 if c.available else -6.0
    if tokens and all(t in name for t in tokens):
        s += 1.5
    if tokens and words & _forms(tokens[-1]):
        s += 1.5  # the head noun is a whole word (or its plural), not part of a compound
    s -= 0.015 * len(name)
    return s


async def find_candidates(
    ing: IngredientIdea,
    search: Callable,
    used: set[str],
    bought: set[str],
) -> list[Candidate]:
    """Ranked catalogue candidates for one ingredient."""
    base = ing.search.strip() or ing.name.strip()
    # Substring search on a short word ("citroen") fills up with compounds
    # (citroensap, citroenthee); the plural query finds the product itself.
    plurals = (base + "en", base + "s") if " " not in base and len(base) >= 2 else ()
    queries = list(dict.fromkeys(q for q in (base, *plurals, ing.name.strip()) if len(q) >= 2))
    found: dict[str, Candidate] = {}
    for q in queries:
        for p in await search(q):
            if p.sku in found:
                continue
            found[p.sku] = Candidate(
                sku=p.sku,
                name=p.name,
                subtitle=p.subtitle or "",
                price=p.price or 0.0,
                image_url=p.image_url or "",
                available=bool(p.is_available),
                used=p.sku in used,
                bought=p.sku in bought,
                raw=p,
            )
    for c in found.values():
        c.score = score_candidate(c, ing.search or ing.name)
    return sorted(found.values(), key=lambda c: -c.score)


def _pick_prompt(ingredients: list[IngredientIdea], candidates: list[list[Candidate]]) -> str:
    lines = ["# Ingredients and candidate products"]
    for i, (ing, cands) in enumerate(zip(ingredients, candidates)):
        lines.append(f"[{i}] {ing.name}: {_fmt_amount(ing.amount, ing.unit)}")
        if not cands:
            lines.append("  (no candidates)")
        for c in cands[:_CANDIDATES_PER_INGREDIENT]:
            flags = []
            if c.used:
                flags.append("used in their dishes")
            if c.bought:
                flags.append("bought before")
            if not c.available:
                flags.append("UNAVAILABLE")
            price = f"€ {c.price:.2f}" if c.price else "price unknown"
            extra = f" [{', '.join(flags)}]" if flags else ""
            lines.append(
                f"  - sku {c.sku}: {c.name} ({c.subtitle or 'size unknown'}, {price}){extra}"
            )
    return "\n".join(lines)


async def _household_skus(user_id: int) -> tuple[set[str], set[str]]:
    from sqlalchemy import select

    from pyplus.db.engine import AsyncSessionLocal
    from pyplus.db.models import Dish, DishIngredient, OrderItemCache, PurchasedProductCache

    async with AsyncSessionLocal() as db:
        used = await db.execute(
            select(DishIngredient.sku)
            .join(Dish, Dish.id == DishIngredient.dish_id)
            .where(Dish.user_id == user_id, DishIngredient.sku != "")
        )
        bought_cat = await db.execute(
            select(PurchasedProductCache.sku).where(PurchasedProductCache.user_id == user_id)
        )
        bought_ord = await db.execute(
            select(OrderItemCache.sku).where(OrderItemCache.user_id == user_id)
        )
    return (
        {r[0] for r in used.all()},
        {r[0] for r in bought_cat.all()} | {r[0] for r in bought_ord.all()},
    )


def _notes(recipe: DishRecipe, pantry: list[IngredientIdea], servings: int) -> str:
    """Recipe amounts live in the notes: ingredient rows hold pack counts."""
    parts = [
        f"Voor {servings} personen: "
        + ", ".join(
            f"{_fmt_amount(i.amount, i.unit)} {_bare_name(i.name)}"
            for i in recipe.ingredients
            if not i.pantry
        )
        + "."
    ]
    if pantry:
        parts.append("Uit de voorraadkast: " + ", ".join(_bare_name(i.name) for i in pantry) + ".")
    parts.append("")
    parts += [f"{n}. {step.strip()}" for n, step in enumerate(recipe.steps, start=1)]
    return "\n".join(parts)


async def build_draft(
    user_id: int,
    store_number: int,
    cfg: AssistantConfig,
    sketch: DishSketch,
    *,
    on_phase: Callable[[str], None] | None = None,
    search: Callable | None = None,
    household: tuple[set[str], set[str]] | None = None,
) -> DishDraft:
    """Write the recipe for the chosen sketch, then match it to store products.

    `on_phase` is told "recipe" and then "products" so the UI can show progress.
    """
    from pyplus.llm.prompts import recipe_prompt, recipe_system
    from pyplus.services.dishes import _parse_pack_from_subtitle

    phase = on_phase or (lambda _p: None)
    phase("recipe")
    result = await _call(
        user_id, cfg, "recipe",
        system=recipe_system(cfg.servings, cfg.instructions),
        prompt=recipe_prompt(sketch), schema=DishRecipe,
    )  # fmt: skip
    recipe: DishRecipe = result.value
    if not recipe.ingredients:
        raise LLMError("output", "recipe without ingredients")
    phase("products")

    if search is None:
        from pyplus.services.search import search_catalogue

        async def search(q: str):  # noqa: F811 — default catalogue search
            return await search_catalogue(store_number, q, _SEARCH_LIMIT)

    used, bought = household if household is not None else await _household_skus(user_id)
    shop = [i for i in recipe.ingredients if not i.pantry]
    pantry = [i for i in recipe.ingredients if i.pantry]
    candidates = [await find_candidates(i, search, used, bought) for i in shop]

    # Deterministic baseline: best available candidate, else nothing.
    chosen: list[Candidate | None] = [
        next((c for c in cands if c.available), None) for cands in candidates
    ]
    packs: list[int | None] = [None] * len(shop)
    by_model = False

    if cfg.smart_products and any(candidates):
        from pyplus.llm.prompts import PICK_SYSTEM

        try:
            result = await _call(
                user_id, cfg, "products",
                system=PICK_SYSTEM, prompt=_pick_prompt(shop, candidates), schema=ProductPicks,
            )  # fmt: skip
            for pick in result.value.picks:
                if not 0 <= pick.ingredient < len(shop):
                    continue
                pool = {c.sku: c for c in candidates[pick.ingredient][:_CANDIDATES_PER_INGREDIENT]}
                if pick.sku == "":
                    chosen[pick.ingredient] = None
                elif pick.sku in pool and pool[pick.sku].available:
                    chosen[pick.ingredient] = pool[pick.sku]
                    packs[pick.ingredient] = max(1, min(_MAX_PACKS, pick.packs))
            by_model = True
        except LLMError as exc:
            log.info("Smart product choice unavailable, using ranking: %s", exc)

    rows: list[DraftIngredient] = []
    for i, ing in enumerate(shop):
        product = chosen[i]
        row = DraftIngredient(
            label=_bare_name(ing.name), amount=ing.amount, unit=ing.unit, product=product
        )
        if product is not None:
            row.pack_size, row.pack_unit = _parse_pack_from_subtitle(product.subtitle)
            row.packs = packs[i] or packs_needed(ing.amount, ing.unit, row.pack_size, row.pack_unit)
        rows.append(row)

    meta = {
        "prep_minutes": sketch.prep_minutes,
        "meat_type": sketch.meat_type,
        "starch_type": sketch.starch_type,
        "veg_count": sketch.veg_count,
        "cooking_methods": list(dict.fromkeys(sketch.cooking_methods)),
        "is_cold": sketch.is_cold,
        "is_unhealthy": sketch.is_unhealthy,
        "is_restaurant": False,
        "is_dinner": True,
        "rating": None,
        "group_name": "",
        "cooldown_weeks": None,
    }
    return DishDraft(
        name=sketch.name.strip(),
        notes=_notes(recipe, pantry, cfg.servings),
        meta=meta,
        ingredients=rows,
        source=cfg.model,
        products_by_model=by_model,
    )
