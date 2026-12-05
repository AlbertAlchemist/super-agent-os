"""super agent work_item tickets and router batching fields

Revision ID: e7c2b9a4d110
Revises: d4a9e3b1f208
Create Date: 2026-12-05 15:05:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'e7c2b9a4d110'
down_revision = 'd4a9e3b1f208'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'work_item',
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('goal', sa.Text(), nullable=False),
        sa.Column('agent_slug', sa.String(length=64), nullable=False),
        sa.Column('thread_key', sa.String(length=255), nullable=False),
        sa.Column('tools', sa.JSON(), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('conversation_id', sa.Integer(), nullable=True),
        sa.Column('source_event_ids', sa.JSON(), nullable=False),
        sa.Column('result_summary', sa.Text(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('finished_at', sa.DateTime(), nullable=True),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('uuid', sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversation.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_work_item_agent_slug'), 'work_item', ['agent_slug'], unique=False)
    op.create_index(op.f('ix_work_item_status'), 'work_item', ['status'], unique=False)
    op.create_index(op.f('ix_work_item_thread_key'), 'work_item', ['thread_key'], unique=False)
    op.create_index(op.f('ix_work_item_uuid'), 'work_item', ['uuid'], unique=True)

    with op.batch_alter_table('external_event', schema=None) as batch_op:
        batch_op.add_column(sa.Column('batch_id', sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column('router_action', sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column('work_item_id', sa.Integer(), nullable=True))
        batch_op.create_index(op.f('ix_external_event_batch_id'), ['batch_id'], unique=False)
        batch_op.create_foreign_key(
            'fk_external_event_work_item_id',
            'work_item',
            ['work_item_id'],
            ['id'],
            ondelete='SET NULL',
        )


def downgrade() -> None:
    with op.batch_alter_table('external_event', schema=None) as batch_op:
        batch_op.drop_constraint('fk_external_event_work_item_id', type_='foreignkey')
        batch_op.drop_index(op.f('ix_external_event_batch_id'))
        batch_op.drop_column('work_item_id')
        batch_op.drop_column('router_action')
        batch_op.drop_column('batch_id')

    op.drop_index(op.f('ix_work_item_uuid'), table_name='work_item')
    op.drop_index(op.f('ix_work_item_thread_key'), table_name='work_item')
    op.drop_index(op.f('ix_work_item_status'), table_name='work_item')
    op.drop_index(op.f('ix_work_item_agent_slug'), table_name='work_item')
    op.drop_table('work_item')
