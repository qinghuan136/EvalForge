"""Store each user's assistant model settings."""

import sqlalchemy as sa
from alembic import op

revision = "20261130_assistant_settings"
down_revision = "20261123_code_evaluator_archive"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_assistant_settings",
        sa.Column("user_id", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("protocol", sa.Text(), nullable=False, server_default="openai_chat_completions"),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("api_key_ciphertext", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_assistant_settings")),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE",
                                name=op.f("fk_user_assistant_settings_user_id_users")),
        sa.CheckConstraint("protocol = 'openai_chat_completions'", name=op.f("ck_user_assistant_settings_protocol")),
        sa.CheckConstraint("length(trim(base_url)) > 0", name=op.f("ck_user_assistant_settings_base_url_nonblank")),
        sa.CheckConstraint("length(trim(model_name)) BETWEEN 1 AND 200",
                           name=op.f("ck_user_assistant_settings_model_name_length")),
        sa.CheckConstraint("api_key_ciphertext IS NULL OR length(api_key_ciphertext) > 0",
                           name=op.f("ck_user_assistant_settings_ciphertext_nonempty")),
    )


def downgrade() -> None:
    op.drop_table("user_assistant_settings")
