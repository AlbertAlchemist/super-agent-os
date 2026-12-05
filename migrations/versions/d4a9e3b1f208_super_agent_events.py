"""super agent events and resident agent profiles

Revision ID: d4a9e3b1f208
Revises: c25e5792b417
Create Date: 2026-12-05 15:00:00.000000
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa


revision = 'd4a9e3b1f208'
down_revision = 'c25e5792b417'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'agent_profile',
        sa.Column('slug', sa.String(length=64), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('system_prompt', sa.Text(), nullable=False),
        sa.Column('model', sa.String(length=64), nullable=True),
        sa.Column('secondary_model', sa.String(length=64), nullable=True),
        sa.Column('enabled_tool_slugs', sa.JSON(), nullable=False),
        sa.Column('autonomous', sa.Boolean(), nullable=False),
        sa.Column('critic_enabled', sa.Boolean(), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('uuid', sa.String(length=36), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_agent_profile_slug'), 'agent_profile', ['slug'], unique=True)
    op.create_index(op.f('ix_agent_profile_uuid'), 'agent_profile', ['uuid'], unique=True)

    op.create_table(
        'event_rule',
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('event_type', sa.String(length=64), nullable=False),
        sa.Column('match_pattern', sa.Text(), nullable=False),
        sa.Column('agent_slug', sa.String(length=64), nullable=False),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('uuid', sa.String(length=36), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_event_rule_agent_slug'), 'event_rule', ['agent_slug'], unique=False)
    op.create_index(op.f('ix_event_rule_source'), 'event_rule', ['source'], unique=False)
    op.create_index(op.f('ix_event_rule_uuid'), 'event_rule', ['uuid'], unique=True)

    op.create_table(
        'external_event',
        sa.Column('delivery_id', sa.String(length=128), nullable=False),
        sa.Column('source', sa.String(length=32), nullable=False),
        sa.Column('event_type', sa.String(length=64), nullable=False),
        sa.Column('thread_key', sa.String(length=255), nullable=False),
        sa.Column('actor', sa.String(length=128), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('body', sa.Text(), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('callback_url', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('matched_rule_id', sa.Integer(), nullable=True),
        sa.Column('agent_slug', sa.String(length=64), nullable=True),
        sa.Column('conversation_id', sa.Integer(), nullable=True),
        sa.Column('result_summary', sa.Text(), nullable=False),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('finished_at', sa.DateTime(), nullable=True),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('uuid', sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['conversation.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['matched_rule_id'], ['event_rule.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_external_event_delivery_id'), 'external_event', ['delivery_id'], unique=True)
    op.create_index(op.f('ix_external_event_event_type'), 'external_event', ['event_type'], unique=False)
    op.create_index(op.f('ix_external_event_source'), 'external_event', ['source'], unique=False)
    op.create_index(op.f('ix_external_event_status'), 'external_event', ['status'], unique=False)
    op.create_index(op.f('ix_external_event_thread_key'), 'external_event', ['thread_key'], unique=False)
    op.create_index(op.f('ix_external_event_uuid'), 'external_event', ['uuid'], unique=True)

    with op.batch_alter_table('conversation', schema=None) as batch_op:
        batch_op.add_column(sa.Column('thread_key', sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column('agent_slug', sa.String(length=64), nullable=True))
        batch_op.create_index(op.f('ix_conversation_thread_key'), ['thread_key'], unique=False)


def downgrade() -> None:
    with op.batch_alter_table('conversation', schema=None) as batch_op:
        batch_op.drop_index(op.f('ix_conversation_thread_key'))
        batch_op.drop_column('agent_slug')
        batch_op.drop_column('thread_key')

    op.drop_index(op.f('ix_external_event_uuid'), table_name='external_event')
    op.drop_index(op.f('ix_external_event_thread_key'), table_name='external_event')
    op.drop_index(op.f('ix_external_event_status'), table_name='external_event')
    op.drop_index(op.f('ix_external_event_source'), table_name='external_event')
    op.drop_index(op.f('ix_external_event_event_type'), table_name='external_event')
    op.drop_index(op.f('ix_external_event_delivery_id'), table_name='external_event')
    op.drop_table('external_event')

    op.drop_index(op.f('ix_event_rule_uuid'), table_name='event_rule')
    op.drop_index(op.f('ix_event_rule_source'), table_name='event_rule')
    op.drop_index(op.f('ix_event_rule_agent_slug'), table_name='event_rule')
    op.drop_table('event_rule')

    op.drop_index(op.f('ix_agent_profile_uuid'), table_name='agent_profile')
    op.drop_index(op.f('ix_agent_profile_slug'), table_name='agent_profile')
    op.drop_table('agent_profile')
