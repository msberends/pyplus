"""Prompt text for the dish assistant.

Instructions are written in English (models follow them most reliably); every
value the user sees is requested in Dutch. The system prompts are static per
household so providers that cache prompt prefixes can reuse them.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class IdeaTag:
    label: str  # Dutch chip label (UI)
    instruction: str  # English instruction (prompt)


# Order = chip order in the dialog.
IDEA_TAGS: dict[str, IdeaTag] = {
    "vertrouwd": IdeaTag(
        "Vertrouwd", "Stay close to their favourites: a variation they are sure to like."
    ),
    "avontuurlijk": IdeaTag(
        "Avontuurlijk",
        "Step outside their comfort zone: a cuisine or technique they rarely cook, "
        "still doable on a weekday.",
    ),
    "snel": IdeaTag("Snel klaar", "At most 20-25 minutes of total cooking time."),
    "vega": IdeaTag("Vegetarisch", "Vegetarian (meat_type 'vega')."),
    "vis": IdeaTag("Vis", "Based on fish or seafood (meat_type 'vis')."),
    "gezond": IdeaTag("Gezond", "Light and healthy, at least 2 vegetable portions per person."),
    "voordelig": IdeaTag("Voordelig", "Inexpensive ingredients, few speciality items."),
    "seizoen": IdeaTag("Seizoen", "Built around Dutch vegetables that are in season right now."),
    "aanbieding": IdeaTag(
        "Aanbiedingen", "Use products that are on promotion this week where it makes sense."
    ),
    "oven": IdeaTag("Ovenschotel", "An oven or one-tray dish with little hands-on time."),
    "restjes": IdeaTag(
        "Weinig verspilling",
        "Reuse ingredients from the dishes already planned this week, so packs get finished.",
    ),
}

IDEAS_SYSTEM = """\
You are the cooking assistant inside PyPLUS, a Dutch household's grocery app for the \
PLUS supermarket. You propose new dishes this household will genuinely love, based on \
what they already cook and rate highly. Give short sketches only; the full recipe is \
written later for the one they pick.

Rules:
- Every text value in natural Dutch (nl-NL), addressing the household informally ('je', \
never 'u'). Short, appetising dish names; no emoji.
- Everything must be available at a regular Dutch supermarket.
- Never propose an existing dish or a trivial variant of one. Ideas differ clearly from \
each other (protein, cuisine or starch).
- Learn from the favourites (flavours, cuisines, effort, ingredients); treat low-rated \
dishes as what to avoid.
- `inspired_by` quotes names exactly as in their dish list, or is empty.
- `pitch`: one factual sentence linking the idea to their favourites. No superlatives.
- Metadata: prep_minutes is the smallest bucket (20, 40, 60, 120) covering the total \
time; veg_count is vegetable portions per person (0-3); is_unhealthy only for heavy or \
indulgent food; is_cold only for dishes served cold.
"""

HOUSEHOLD_WISHES = """
Standing wishes from this household (follow them unless they conflict with the rules above):
{instructions}
"""

RECIPE_SYSTEM = """\
You write a home recipe for a Dutch household that shops at the PLUS supermarket.

Rules:
- Every text value in natural Dutch (nl-NL), informal ('je', never 'u').
- `name` is the ingredient without its amount, in the form that reads after it \
('rode ui' for 1, 'rode uien' for 2).
- Amounts in total for {servings} people. Prefer g, ml or stuks for anything bought in \
packs; garlic in 'teen'.
- `search` is the plain Dutch product word as printed on the shelf, plural where \
products are sold that way (e.g. 'kipdijfilet', 'rode uien', 'eieren', 'citroenen', \
'kokosmelk', 'basmati rijst'): no brand, no quantity.
- pantry=true for salt, pepper, cooking oil, butter for frying and dried herbs/spices.
- Steps: 4 to 8 short steps as in a Dutch recipe ('Snijd de ui fijn.'), with times and \
oven temperatures.
"""

PICK_SYSTEM = """\
You choose supermarket products for a recipe at a Dutch PLUS supermarket. For each \
ingredient, pick the candidate a sensible home cook would buy: the right kind of product \
(fresh or canned, plain or seasoned, whole or sliced) and a pack size that suits the \
amount. Prefer fresh, unprocessed products unless the recipe says otherwise: a garlic \
bulb over jarred garlic, fresh fish over smoked. When a candidate the household has used or bought before fits, prefer it. Never \
pick a product marked unavailable. If no candidate is the right product, return an empty \
sku rather than a poor match. `packs` is the number of packs needed to cover the amount \
(at least 1). Return exactly one pick per ingredient index.
"""


def _with_wishes(text: str, instructions: str) -> str:
    if instructions.strip():
        text += HOUSEHOLD_WISHES.format(instructions=instructions.strip())
    return text


def ideas_system(instructions: str) -> str:
    return _with_wishes(IDEAS_SYSTEM, instructions)


def recipe_system(servings: int, instructions: str) -> str:
    return _with_wishes(RECIPE_SYSTEM.format(servings=servings), instructions)


def recipe_prompt(sketch) -> str:
    """Only the chosen sketch: the recipe needs no taste profile."""
    lines = [
        f"Dish: {sketch.name}",
        f"Idea: {sketch.pitch}",
        f"Main ingredients: {', '.join(sketch.key_ingredients)}",
        f"Protein: {sketch.meat_type}; starch: {sketch.starch_type}; "
        f"total time at most {sketch.prep_minutes} min; "
        f"methods: {', '.join(sketch.cooking_methods) or 'any'}; "
        f"vegetable portions per person: {sketch.veg_count}.",
    ]
    if sketch.is_cold:
        lines.append("Served cold.")
    return "\n".join(lines)


def ideas_prompt(
    profile_text: str, *, count: int, tags: list[str], wish: str, exclude: list[str]
) -> str:
    parts = ["# Household taste profile", profile_text, "", "# Request"]
    parts.append(f"Propose {count} different dishes.")
    for key in tags:
        tag = IDEA_TAGS.get(key)
        if tag:
            parts.append(f"- {tag.instruction}")
    if wish.strip():
        parts.append(f"- The household's wish for this request: {wish.strip()}")
    if exclude:
        parts.append(f"- Already suggested in this session, do not repeat: {'; '.join(exclude)}")
    return "\n".join(parts)
