"""Settings card for the dish assistant: provider, key/URL, model, behaviour.

API keys are encrypted at rest and never sent back to the browser: the card only
shows the last four characters of a stored key.
"""

from __future__ import annotations

import asyncio
import datetime
import logging

from nicegui import ui

from pyplus.i18n import t
from pyplus.llm.providers import PROVIDER_LABELS, LLMError, ModelOption, make_provider

log = logging.getLogger(__name__)

# Preferred default per provider when the user has not chosen a model yet. Falls
# back to the first (newest) model the provider lists.
_PREFERRED = {"anthropic": "claude-opus-5-5"}

_LABEL = "font-size:13px;font-weight:600;color:var(--c-text)"
_HINT = "font-size:11px;color:var(--c-text-3);line-height:1.5"
_ROW = "padding:.625rem 0;border-top:1px solid var(--c-border)"


def _model_attr(provider: str) -> str:
    return f"llm_model_{provider}"


def _key_attr(provider: str) -> str:
    return f"llm_{provider}_key_enc"


def _fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".", ",")
    if n >= 1_000:
        return f"{n / 1_000:.1f}k".replace(".", ",")
    return str(n)


def render_llm_settings(settings, user_id: int, save_fn) -> None:
    from pyplus.security import secrets

    state: dict = {"models": {}, "status": {}, "loading": False}

    async def _save() -> None:
        await save_fn()

    def _stored_key(provider: str) -> str:
        enc = getattr(settings, _key_attr(provider), "")
        return (secrets.decrypt(enc) or "") if enc else ""

    async def _load_models(provider: str) -> None:
        """Fetch the live model list and pick a sensible default if none is set."""
        try:
            if provider == "ollama":
                p = make_provider("ollama", base_url=settings.llm_ollama_url)
            else:
                p = make_provider(provider, api_key=_stored_key(provider))
        except LLMError as exc:
            state["status"][provider] = ("", exc.kind)
            body.refresh()
            return
        state["loading"] = True
        body.refresh()
        try:
            models: list[ModelOption] = await p.list_models()
            if provider != "ollama":
                # Readable names ("GPT-5.6 Terra") where the provider gives only ids.
                from pyplus.llm import pricing

                table = await pricing.price_table()
                models = [
                    ModelOption(
                        m.id,
                        pricing.display_name(table, provider, m.id) if m.label == m.id else m.label,
                    )
                    for m in models
                ]
            state["models"][provider] = models
            state["status"][provider] = (
                t("settings.llm.models_found", n=len(models))
                if models
                else t("settings.llm.models_none"),
                "",
            )
            attr = _model_attr(provider)
            ids = [m.id for m in models]
            if ids and getattr(settings, attr) not in ids:
                preferred = _PREFERRED.get(provider)
                setattr(settings, attr, preferred if preferred in ids else ids[0])
                await _save()
        except LLMError as exc:
            state["status"][provider] = ("", exc.kind)
        finally:
            state["loading"] = False
            body.refresh()

    def _configured(provider: str) -> bool:
        if provider == "ollama":
            return bool(settings.llm_ollama_url.strip())
        return bool(getattr(settings, _key_attr(provider), ""))

    # ── Master switch ─────────────────────────────────────────────────────────
    with ui.row().style("align-items:flex-start;gap:.75rem;padding:0 0 .5rem"):
        sw = ui.switch(value=settings.llm_enabled).props("color=primary size=sm")
        with ui.element("div").style("flex:1"):
            ui.label(t("settings.llm.enable")).style(_LABEL)
            ui.label(t("settings.llm.enable_hint")).style(_HINT)

    async def _toggle() -> None:
        settings.llm_enabled = bool(sw.value)
        await _save()
        body.refresh()
        if settings.llm_enabled and _configured(settings.llm_provider):
            await _load_models(settings.llm_provider)

    sw.on("update:model-value", lambda _: asyncio.ensure_future(_toggle()))

    @ui.refreshable
    def body() -> None:
        if not settings.llm_enabled:
            return
        provider = settings.llm_provider

        with ui.element("div").style(
            "display:flex;gap:.5rem;align-items:flex-start;padding:.625rem .75rem;"
            "background:var(--c-surface-2);border-radius:var(--r-md);margin:.25rem 0 .5rem"
        ):
            ui.icon("sym_r_shield", size="16px").style(
                "color:var(--c-text-3);flex-shrink:0;margin-top:1px"
            )
            ui.label(t("settings.llm.privacy")).style(_HINT)

        # Provider
        with ui.element("div").style(_ROW):
            ui.label(t("settings.llm.provider")).style(_LABEL)
            prov = (
                ui.select(PROVIDER_LABELS, value=provider)
                .props("outlined dense options-dense")
                .style("max-width:280px;margin-top:.25rem")
            )

            async def _on_provider() -> None:
                settings.llm_provider = prov.value
                await _save()
                body.refresh()
                if _configured(prov.value) and prov.value not in state["models"]:
                    await _load_models(prov.value)

            prov.on("update:model-value", lambda _: asyncio.ensure_future(_on_provider()))

        # Credentials / address
        with ui.element("div").style(_ROW):
            if provider == "ollama":
                ui.label(t("settings.llm.ollama_url")).style(_LABEL)
                url = (
                    ui.input(value=settings.llm_ollama_url, placeholder="http://localhost:11434")
                    .props("outlined dense")
                    .style("width:100%;margin-top:.25rem")
                )

                async def _save_url() -> None:
                    new = (url.value or "").strip().rstrip("/")
                    if new == settings.llm_ollama_url:
                        return
                    settings.llm_ollama_url = new
                    await _save()
                    await _load_models("ollama")

                url.on("blur", lambda _: asyncio.ensure_future(_save_url()))
                url.on("keydown.enter", lambda _: asyncio.ensure_future(_save_url()))
            else:
                _render_key(provider)

        # Model
        with ui.element("div").style(_ROW):
            with ui.row().style("align-items:center;justify-content:space-between;width:100%"):
                ui.label(t("settings.llm.model")).style(_LABEL)
                ui.button(
                    t("settings.llm.models_refresh"),
                    icon="sym_r_refresh",
                    on_click=lambda: asyncio.ensure_future(_load_models(provider)),
                ).props("flat dense no-caps color=primary size=sm").style("font-size:12px")
            attr = _model_attr(provider)
            current = getattr(settings, attr)
            options = {m.id: m.label for m in state["models"].get(provider, [])}
            if current and current not in options:
                options = {current: current, **options}
            if state["loading"]:
                ui.skeleton(height="40px").style("max-width:360px;margin-top:.25rem")
            else:
                sel = (
                    ui.select(options, value=current or None, with_input=True)
                    .props("outlined dense options-dense")
                    .style("max-width:360px;width:100%;margin-top:.25rem")
                )

                price_hint = ui.label("").style(_HINT + ";margin-top:.25rem;display:block")

                async def _show_price(model: str, p=provider, lbl=price_hint) -> None:
                    from pyplus.llm import pricing

                    if p == "ollama":
                        lbl.set_text(t("settings.llm.price_local"))
                        return
                    table, fx = await asyncio.gather(pricing.price_table(), pricing.usd_per_eur())
                    price = pricing.lookup(table, p, model)
                    if price is None:
                        lbl.set_text("")
                        return
                    inp, out = pricing.fmt_rate(price, fx)
                    key = "settings.llm.price" if fx else "settings.llm.price_usd"
                    lbl.set_text(t(key, inp=inp, out=out))

                async def _on_model(s=sel, a=attr) -> None:
                    setattr(settings, a, s.value or "")
                    await _save()
                    await _show_price(s.value or "")

                if current:
                    asyncio.ensure_future(_show_price(current))

                sel.on("update:model-value", lambda _: asyncio.ensure_future(_on_model()))
            message, kind = state["status"].get(provider, ("", ""))
            if kind:
                ui.label(t(f"ideas.error.{kind}")).style(
                    "font-size:11px;color:var(--c-danger);margin-top:.25rem;display:block"
                )
            elif message:
                ui.label(message).style(_HINT + ";margin-top:.25rem;display:block")

        # Effort + servings
        with ui.element("div").style(_ROW + ";display:flex;gap:1rem;flex-wrap:wrap"):
            with ui.element("div").style("flex:1;min-width:180px"):
                ui.label(t("settings.llm.effort")).style(_LABEL)
                eff = (
                    ui.select(
                        {k: t(f"settings.llm.effort.{k}") for k in ("low", "medium", "high")},
                        value=settings.llm_effort,
                    )
                    .props("outlined dense options-dense")
                    .style("margin-top:.25rem")
                )

                async def _on_effort() -> None:
                    settings.llm_effort = eff.value
                    await _save()

                eff.on("update:model-value", lambda _: asyncio.ensure_future(_on_effort()))
                ui.label(t("settings.llm.effort_hint")).style(_HINT + ";margin-top:.25rem")
            with ui.element("div").style("width:130px"):
                ui.label(t("settings.llm.servings")).style(_LABEL)
                srv = (
                    ui.number(value=settings.llm_servings, min=1, max=12, step=1, format="%d")
                    .props("outlined dense")
                    .style("margin-top:.25rem")
                )

                async def _on_servings() -> None:
                    try:
                        settings.llm_servings = max(1, min(12, int(srv.value or 2)))
                    except (TypeError, ValueError):
                        return
                    await _save()

                srv.on("blur", lambda _: asyncio.ensure_future(_on_servings()))

        # Smart product choice
        with ui.row().style("align-items:flex-start;gap:.75rem;" + _ROW):
            smart = ui.switch(value=settings.llm_smart_products).props("color=primary size=sm")
            with ui.element("div").style("flex:1"):
                ui.label(t("settings.llm.smart_products")).style(_LABEL)
                ui.label(t("settings.llm.smart_products_hint")).style(_HINT)

            async def _on_smart() -> None:
                settings.llm_smart_products = bool(smart.value)
                await _save()

            smart.on("update:model-value", lambda _: asyncio.ensure_future(_on_smart()))

        # Standing wishes
        with ui.element("div").style(_ROW):
            ui.label(t("settings.llm.instructions")).style(_LABEL)
            ui.label(t("settings.llm.instructions_hint")).style(_HINT)
            instr = (
                ui.textarea(value=settings.llm_instructions)
                .props("outlined dense autogrow maxlength=1000 counter")
                .style("width:100%;margin-top:.25rem")
            )

            async def _on_instr() -> None:
                settings.llm_instructions = (instr.value or "").strip()
                await _save()

            instr.on("blur", lambda _: asyncio.ensure_future(_on_instr()))

        usage_line()

    def _render_key(provider: str) -> None:
        ui.label(t("settings.llm.api_key")).style(_LABEL)
        if not secrets.is_available():
            ui.label(t("settings.llm.key_needs_encryption")).style(
                "font-size:12px;color:var(--c-danger)"
            )
            return
        stored = _stored_key(provider)
        if stored:
            with ui.row().style("align-items:center;gap:.5rem;margin:.25rem 0"):
                ui.icon("sym_r_key", size="16px").style("color:var(--c-brand-dark)")
                ui.label(t("settings.llm.key_saved", tail=stored[-4:])).style(
                    "font-size:12px;color:var(--c-text-2)"
                )

                async def _remove(p=provider) -> None:
                    setattr(settings, _key_attr(p), "")
                    state["models"].pop(p, None)
                    state["status"].pop(p, None)
                    await _save()
                    body.refresh()

                ui.button(
                    t("settings.llm.key_remove"),
                    on_click=lambda: asyncio.ensure_future(_remove()),
                ).props("flat dense no-caps color=negative size=sm").style("font-size:12px")
        key_in = (
            ui.input(
                placeholder=t("settings.llm.key_replace") if stored else "sk-…",
                password=True,
                password_toggle_button=True,
            )
            .props("outlined dense autocomplete=off")
            .style("width:100%;margin-top:.25rem")
        )

        async def _save_key(p=provider) -> None:
            value = (key_in.value or "").strip()
            if not value:
                return
            setattr(settings, _key_attr(p), secrets.encrypt(value) or "")
            key_in.value = ""
            await _save()
            await _load_models(p)

        key_in.on("blur", lambda _: asyncio.ensure_future(_save_key()))
        key_in.on("keydown.enter", lambda _: asyncio.ensure_future(_save_key()))

    def usage_line() -> None:
        label = ui.label("").style(
            "font-size:11px;color:var(--c-text-4);padding-top:.625rem;"
            "border-top:1px solid var(--c-border);display:block"
        )

        async def _fill() -> None:
            from pyplus.db import repo
            from pyplus.db.engine import AsyncSessionLocal

            month_start = datetime.datetime.now().replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            from pyplus.llm import pricing

            async with AsyncSessionLocal() as db:
                rows = await repo.get_llm_usage_by_model(db, user_id, month_start)
            n = sum(r[2] for r in rows)
            if not n:
                label.set_text(t("settings.llm.usage_none"))
                return
            text = t("settings.llm.usage", n=n, tokens=_fmt_tokens(sum(r[3] + r[4] for r in rows)))
            label.set_text(text)
            if any(provider != "ollama" for provider, *_ in rows):
                table, fx = await asyncio.gather(pricing.price_table(), pricing.usd_per_eur())
                cost, complete = 0.0, True
                for provider, model, _, tin, tout in rows:
                    if provider == "ollama":
                        continue
                    price = pricing.lookup(table, provider, model)
                    if price is None:
                        complete = False
                        continue
                    cost += price.cost(tin, tout)
                if complete:
                    text += " · " + t("settings.llm.usage_cost", cost=pricing.fmt_cost(cost, fx))
                label.set_text(text)

        asyncio.ensure_future(_fill())

    body()
    if settings.llm_enabled and _configured(settings.llm_provider):
        asyncio.ensure_future(_load_models(settings.llm_provider))
