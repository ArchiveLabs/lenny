"""let admins archive items

Deleting a book deletes its row, and with it every loan and members-only read on
it. Archiving is the reversible choice: `archived_at` is set, patrons can no longer
reach the book, and its files, row, loans and reads stay until it is restored.
NULL means the book is in the library.

Revision ID: a7c2e9d4b1f3
Revises: 16a9af603e6c
Create Date: 2026-12-06 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'a7c2e9d4b1f3'
down_revision: Union[str, None] = '16a9af603e6c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('items', sa.Column('archived_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # Archived books still have their files, so they come back as ordinary books.
    op.drop_column('items', 'archived_at')
