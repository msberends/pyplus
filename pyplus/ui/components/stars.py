"""Read-only star rating (0-5, half stars), shared by the dish cards and the weekmenu."""

from __future__ import annotations

from nicegui import ui


def star_rating(rating: float, *, size: str = "14px") -> None:
    """Render five stars filled up to `rating` (half-star precision). Display only."""
    with (
        ui.element("div")
        .style("display:inline-flex;gap:1px;flex-shrink:0;align-items:center")
        .props(f'role=img aria-label="{rating:g} van 5 sterren"')
    ):
        for i in range(1, 6):
            if rating >= i:
                icon, color = "star", "var(--c-warning)"
            elif rating >= i - 0.5:
                icon, color = "star_half", "var(--c-warning)"
            else:
                icon, color = "star_border", "var(--c-border-strong)"
            ui.icon(icon, size=size).style(f"color:{color}")
