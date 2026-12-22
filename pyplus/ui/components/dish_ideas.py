"""'Gerecht bedenken' dialog: ask the assistant for dish ideas, pick one, review it.

Flow: optional wish + tags → a few idea cards (skeletons while the model thinks,
cancellable) → 'Gebruiken' resolves real PLUS products → the dish editor opens
with the draft. Nothing is saved until the user presses Opslaan there.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable

from nicegui import app, ui

from pyplus.i18n import t
from pyplus.llm import pricing
from pyplus.llm.dish_ideas import (
    AssistantConfig,
    DishDraft,
    IdeaRequest,
    build_draft,
    config_from_settings,
    generate_ideas,
    render_request,
)
from pyplus.llm.prompts import IDEA_TAGS
from pyplus.llm.providers import LLMError
from pyplus.llm.schema import DishSketch
from pyplus.ui.format import (
    cooking_emoji,
    meat_emoji,
    meat_label,
    prep_time_label,
    starch_emoji,
    starch_label,
    veg_emoji,
)

log = logging.getLogger(__name__)

_IDEAS_PER_ROUND = 3


def _fmt_tokens(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".", ",") if n >= 1000 else str(n)


def _error_text(exc: LLMError) -> str:
    if exc.kind == "config" and exc.detail == "busy":
        return t("ideas.error.busy")
    return t(f"ideas.error.{exc.kind}")


def assistant_available(session) -> bool:
    return config_from_settings(session.settings) is not None


async def open_ideas_dialog(
    user_id: int, session, on_use: Callable[[DishDraft], Awaitable[None]]
) -> None:
    cfg: AssistantConfig | None = config_from_settings(session.settings)
    if cfg is None:
        ui.notify(t("ideas.not_configured"), type="warning", position="top")
        return
    store = session.store_number or 0
    # The page element the dialog was opened from: the editor opens there too,
    # whatever task finishes the draft.
    page_anchor = ui.context.slot.parent

    saved = _load_saved(user_id)
    state: dict = {
        "ideas": saved["ideas"],  # list[DishSketch]
        "task": None,  # running generation
        "started": 0.0,
        "error": "",
        "using": None,  # index of the idea being turned into a draft
        "phase": "",  # recipe | products, while building the draft
        "tokens": 0,
        "usd": 0.0,  # list-price cost of this session's rounds
        "priced": True,  # False once a round's model had no known price
        "cost": "",  # formatted, e.g. "€ 0,03"; empty when unknown or local
        "seconds": 0.0,
        "model": cfg.model,
        "model_name": cfg.model,  # display name, resolved below
    }
    selected: set[str] = set(saved["tags"])

    def _persist() -> None:
        _save(user_id, wish.value or "", selected, state["ideas"])

    def _request() -> IdeaRequest:
        return IdeaRequest(
            wish=(wish.value or "").strip(),
            tags=tuple(k for k in IDEA_TAGS if k in selected),
            count=_IDEAS_PER_ROUND,
            exclude=tuple(i.name for i in state["ideas"]),
        )

    async def _generate(append: bool) -> None:
        if state["task"] is not None:
            return
        if not append:
            state["ideas"] = []
            state["tokens"] = 0
            state["usd"], state["priced"], state["cost"] = 0.0, True, ""
            state["seconds"] = 0.0
        state["error"] = ""
        state["started"] = time.monotonic()
        task = asyncio.ensure_future(generate_ideas(user_id, store, cfg, _request()))
        state["task"] = task
        results.refresh()
        try:
            outcome = await task
            state["ideas"] = state["ideas"] + outcome.ideas
            _persist()
            state["tokens"] += outcome.usage.total
            state["seconds"] += outcome.seconds
            state["model"] = outcome.model
            state["model_name"] = await pricing.model_name(cfg.provider, outcome.model)
            await _add_cost(state, cfg.provider, outcome.model, outcome.usage)
        except asyncio.CancelledError:
            pass
        except LLMError as exc:
            state["error"] = _error_text(exc)
        except Exception:
            log.exception("Dish ideas failed")
            state["error"] = t("ideas.error.unknown")
        finally:
            state["task"] = None
            results.refresh()

    def _cancel() -> None:
        task = state["task"]
        if task is not None:
            task.cancel()

    async def _use(idx: int) -> None:
        if state["using"] is not None:
            return
        state["using"] = idx
        results.refresh()
        try:

            def _phase(name: str) -> None:
                state["phase"] = name
                results.refresh()

            draft = await build_draft(user_id, store, cfg, state["ideas"][idx], on_phase=_phase)
            draft.source = t(
                "ideas.source",
                model=await pricing.model_name(cfg.provider, cfg.model),
                provider=t(f"ideas.provider.{cfg.provider}"),
            )
        except LLMError as exc:
            state["error"] = _error_text(exc)
            state["using"] = None
            results.refresh()
            return
        except Exception:
            log.exception("Building dish draft failed")
            state["error"] = t("ideas.error.unknown")
            state["using"] = None
            results.refresh()
            return
        _clear_saved()
        dlg.close()
        with page_anchor:
            await on_use(draft)

    async def _show_prompt() -> None:
        system, prompt = await render_request(user_id, store, cfg, _request())
        with (
            ui.dialog(value=True) as pdlg,
            ui.card().style(
                "width:760px;max-width:95vw;max-height:85vh;padding:0;align-items:stretch;"
                "display:flex;flex-direction:column"
            ),
        ):
            with ui.element("div").style(
                "display:flex;align-items:center;justify-content:space-between;"
                "padding:.75rem 1rem;border-bottom:1px solid var(--c-border)"
            ):
                ui.label(t("ideas.show_prompt")).style("font-size:15px;font-weight:700")
                ui.button(icon="sym_r_close", on_click=pdlg.close).props("flat round dense")
            ui.label(f"{system}\n{'─' * 40}\n{prompt}").style(
                "margin:0;padding:1rem;overflow:auto;flex:1;font-size:11.5px;"
                "line-height:1.5;white-space:pre-wrap;color:var(--c-text-2);"
                "font-family:ui-monospace,SFMono-Regular,Menlo,monospace"
            )

    with ui.dialog(value=True).props("persistent").classes("sp-editor-dialog") as dlg:
        dlg.on("hide", lambda _: _cancel())
        with ui.card().style(
            "width:720px;max-width:95vw;max-height:90vh;padding:0;"
            "display:flex;flex-direction:column;overflow:hidden;align-items:stretch"
        ):
            # Header
            with ui.element("div").style(
                "display:flex;align-items:center;justify-content:space-between;gap:.5rem;"
                "padding:.875rem 1.25rem;border-bottom:1px solid var(--c-border);flex-shrink:0"
            ):
                with ui.element("div").style(
                    "display:flex;align-items:center;gap:.5rem;min-width:0"
                ):
                    ui.icon("sym_r_auto_awesome", size="20px").style("color:var(--c-accent)")
                    ui.label(t("ideas.title")).style(
                        "font-size:17px;font-weight:700;color:var(--c-text);letter-spacing:-.2px"
                    )
                    model_label = ui.label(cfg.model).style(
                        "font-size:11px;color:var(--c-text-4);white-space:nowrap;"
                        "overflow:hidden;text-overflow:ellipsis"
                    )

                    async def _name_model() -> None:
                        state["model_name"] = await pricing.model_name(cfg.provider, cfg.model)
                        model_label.set_text(state["model_name"])

                    asyncio.ensure_future(_name_model())
                ui.button(icon="sym_r_close", on_click=lambda: (_cancel(), dlg.close())).props(
                    "flat round color=grey"
                )

            # Body
            with ui.element("div").style(
                "flex:1;overflow-y:auto;overflow-x:hidden;padding:1rem 1.25rem 1.25rem"
            ):
                wish = (
                    ui.textarea(
                        label=t("ideas.wish_label"), placeholder=t("ideas.wish_placeholder")
                    )
                    .props("outlined dense autogrow maxlength=300")
                    .style("width:100%")
                )
                wish.value = saved["wish"]
                wish.on_value_change(lambda _: _persist())
                with ui.element("div").style(
                    "display:flex;flex-wrap:wrap;gap:.25rem;margin:.5rem 0 .75rem"
                ):
                    for key, tag in IDEA_TAGS.items():

                        def _toggle(e, k=key) -> None:
                            (selected.add if e.value else selected.discard)(k)
                            # Filled when selected, outlined otherwise.
                            if e.value:
                                e.sender.props(remove="outline")
                            else:
                                e.sender.props("outline")
                            _persist()

                        chip = (
                            ui.chip(
                                tag.label,
                                selectable=True,
                                selected=key in selected,
                                color="primary",
                                text_color="white",
                                on_selection_change=_toggle,
                            )
                            .props("dense")
                            .classes("sp-idea-tag")
                        )
                        if key not in selected:
                            chip.props("outline")

                with ui.element("div").style(
                    "display:flex;align-items:center;gap:.5rem;flex-wrap:wrap"
                ):
                    ui.button(
                        t("ideas.generate"),
                        icon="sym_r_auto_awesome",
                        on_click=lambda: _generate(append=False),
                    ).props("unelevated rounded no-caps color=primary").style(
                        "font-size:13px;font-weight:600;height:40px"
                    )
                    ui.button(
                        t("ideas.show_prompt"),
                        on_click=_show_prompt,
                    ).props("flat dense no-caps color=grey").style("font-size:12px")
                wish.on(
                    "keydown.ctrl.enter",
                    lambda _: _generate(append=False),
                )

                @ui.refreshable
                def results() -> None:
                    _render_results(state, _generate, _cancel, _use)

                results()


async def _add_cost(state: dict, provider: str, model: str, usage) -> None:
    """Add a round's indicative cost; shown only while every round had a known price."""
    from pyplus.llm import pricing

    if provider == "ollama" or not state["priced"]:
        return
    table, fx = await asyncio.gather(pricing.price_table(), pricing.usd_per_eur())
    price = pricing.lookup(table, provider, model)
    if price is None:
        state["priced"], state["cost"] = False, ""
        return
    state["usd"] += price.cost(usage.input_tokens, usage.output_tokens)
    state["cost"] = pricing.fmt_cost(state["usd"], fx)


# ── Kept across reloads ───────────────────────────────────────────────────────
# Wish, tags and the ideas so far live in the browser's user storage (cleared on
# logout), so a reload, a server restart or a long absence does not lose them.
# Cleared once an idea becomes a draft.

_STORE_KEY = "dish_ideas"
_KEEP_S = 12 * 3600


def _load_saved(user_id: int) -> dict:
    empty = {"wish": "", "tags": [], "ideas": []}
    raw = app.storage.user.get(_STORE_KEY)
    if not isinstance(raw, dict) or raw.get("user_id") != user_id:
        return empty
    if time.time() - float(raw.get("at") or 0) > _KEEP_S:
        return empty
    try:
        ideas = [DishSketch.model_validate(i) for i in raw.get("ideas") or []]
    except ValueError:
        ideas = []  # schema changed since: keep the typed input, drop stale ideas
    return {
        "wish": str(raw.get("wish") or "")[:300],
        "tags": [k for k in raw.get("tags") or [] if k in IDEA_TAGS],
        "ideas": ideas,
    }


def _save(user_id: int, wish: str, tags: set[str], ideas: list[DishSketch]) -> None:
    if not wish.strip() and not tags and not ideas:
        _clear_saved()
        return
    app.storage.user[_STORE_KEY] = {
        "user_id": user_id,
        "at": time.time(),
        "wish": wish,
        "tags": sorted(tags),
        "ideas": [i.model_dump() for i in ideas],
    }


def _clear_saved() -> None:
    app.storage.user.pop(_STORE_KEY, None)


def _render_results(state: dict, generate, cancel, use) -> None:
    ideas: list[DishSketch] = state["ideas"]
    running = state["task"] is not None

    if not ideas and not running and not state["error"]:
        ui.label(t("ideas.empty_hint")).style(
            "font-size:12px;color:var(--c-text-4);margin-top:1rem;display:block;line-height:1.5"
        )
        return

    with ui.element("div").style(
        "display:flex;flex-direction:column;gap:.625rem;margin-top:1.125rem"
    ):
        for idx, idea in enumerate(ideas):
            _render_idea_card(idea, idx, state, use)

        if running:
            with ui.element("div").style(
                "display:flex;align-items:center;gap:.5rem;color:var(--c-text-3);font-size:12px"
            ):
                ui.spinner(size="14px", color="primary")
                ui.label(t("ideas.thinking"))
                elapsed = ui.label("").style("color:var(--c-text-4)")
                ui.timer(
                    1.0,
                    lambda: elapsed.set_text(
                        t("ideas.elapsed", s=int(time.monotonic() - state["started"]))
                    ),
                )
                ui.button(t("ideas.cancel"), on_click=cancel).props(
                    "flat dense no-caps color=grey size=sm"
                ).style("margin-left:auto;font-size:12px")
            for _ in range(_IDEAS_PER_ROUND):
                with ui.element("div").classes("sp-idea-card"):
                    ui.skeleton(height="18px", width="55%")
                    ui.skeleton(height="12px", width="90%").style("margin-top:.5rem")
                    ui.skeleton(height="12px", width="70%").style("margin-top:.25rem")

        if state["error"]:
            with ui.element("div").style(
                "display:flex;align-items:center;gap:.5rem;font-size:12px;color:var(--c-danger)"
            ):
                ui.icon("sym_r_error", size="16px")
                ui.label(state["error"])
                ui.button(
                    t("ideas.retry"),
                    on_click=lambda: generate(append=bool(ideas)),
                ).props("flat dense no-caps color=primary size=sm").style("font-size:12px")

        if ideas and not running:
            with ui.element("div").style(
                "display:flex;align-items:center;justify-content:space-between;gap:.5rem;"
                "flex-wrap:wrap;margin-top:.125rem"
            ):
                ui.button(
                    t("ideas.more"),
                    icon="sym_r_add",
                    on_click=lambda: generate(append=True),
                ).props("flat dense no-caps color=primary").style("font-size:12px")
                if state["tokens"]:  # ideas restored after a reload carry no stats
                    cost = f" ({state['cost']})" if state["cost"] else ""
                    ui.label(
                        t(
                            "ideas.stats",
                            s=round(state["seconds"]),
                            tokens=_fmt_tokens(state["tokens"]),
                            cost=cost,
                            model=state["model_name"],
                        )
                    ).style("font-size:11px;color:var(--c-text-4)")


def _render_idea_card(idea: DishSketch, idx: int, state: dict, use) -> None:
    busy = state["using"] is not None
    this = state["using"] == idx
    with ui.element("div").classes("sp-idea-card"):
        with ui.element("div").style(
            "display:flex;align-items:flex-start;justify-content:space-between;gap:.75rem"
        ):
            with ui.element("div").style("flex:1;min-width:0"):
                ui.label(idea.name).style(
                    "font-size:15px;font-weight:700;color:var(--c-text);letter-spacing:-.1px"
                )
                meta = [
                    f"{meat_emoji(idea.meat_type)} {meat_label(idea.meat_type)}".strip(),
                ]
                if idea.starch_type != "geen_anders":
                    meta.append(
                        f"{starch_emoji(idea.starch_type)} {starch_label(idea.starch_type)}".strip()
                    )
                meta.append(f"⏱ {prep_time_label(idea.prep_minutes)}")
                ve = veg_emoji(idea.veg_count)
                if ve and ve != "➖":
                    meta.append(ve)
                meta += [cooking_emoji(m) for m in dict.fromkeys(idea.cooking_methods) if m]
                ui.label(" · ".join(m for m in meta if m)).style(
                    "font-size:11px;color:var(--c-text-3);margin-top:2px"
                )
            btn = ui.button(
                t("ideas.use"),
                on_click=lambda i=idx: use(i),
            ).props("unelevated rounded no-caps color=primary size=sm")
            btn.style("font-size:12px;font-weight:600;flex-shrink:0")
            if this:
                btn.props("loading")
            elif busy:
                btn.props("disable")

        ui.label(idea.pitch).style(
            "font-size:13px;color:var(--c-text-2);line-height:1.5;margin-top:.375rem"
        )
        if idea.inspired_by:
            with ui.element("div").style(
                "display:flex;align-items:center;gap:.25rem;margin-top:.375rem"
            ):
                ui.icon("sym_r_favorite", size="13px").style("color:var(--c-accent)")
                ui.label(t("ideas.inspired_by", names=", ".join(idea.inspired_by))).style(
                    "font-size:11px;color:var(--c-text-3)"
                )
        ui.label(", ".join(idea.key_ingredients)).style(
            "font-size:11px;color:var(--c-text-4);margin-top:.25rem;line-height:1.5"
        )
        if this:
            ui.label(t(f"ideas.phase.{state['phase'] or 'recipe'}")).style(
                "font-size:11px;color:var(--c-brand-dark);margin-top:.375rem"
            )
