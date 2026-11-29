"""Store product-linked dish ingredients as pack counts ("stuks").

The dish editor used to switch a row's unit to the product's pack unit when a
product was picked (e.g. "g" for a "Per 200 g" product) while keeping the pack
count as the amount, which stored "1 g" for one 200 g pack. Regular (non-flexible)
ingredients have no unit picker, so their amount is always a pack count: reset
their unit to "stuks". Flexible rows keep their free unit.

Revision ID: q3l4m5n6o7p8
Revises: p2k3l4m5n6o7
Create Date: 2026-11-29

"""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "q3l4m5n6o7p8"
down_revision: Union[str, None] = "p2k3l4m5n6o7"
branch_labels: Union[str, None] = None
depends_on: Union[str, None] = None


def upgrade() -> None:
    op.execute(
        "UPDATE dish_ingredients SET amount_unit = 'stuks' "
        "WHERE flexible = 0 AND amount_unit != 'stuks'"
    )


def downgrade() -> None:
    # Data-only fix; the original (wrong) units are not worth restoring.
    pass
