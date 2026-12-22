"""Unsaved dish edits kept across reloads (pyplus.ui.pages.dishes)."""

from types import SimpleNamespace

import pytest

from pyplus.ui.pages import dishes as D


@pytest.fixture
def store(monkeypatch):
    data: dict = {}
    monkeypatch.setattr(D, "app", SimpleNamespace(storage=SimpleNamespace(user=data)))
    return data


def _row(**kw):
    base = dict(
        id=None, dish_id=None, sku="123", display_name="PLUS Kipfilet", image_url="",
        amount=1.0, amount_unit="stuks", pack_size=300.0, pack_unit="g", optional=False,
        sort_order=0,
    )  # fmt: skip
    base.update(kw)
    return D._IngRow(**base)


def _snap(dish_id=7, name="Kip kerrie", rows=None):
    meta = {"cooking_methods": ("kookplaat",), "rating": 4.0, "_original_name": "Kip kerrie"}
    return D._edit_snapshot(dish_id, name, "Kook de rijst.", meta, rows or [_row()])


def test_snapshot_is_plain_and_round_trips(store):
    row = _row()
    row.organic_alt = object()  # transient editor state is not kept
    row.search_results = [object()]
    snap = _snap(rows=[row])
    assert snap["meta"]["cooking_methods"] == ["kookplaat"]
    assert set(snap["rows"][0]) == set(D._ROW_FIELDS)

    D._store_edit(1, snap)
    loaded = D._load_edit(1, 7)
    assert D._same_edit(loaded, snap)
    assert D._IngRow(**loaded["rows"][0]).sku == "123"


def test_edits_are_per_dish_and_per_user(store):
    D._store_edit(1, _snap(7, "Kip kerrie"))
    D._store_edit(1, _snap(None, "Nieuw idee"))
    assert D._load_edit(1, 7)["name"] == "Kip kerrie"
    assert D._load_edit(1, None)["name"] == "Nieuw idee"
    assert D._load_edit(2, 7) is None  # another user

    D._clear_edit(1, 7)
    assert D._load_edit(1, 7) is None and D._load_edit(1, None) is not None
    D._clear_edit(1, None)
    assert D._EDIT_KEY not in store


def test_expired_and_malformed_edits_are_ignored(store):
    D._store_edit(1, _snap(7))
    D._store_edit(1, _snap(8))
    store[D._EDIT_KEY]["edits"]["7"]["at"] -= D._EDIT_KEEP_S + 1
    del store[D._EDIT_KEY]["edits"]["8"]["snapshot"]["rows"][0]["sku"]
    assert D._kept_edits(1) == {}


def test_same_edit_ignores_assistant_flag(store):
    a = _snap()
    b = dict(a, from_assistant=True)
    assert D._same_edit(a, b)
    assert not D._same_edit(a, _snap(name="Kip kerrie pittig"))
