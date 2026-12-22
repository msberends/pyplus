"""Unit tests for the optional dish assistant (pyplus.llm). Offline: every
provider is exercised against a mocked SDK client or HTTP transport."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from typing import get_args

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pyplus.db import models as M
from pyplus.llm import dish_ideas as D
from pyplus.llm import providers as P
from pyplus.llm import schema as S
from pyplus.llm.context import build_profile
from pyplus.llm.prompts import IDEA_TAGS, ideas_prompt, ideas_system
from pyplus.ml.interface import UserSettings
from pyplus.security import secrets

# ── Schema ────────────────────────────────────────────────────────────────────


def test_schema_vocabularies_match_app():
    from pyplus.ui.pages.dishes import _UNITS

    assert set(get_args(S.MeatType)) == set(M.MEAT_TYPES)
    assert set(get_args(S.StarchType)) == set(M.STARCH_TYPES)
    assert set(get_args(S.CookingMethod)) == set(M.COOKING_METHODS)
    assert set(get_args(S.PrepMinutes)) == set(M.PREP_TIME_BUCKETS)
    assert list(get_args(S.Unit)) == _UNITS


def _objects(schema: dict):
    defs = schema.get("$defs", {})
    yield schema
    yield from defs.values()


@pytest.mark.parametrize("model", [S.DishSketches, S.DishRecipe, S.ProductPicks])
def test_schema_is_strict_compatible(model):
    """Closed objects with every property required: what OpenAI strict mode demands."""
    for obj in _objects(model.model_json_schema()):
        assert obj.get("additionalProperties") is False
        assert set(obj["required"]) == set(obj["properties"])
        for prop in obj["properties"].values():
            assert "default" not in prop


# ── Pack maths & ranking ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "amount,unit,size,punit,expected",
    [
        (500, "g", 300, "g", 2),
        (520, "g", 500, "g", 1),  # 5% slack
        (1, "kg", 400, "g", 3),
        (400, "ml", 1, "l", 1),
        (3, "stuks", 1, "stuks", 3),
        (2, "el", 250, "ml", 1),  # incompatible units: one pack
        (500, "g", None, None, 1),
        (100_000, "g", 100, "g", 12),  # capped
    ],
)
def test_packs_needed(amount, unit, size, punit, expected):
    assert D.packs_needed(amount, unit, size, punit) == expected


def _cand(sku, name, *, available=True, used=False, bought=False):
    return D.Candidate(sku, name, "Per 300 g", 2.0, "", available, used, bought)


def test_ranking_prefers_household_history_then_fit():
    used = _cand("1", "PLUS Kipdijfilet", used=True)
    bought = _cand("2", "Kipdijfilet naturel", bought=True)
    plain = _cand("3", "Kipdijfilet")
    unavailable = _cand("4", "Kipdijfilet", available=False, used=True)
    compound = _cand("5", "Kipdijfiletreepjes gekruid")
    q = "kipdijfilet"
    ranked = sorted(
        [plain, compound, unavailable, bought, used], key=lambda c: -D.score_candidate(c, q)
    )
    assert [c.sku for c in ranked] == ["1", "2", "3", "5", "4"]


def test_ranking_counts_plural_as_the_product_itself():
    lemons = _cand("1", "PLUS Citroenen")
    juice = _cand("2", "PLUS Citroensap")
    assert D.score_candidate(lemons, "citroen") > D.score_candidate(juice, "citroen")


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("500 g aardappelen", "aardappelen"),
        ("1 teentje knoflook", "knoflook"),
        ("2 zalmfilets", "zalmfilets"),
        ("1,5 el olijfolie", "olijfolie"),
        ("rode uien", "rode uien"),
        ("7up", "7up"),
    ],
)
def test_bare_name_strips_repeated_amounts(raw, expected):
    assert D._bare_name(raw) == expected


# ── Idea cleaning ─────────────────────────────────────────────────────────────


def _ing(name="ui", search="ui", amount=1.0, unit="stuks", pantry=False):
    return S.IngredientIdea(name=name, search=search, amount=amount, unit=unit, pantry=pantry)


def _idea(name, inspired=()):
    return S.DishSketch(
        name=name,
        pitch="p",
        inspired_by=list(inspired),
        key_ingredients=["kip", "rijst"],
        prep_minutes=40,
        meat_type="kip",
        starch_type="rijst",
        cooking_methods=["kookplaat"],
        veg_count=2,
        is_cold=False,
        is_unhealthy=False,
    )


def _recipe(*ingredients):
    return S.DishRecipe(ingredients=list(ingredients), steps=["Kook de rijst."])


def _fake_calls(monkeypatch, recipe, picks=None):
    """Route build_draft's model calls: 'recipe' then (optionally) 'products'."""
    calls = []

    async def fake_call(user_id, cfg, purpose, *, system, prompt, schema):
        calls.append((purpose, system, prompt))
        value = recipe if purpose == "recipe" else picks
        if value is None:
            raise P.LLMError("unreachable")
        return P.LLMResult(value, P.Usage(1, 1), cfg.model, 0.1)

    monkeypatch.setattr(D, "_call", fake_call)
    return calls


def test_clean_ideas_drops_duplicates_and_unknown_inspirations():
    existing = {"nasi goreng": "Nasi goreng", "pasta pesto": "Pasta pesto"}
    out = D._clean_ideas(
        [
            _idea("Nasi Goreng"),  # already exists
            _idea("Kip teriyaki", inspired=["nasi goreng", "Verzonnen gerecht", "NASI GORENG"]),
            _idea("kip teriyaki"),  # duplicate within the batch
        ],
        existing,
    )
    assert [i.name for i in out] == ["Kip teriyaki"]
    assert out[0].inspired_by == ["Nasi goreng"]


# ── Prompts ───────────────────────────────────────────────────────────────────


def test_prompts_carry_wishes_tags_and_exclusions():
    system = ideas_system("Geen koriander.")
    assert "Geen koriander." in system
    assert "Standing wishes" not in ideas_system("   ")
    prompt = ideas_prompt("PROFILE", count=3, tags=["snel", "onbekend"], wish="zalm", exclude=["A"])
    assert IDEA_TAGS["snel"].instruction in prompt
    assert "zalm" in prompt and "do not repeat: A" in prompt and "PROFILE" in prompt


def test_recipe_prompt_is_minimal():
    from pyplus.llm.prompts import recipe_prompt, recipe_system

    assert "4 people" in recipe_system(4, "")
    prompt = recipe_prompt(_idea("Kipcurry"))
    assert "Kipcurry" in prompt and "kip, rijst" in prompt
    assert "favourite" not in prompt.lower()  # no taste profile resent


@pytest.mark.parametrize(
    "name,brand,expected",
    [
        ("Neutraal Scharreleieren m 12 stuks", "Neutraal", "Scharreleieren"),
        ("Eieren zo nodig (bijv. Neutraal Scharreleieren m 12 stuks)", "", "Eieren"),
        ("La Molisana Spaghetti no 15", "La Molisana", "Spaghetti"),
        ("PLUS Goudse geraspte kaas belegen 48+", "PLUS", "Goudse geraspte kaas belegen"),
        ("Banderos Tortilla wraps 12st", "Banderos", "Tortilla wraps"),
        ("Biologisch PLUS Kipfilet", "", "Kipfilet"),
        ("Coca-Cola Zero 1,5 l", "Coca-Cola", "Zero"),
    ],
)
def test_generic_name(name, brand, expected):
    from pyplus.llm.context import generic_name

    assert generic_name(name, brand) == expected


# ── Taste profile ─────────────────────────────────────────────────────────────

USER = 7


@pytest_asyncio.fixture
async def sf():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(M.Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def test_build_profile_ranks_favourites_and_keeps_personal_data_out(sf):
    today = datetime.date(2026, 11, 25)  # a Wednesday
    monday = today - datetime.timedelta(days=today.weekday())
    async with sf() as db:
        db.add(M.User(id=USER, plus_email_enc="SECRET-EMAIL", display_name="Jan", store_number=9))
        dishes = [
            M.Dish(id=1, user_id=USER, name="Curry", rating=4.0, meat_type="kip"),
            M.Dish(id=2, user_id=USER, name="Lasagne", rating=5.0, meat_type="rund"),
            M.Dish(id=3, user_id=USER, name="Stamppot", rating=None, meat_type="varken"),
            M.Dish(id=4, user_id=USER, name="Spruitjes", rating=2.0, meat_type="vega"),
            M.Dish(id=5, user_id=USER, name="Pizzeria", rating=5.0, is_restaurant=True),
            M.Dish(id=6, user_id=USER, name="Oud", rating=5.0, archived=True),
        ]
        db.add_all(dishes)
        db.add(
            M.DishIngredient(
                dish_id=1, sku="s1", display_name="Kipfilet", amount=1, amount_unit="stuks"
            )
        )
        for weeks_ago in range(4):  # Curry planned four times, Stamppot twice
            db.add(
                M.Weekmenu(
                    user_id=USER,
                    slot="ma",
                    dish_id=1,
                    week_start=monday - datetime.timedelta(weeks=weeks_ago),
                )
            )
        for weeks_ago in (1, 2):
            db.add(
                M.Weekmenu(
                    user_id=USER,
                    slot="di",
                    dish_id=3,
                    week_start=monday - datetime.timedelta(weeks=weeks_ago),
                )
            )
        await db.commit()

        profile = await build_profile(db, USER, today=today)

    assert [d.name for d in profile.favourites] == ["Lasagne", "Curry", "Stamppot"]
    assert [d.name for d in profile.disliked] == ["Spruitjes"]
    assert profile.planned_this_week == ["Curry"]
    text = profile.render()
    assert "25 november 2026" in text
    assert "Kipfilet" in text
    assert "Pizzeria" not in text and "Oud" not in text  # restaurant + archived excluded
    for private in ("SECRET-EMAIL", "Jan"):
        assert private not in text


# ── Configuration ─────────────────────────────────────────────────────────────


@pytest.fixture
def secret_key(monkeypatch):
    from pyplus.config import settings

    monkeypatch.setattr(settings, "secret_key", Fernet.generate_key().decode())
    secrets._fernet = None
    secrets._legacy_fernet = None
    yield
    secrets._fernet = None
    secrets._legacy_fernet = None


def test_config_requires_enabled_model_and_credentials(secret_key):
    s = UserSettings()
    assert D.config_from_settings(s) is None  # off by default
    s.llm_enabled = True
    s.llm_provider = "anthropic"
    s.llm_model_anthropic = "claude-opus-5-5"
    assert D.config_from_settings(s) is None  # no key yet
    s.llm_anthropic_key_enc = secrets.encrypt("sk-ant-test1234")
    cfg = D.config_from_settings(s)
    assert cfg is not None and cfg.api_key == "sk-ant-test1234"
    assert "sk-ant" not in repr(cfg)  # key never in logs/reprs
    s.llm_provider = "ollama"
    assert D.config_from_settings(s) is None  # no ollama model chosen
    s.llm_model_ollama = "gemma4:12b"
    assert D.config_from_settings(s).base_url == "http://localhost:11434"


# ── Draft building ────────────────────────────────────────────────────────────


def _product(sku, name, subtitle="Per 300 g", available=True, price=3.0):
    from plus.models import Product

    return Product(
        sku=sku,
        name=name,
        subtitle=subtitle,
        brand="",
        slug="",
        image_url="",
        price=price,
        is_available=available,
        store_number=1,
        categories=[],
    )


async def test_build_draft_deterministic(monkeypatch):
    catalogue = {
        "kipdijfilet": [_product("k1", "Kipdijfilet"), _product("k2", "Kipdijfilet bio")],
        "kokosmelk": [_product("c1", "Kokosmelk", "Per 400 ml", available=False)],
    }

    async def search(q):
        return catalogue.get(q, [])

    calls = _fake_calls(
        monkeypatch,
        _recipe(
            _ing("kipdijfilet", "kipdijfilet", 500, "g"),
            _ing("kokosmelk", "kokosmelk", 400, "ml"),
            _ing("zout", "zout", 1, "snufje", pantry=True),
        ),
    )
    phases = []
    cfg = D.AssistantConfig("ollama", "m", "medium", 2, "", smart_products=False, base_url="x")
    draft = await D.build_draft(
        1, 1, cfg, _idea("Kipcurry"), on_phase=phases.append, search=search,
        household=({"k2"}, set()),
    )  # fmt: skip

    assert phases == ["recipe", "products"]
    assert [c[0] for c in calls] == ["recipe"]  # smart products off: one call only

    assert draft.name == "Kipcurry" and not draft.products_by_model
    chicken, coconut = draft.ingredients
    assert chicken.product.sku == "k2"  # used in an existing dish wins
    assert chicken.packs == 2  # 500 g from 300 g packs
    assert coconut.product is None  # only candidate unavailable → flexible row
    assert "Uit de voorraadkast: zout." in draft.notes
    assert "500 g kipdijfilet" in draft.notes and "1. Kook de rijst." in draft.notes
    assert draft.meta["rating"] is None


async def test_build_draft_smart_pick_is_validated(monkeypatch):
    async def search(q):
        return [_product("a", "Rode ui"), _product("b", "Rode uien 1 kg", "Per 1 kg")]

    picks = S.ProductPicks(
        picks=[
            S.ProductPick(ingredient=0, sku="b", packs=1),
            S.ProductPick(ingredient=1, sku="not-a-candidate", packs=3),
            S.ProductPick(ingredient=9, sku="a", packs=1),  # out of range: ignored
        ]
    )
    calls = _fake_calls(
        monkeypatch, _recipe(_ing("rode ui", "rode ui", 2), _ing("ui", "ui", 1)), picks
    )
    cfg = D.AssistantConfig("ollama", "m", "medium", 2, "", smart_products=True, base_url="x")
    draft = await D.build_draft(1, 1, cfg, _idea("Ui"), search=search, household=(set(), set()))

    assert draft.products_by_model
    assert draft.ingredients[0].product.sku == "b" and draft.ingredients[0].packs == 1
    # Invalid sku falls back to the deterministic choice with computed packs.
    assert draft.ingredients[1].product.sku == "a" and draft.ingredients[1].packs == 1
    assert "sku a: Rode ui" in calls[1][2]


async def test_build_draft_survives_failed_product_call(monkeypatch):
    async def search(q):
        return [_product("a", "Rode uien")]

    _fake_calls(monkeypatch, _recipe(_ing("rode ui", "rode ui", 2)), picks=None)
    cfg = D.AssistantConfig("ollama", "m", "medium", 2, "", smart_products=True, base_url="x")
    draft = await D.build_draft(1, 1, cfg, _idea("Ui"), search=search, household=(set(), set()))
    assert not draft.products_by_model and draft.ingredients[0].product.sku == "a"


# ── Providers ─────────────────────────────────────────────────────────────────


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _ollama_transport(handler):
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    return factory


async def test_ollama_generate_and_list(monkeypatch):
    payload = {"picks": [{"ingredient": 0, "sku": "x", "packs": 2}]}
    seen = {}

    def handler(request: httpx.Request):
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "gemma4:12b", "capabilities": ["completion", "vision"]},
                        {"name": "nomic-embed", "capabilities": ["embedding"]},
                    ]
                },
            )
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps(payload)},
                "prompt_eval_count": 10,
                "eval_count": 5,
            },
        )

    monkeypatch.setattr(httpx, "AsyncClient", _ollama_transport(handler))
    P._OLLAMA_THINKING[("http://localhost:11434", "gemma4:12b")] = True
    p = P.OllamaProvider("http://localhost:11434/")
    assert [m.id for m in await p.list_models()] == ["gemma4:12b"]
    res = await p.generate(
        model="gemma4:12b", system="s", prompt="u", schema=S.ProductPicks, effort="low"
    )
    assert res.value.picks[0].packs == 2 and res.usage.total == 15
    assert seen["body"]["format"]["properties"]["picks"]
    assert seen["body"]["stream"] is False
    assert seen["body"]["think"] is False  # thinking only at effort "high"
    await p.generate(
        model="gemma4:12b", system="s", prompt="u", schema=S.ProductPicks, effort="high"
    )
    assert seen["body"]["think"] is True


async def test_ollama_errors_are_classified(monkeypatch):
    P._OLLAMA_THINKING[("http://localhost:11434", "m")] = False
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _ollama_transport(lambda r: httpx.Response(200, json={"message": {"content": "{}"}})),
    )
    with pytest.raises(P.LLMError) as e:
        await P.OllamaProvider("http://localhost:11434").generate(
            model="m", system="s", prompt="u", schema=S.ProductPicks, effort="low"
        )
    assert e.value.kind == "output"

    monkeypatch.setattr(
        httpx, "AsyncClient", _ollama_transport(lambda r: httpx.Response(404, text="no model"))
    )
    with pytest.raises(P.LLMError) as e:
        await P.OllamaProvider("http://localhost:11434").generate(
            model="m", system="s", prompt="u", schema=S.ProductPicks, effort="low"
        )
    assert e.value.kind == "model"


async def test_ollama_url_guard_allows_only_listed_private_hosts(monkeypatch):
    from pyplus.config import settings
    from pyplus.security.net import UnsafeUrlError, assert_llm_url

    monkeypatch.setattr(settings, "ollama_allowed_hosts", "localhost")
    await assert_llm_url("http://localhost:11434")
    with pytest.raises(UnsafeUrlError):
        await assert_llm_url("http://127.0.0.1:11434")
    with pytest.raises(UnsafeUrlError):
        await assert_llm_url("file:///etc/passwd")


def _anthropic_resp(parsed, stop="end_turn"):
    return SimpleNamespace(
        stop_reason=stop,
        parsed_output=parsed,
        content=[],
        usage=SimpleNamespace(input_tokens=100, output_tokens=50),
        model="claude-opus-5-5",
    )


def _anthropic(monkeypatch, caps, resp):
    p = P.AnthropicProvider("sk-ant-x")
    calls = {}

    async def retrieve(model):
        return SimpleNamespace(model_dump=lambda: {"capabilities": caps})

    async def parse(**kw):
        calls["plain"] = kw
        return resp

    async def beta_parse(**kw):
        calls["beta"] = kw
        return resp

    p._client = SimpleNamespace(
        models=SimpleNamespace(retrieve=retrieve),
        messages=SimpleNamespace(parse=parse),
        beta=SimpleNamespace(messages=SimpleNamespace(parse=beta_parse)),
    )
    return p, calls


async def test_anthropic_sets_effort_only_when_supported_and_uses_fallbacks(monkeypatch):
    picks = S.ProductPicks(picks=[])
    caps = {"effort": {"supported": True, "high": {"supported": True}}}
    p, calls = _anthropic(monkeypatch, caps, _anthropic_resp(picks))
    res = await p.generate(
        model="claude-opus-5-5", system="s", prompt="u", schema=S.ProductPicks, effort="high"
    )
    assert res.value is picks and res.usage.total == 150
    kw = calls["beta"]
    assert kw["fallbacks"] == "default" and kw["output_config"] == {"effort": "high"}
    assert kw["output_format"] is S.ProductPicks

    p, calls = _anthropic(monkeypatch, {"effort": {"supported": False}}, _anthropic_resp(picks))
    await p.generate(
        model="claude-haiku-4-5", system="s", prompt="u", schema=S.ProductPicks, effort="high"
    )
    assert "output_config" not in calls["plain"] and "beta" not in calls


async def test_anthropic_refusal_and_truncation(monkeypatch):
    for stop, kind in (("refusal", "refused"), ("max_tokens", "output")):
        p, _ = _anthropic(monkeypatch, {}, _anthropic_resp(None, stop=stop))
        with pytest.raises(P.LLMError) as e:
            await p.generate(
                model="claude-x", system="s", prompt="u", schema=S.ProductPicks, effort="low"
            )
        assert e.value.kind == kind


async def test_openai_retries_without_reasoning_when_rejected(monkeypatch):
    import openai

    P._OPENAI_NO_REASONING.discard("gpt-x")
    p = P.OpenAIProvider("sk-x")
    picks = S.ProductPicks(picks=[])
    seen = []

    async def parse(**kw):
        seen.append(kw)
        if "reasoning" in kw:
            raise openai.BadRequestError(
                "Unsupported parameter: 'reasoning'",
                response=httpx.Response(400, request=httpx.Request("POST", "https://x")),
                body=None,
            )
        return SimpleNamespace(
            status="completed",
            output=[],
            output_parsed=picks,
            usage=SimpleNamespace(input_tokens=3, output_tokens=4),
            model="gpt-x",
        )

    p._client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
    res = await p.generate(
        model="gpt-x", system="s", prompt="u", schema=S.ProductPicks, effort="low"
    )
    assert res.value is picks and res.usage.total == 7
    assert "reasoning" in seen[0] and "reasoning" not in seen[1]
    assert "gpt-x" in P._OPENAI_NO_REASONING
    await p.generate(model="gpt-x", system="s", prompt="u", schema=S.ProductPicks, effort="low")
    assert "reasoning" not in seen[2]  # remembered


@pytest.mark.parametrize(
    "model_id,ok",
    [
        ("gpt-5", True),
        ("gpt-4.1-mini", True),
        ("o3", True),
        ("gpt-4", False),
        ("gpt-3.5-turbo", False),
        ("gpt-4o-realtime-preview", False),
        ("text-embedding-3-large", False),
        ("dall-e-3", False),
    ],
)
def test_openai_model_filter(model_id, ok):
    assert P._openai_chat_capable(model_id) is ok


# ── Pricing ───────────────────────────────────────────────────────────────────


def test_pricing_parse_lookup_and_format():
    from pyplus.llm import pricing

    table = pricing.parse_models(
        {
            "data": [
                {"id": "anthropic/claude-opus-5.5", "pricing": {"prompt": "0.000004", "completion": "0.00002"}},
                {"id": "anthropic/claude-opus-5.5:batch", "pricing": {"prompt": "0.000002", "completion": "0.00001"}},
                {"id": "openai/gpt-5.5", "pricing": {"prompt": "0.000005", "completion": "0.00003"}},
                {"id": "some/free-model", "pricing": {"prompt": "0", "completion": "0"}},
                {"id": "broken/model", "pricing": {"prompt": "n/a"}},
            ]
        }
    )  # fmt: skip
    assert set(table) == {"anthropic/claude-opus-5.5", "openai/gpt-5.5"}
    assert pricing.display_name(table, "openai", "gpt-5.5") == "gpt-5.5"  # no name listed
    named = pricing.parse_models(
        {"data": [{"id": "openai/gpt-5.6-terra", "name": "OpenAI: GPT-5.6 Terra",
                   "pricing": {"prompt": "0.000002"}}]}
    )  # fmt: skip
    assert pricing.display_name(named, "openai", "gpt-5.6-terra-2026-10-01") == "GPT-5.6 Terra"
    assert pricing.display_name(named, "openai", "gpt-9") == "gpt-9"
    opus = pricing.lookup(table, "anthropic", "claude-opus-5-5")
    assert opus == pricing.Price(4.0, 20.0)
    assert pricing.lookup(table, "openai", "gpt-5.5-2026-08-07") == pricing.Price(5.0, 30.0)
    assert pricing.lookup(table, "ollama", "gemma4:latest") is None
    assert pricing.lookup(table, "openai", "unknown") is None
    assert opus.cost(1_000_000, 100_000) == pytest.approx(6.0)
    # Euros at the ECB rate; dollars when no rate is available.
    assert pricing.fmt_rate(opus, 1.25) == ("€\u00a03,20 ($4)", "€\u00a016 ($20)")
    assert pricing.fmt_rate(opus, None) == ("$4", "$20")
    assert pricing.fmt_rate(pricing.Price(0.75, 4.5), None) == ("$0,75", "$4,50")
    terra = pricing.Price(2.0, 12.0)
    assert pricing.fmt_rate(terra, 1.0957) == ("€\u00a01,83 ($2)", "€\u00a010,95 ($12)")
    assert pricing.fmt_rate(pricing.Price(1.999, 2.0), 1.0) == ("€\u00a02 ($2)", "€\u00a02 ($2)")
    assert pricing.fmt_cost(1.25, 1.25) == "€\u00a01,00"
    assert pricing.fmt_cost(2500.0, 2.0) == "€\u00a01.250,00"
    assert pricing.fmt_cost(0.004, 1.1) == "€\u00a0~0,01"
    assert pricing.fmt_cost(0.004, None) == "$~0,01"
    assert pricing.fmt_cost(0.42, None) == "$0,42"
    assert pricing.fmt_cost(0, 1.1) == "€\u00a00,00"


def test_parse_ecb_usd():
    from pyplus.llm import pricing

    xml = (
        "<gesmes:Envelope><Cube><Cube time='2026-11-27'>"
        "<Cube currency='JPY' rate='170.12'/><Cube currency='USD' rate='1.0957'/>"
        "</Cube></Cube></gesmes:Envelope>"
    )
    assert pricing.parse_ecb_usd(xml) == 1.0957
    assert pricing.parse_ecb_usd("<Cube currency='USD' rate='170.1'/>") is None  # implausible
    assert pricing.parse_ecb_usd("<html>maintenance</html>") is None


async def test_pricing_fetch_failure_shows_no_prices(monkeypatch):
    from pyplus.llm import pricing

    def handler(request):
        return httpx.Response(503)

    pricing._prices.reset()
    pricing._fx.reset()
    monkeypatch.setattr(httpx, "AsyncClient", _ollama_transport(handler))
    try:
        assert await pricing.price_table() == {}
        assert await pricing.usd_per_eur() is None
        # Backs off instead of refetching on every page view.
        assert pricing._prices.failed_at > 0 and pricing._fx.failed_at > 0
    finally:
        pricing._prices.reset()
        pricing._fx.reset()


async def test_pricing_fetches_and_caches(monkeypatch):
    from pyplus.llm import pricing

    hits = []

    def handler(request):
        hits.append(request.url.host)
        if request.url.host == "www.ecb.europa.eu":
            return httpx.Response(200, text="<Cube currency='USD' rate='1.10'/>")
        return httpx.Response(
            200, json={"data": [{"id": "openai/gpt-5.5", "pricing": {"prompt": "0.000005"}}]}
        )

    pricing._prices.reset()
    pricing._fx.reset()
    monkeypatch.setattr(httpx, "AsyncClient", _ollama_transport(handler))
    try:
        for _ in range(2):
            assert await pricing.usd_per_eur() == 1.10
            assert "openai/gpt-5.5" in await pricing.price_table()
        assert len(hits) == 2  # second round served from the cache
    finally:
        pricing._prices.reset()
        pricing._fx.reset()


# ── Dialog state kept across reloads ──────────────────────────────────────────


def test_dialog_state_round_trip_and_scoping(monkeypatch):
    from types import SimpleNamespace

    from pyplus.ui.components import dish_ideas as UI

    store: dict = {}
    monkeypatch.setattr(UI, "app", SimpleNamespace(storage=SimpleNamespace(user=store)))

    UI._save(1, "iets met zalm", {"snel", "vis"}, [_idea("Zalm uit de oven")])
    restored = UI._load_saved(1)
    assert restored["wish"] == "iets met zalm"
    assert restored["tags"] == ["snel", "vis"]
    assert [i.name for i in restored["ideas"]] == ["Zalm uit de oven"]

    assert UI._load_saved(2) == {"wish": "", "tags": [], "ideas": []}  # other user

    store[UI._STORE_KEY]["at"] -= UI._KEEP_S + 1  # expired
    assert UI._load_saved(1)["wish"] == ""

    UI._save(1, "x", set(), [])
    store[UI._STORE_KEY]["ideas"] = [{"name": "outdated shape"}]
    store[UI._STORE_KEY]["tags"] = ["snel", "removed-tag"]
    stale = UI._load_saved(1)
    assert stale == {"wish": "x", "tags": ["snel"], "ideas": []}

    UI._save(1, "  ", set(), [])  # nothing left to keep
    assert UI._STORE_KEY not in store


async def test_ideas_round_cost(monkeypatch):
    from pyplus.llm import pricing
    from pyplus.ui.components import dish_ideas as UI

    async def table():
        return {"openai/gpt-5.5": pricing.Price(5.0, 30.0)}

    async def fx():
        return 1.25

    monkeypatch.setattr(pricing, "price_table", table)
    monkeypatch.setattr(pricing, "usd_per_eur", fx)
    state = {"usd": 0.0, "priced": True, "cost": ""}

    await UI._add_cost(state, "openai", "gpt-5.5", P.Usage(2000, 1000))  # $0,04
    await UI._add_cost(state, "openai", "gpt-5.5", P.Usage(2000, 1000))
    assert state["cost"] == "€ 0,06"  # $0,08 at 1,25

    await UI._add_cost(state, "openai", "unknown-model", P.Usage(1, 1))
    assert state["cost"] == "" and not state["priced"]  # never a partial total

    local = {"usd": 0.0, "priced": True, "cost": ""}
    await UI._add_cost(local, "ollama", "gemma4:latest", P.Usage(5000, 500))
    assert local["cost"] == ""


async def test_model_name_keeps_local_names(monkeypatch):
    from pyplus.llm import pricing

    async def table():
        return {"openai/gpt-5.5": pricing.Price(5.0, 30.0, "OpenAI: GPT-5.5")}

    monkeypatch.setattr(pricing, "price_table", table)
    assert await pricing.model_name("openai", "gpt-5.5") == "GPT-5.5"
    assert await pricing.model_name("ollama", "gemma4:latest") == "gemma4:latest"
