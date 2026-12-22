"""Structured-output schemas shared by every provider.

The same Pydantic models drive OpenAI (strict JSON schema), Anthropic
(``output_config.format``) and Ollama (``format``), so the shapes stay within
the JSON-schema subset all three accept: every field required, no defaults, no
numeric bounds, closed objects, enums via ``Literal``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# Kept in sync with pyplus.db.models and the dish editor (asserted by tests).
MeatType = Literal["vega", "kip", "rund", "varken", "vis", "gecombineerd"]
StarchType = Literal["aardappels", "pasta", "rijst", "noedels", "deeg", "wraps", "geen_anders"]
CookingMethod = Literal["kookplaat", "oven", "magnetron", "airfryer"]
PrepMinutes = Literal[20, 40, 60, 120]
Unit = Literal["stuks", "g", "kg", "ml", "l", "tl", "el", "mok", "snufje", "plak", "teen", "takje"]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IngredientIdea(_Closed):
    name: str = Field(description="Generic Dutch product name, e.g. 'kipdijfilet', 'kokosmelk'.")
    search: str = Field(
        description="Short Dutch search query (1-2 words, no brand) for the supermarket catalogue."
    )
    amount: float = Field(description="Total amount for the whole household.")
    unit: Unit
    pantry: bool = Field(
        description="True for basics most kitchens already have: salt, pepper, oil, dried herbs."
    )


class DishSketch(_Closed):
    """A light idea: enough to judge it, cheap to generate. The full recipe is
    only written for the sketch the user picks (see DishRecipe)."""

    name: str = Field(description="Short, appetising Dutch dish name.")
    pitch: str = Field(
        description="One Dutch sentence on why this suits this household, "
        "referring to their own favourites."
    )
    inspired_by: list[str] = Field(
        description="Exact names of the household's existing dishes this idea builds on (0-3)."
    )
    key_ingredients: list[str] = Field(description="The 3-6 main ingredients, in Dutch.")
    prep_minutes: PrepMinutes
    meat_type: MeatType
    starch_type: StarchType
    cooking_methods: list[CookingMethod]
    veg_count: Literal[0, 1, 2, 3]
    is_cold: bool
    is_unhealthy: bool


class DishSketches(_Closed):
    ideas: list[DishSketch]


class DishRecipe(_Closed):
    ingredients: list[IngredientIdea]
    steps: list[str] = Field(description="Concise Dutch preparation steps.")


class ProductPick(_Closed):
    ingredient: int = Field(description="Index of the ingredient in the request.")
    sku: str = Field(description="SKU of the chosen candidate, or empty string if none fits.")
    packs: int = Field(description="Number of packs to buy to cover the amount (at least 1).")


class ProductPicks(_Closed):
    picks: list[ProductPick]
