"""Move personal settings into shared storage and add LLM evaluator drafts and releases."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261201_llm_evaluator_storage"
down_revision = "20261130_assistant_settings"
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(none_as_null=True)
USER_SETTINGS = "user_settings"
LLM_EVALUATORS = "llm_evaluators"
LLM_VERSIONS = "llm_evaluator_versions"
CUSTOM_OWNER_CHECK = "ck_evaluators_custom_evaluator_has_owner"
CODE_OWNER_CHECK = "ck_evaluators_code_evaluator_has_owner"


def upgrade() -> None:
    op.create_table(
        USER_SETTINGS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("setting_key", sa.Text(), nullable=False),
        sa.Column("config", JSONB, nullable=False),
        sa.Column("api_key_ciphertext", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", "type", "setting_key"),
        sa.CheckConstraint("length(trim(type)) > 0", name="type_nonblank"),
        sa.CheckConstraint("length(trim(setting_key)) > 0", name="key_nonblank"),
        sa.CheckConstraint("type <> 'assistant' OR setting_key = 'default'", name="assistant_default_key"),
        sa.CheckConstraint("api_key_ciphertext IS NULL OR length(api_key_ciphertext) > 0", name="ciphertext_nonempty"),
    )
    op.execute("""
        INSERT INTO user_settings (user_id, type, setting_key, config, api_key_ciphertext, created_at, updated_at)
        SELECT user_id, 'assistant', 'default',
               jsonb_build_object('protocol', protocol, 'base_url', base_url, 'model_name', model_name),
               api_key_ciphertext, created_at, updated_at
        FROM user_assistant_settings
    """)
    op.drop_table("user_assistant_settings")

    # Existing placeholder LLM rows may lack owners. New writes require one.
    op.create_check_constraint(op.f(CUSTOM_OWNER_CHECK), "evaluators",
                               "kind NOT IN ('CODE', 'LLM') OR user_id IS NOT NULL", postgresql_not_valid=True)
    op.drop_constraint(op.f(CODE_OWNER_CHECK), "evaluators", type_="check")

    op.alter_column(LLM_EVALUATORS, "prompt_id", existing_type=sa.Integer(), nullable=True)
    op.alter_column(LLM_EVALUATORS, "output_configs", new_column_name="draft_output_configs",
                    existing_type=JSONB, server_default=sa.text("'[]'"))
    op.add_column(LLM_EVALUATORS, sa.Column("draft_prompt", sa.Text()))
    op.add_column(LLM_EVALUATORS, sa.Column("draft_input_variables", JSONB, nullable=False,
                                           server_default=sa.text("'[]'")))
    op.add_column(LLM_EVALUATORS, sa.Column("draft_model_setting_id", sa.Integer()))
    op.create_foreign_key(None, LLM_EVALUATORS, USER_SETTINGS, ["draft_model_setting_id"], ["id"], ondelete="RESTRICT")
    op.create_index(None, LLM_EVALUATORS, ["draft_model_setting_id"])

    op.create_table(
        LLM_VERSIONS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("evaluator_id", sa.Integer(), sa.ForeignKey(f"{LLM_EVALUATORS}.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("model_setting_id", sa.Integer(), sa.ForeignKey(f"{USER_SETTINGS}.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("input_variables", JSONB, nullable=False),
        sa.Column("output_configs", JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("evaluator_id", "version_number"),
        sa.CheckConstraint("version_number > 0", name="positive_version_number"),
        sa.CheckConstraint("length(trim(prompt)) > 0", name="prompt_nonblank"),
    )
    op.create_index(None, LLM_VERSIONS, ["model_setting_id"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM user_settings WHERE type <> 'assistant')
               OR EXISTS (SELECT 1 FROM llm_evaluator_versions)
               OR EXISTS (SELECT 1 FROM llm_evaluators WHERE prompt_id IS NULL OR draft_prompt IS NOT NULL
                          OR draft_model_setting_id IS NOT NULL OR draft_input_variables <> '[]'::jsonb) THEN
                RAISE EXCEPTION 'Downgrade would discard LLM evaluator or personal settings data';
            END IF;
        END $$
    """)

    op.drop_table(LLM_VERSIONS)
    op.drop_column(LLM_EVALUATORS, "draft_model_setting_id")
    op.drop_column(LLM_EVALUATORS, "draft_input_variables")
    op.drop_column(LLM_EVALUATORS, "draft_prompt")
    op.alter_column(LLM_EVALUATORS, "draft_output_configs", new_column_name="output_configs",
                    existing_type=JSONB, server_default=None)
    op.alter_column(LLM_EVALUATORS, "prompt_id", existing_type=sa.Integer(), nullable=False)

    op.create_check_constraint(op.f(CODE_OWNER_CHECK), "evaluators", "kind <> 'CODE' OR user_id IS NOT NULL")
    op.drop_constraint(op.f(CUSTOM_OWNER_CHECK), "evaluators", type_="check")

    op.create_table(
        "user_assistant_settings",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
                  autoincrement=False),
        sa.Column("protocol", sa.Text(), nullable=False, server_default="openai_chat_completions"),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("api_key_ciphertext", sa.LargeBinary()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("protocol = 'openai_chat_completions'", name="protocol"),
        sa.CheckConstraint("length(trim(base_url)) > 0", name="base_url_nonblank"),
        sa.CheckConstraint("length(trim(model_name)) BETWEEN 1 AND 200", name="model_name_length"),
        sa.CheckConstraint("api_key_ciphertext IS NULL OR length(api_key_ciphertext) > 0", name="ciphertext_nonempty"),
    )
    op.execute("""
        INSERT INTO user_assistant_settings (user_id, protocol, base_url, model_name, api_key_ciphertext, created_at, updated_at)
        SELECT user_id, config->>'protocol', config->>'base_url', config->>'model_name',
               api_key_ciphertext, created_at, updated_at
        FROM user_settings
        WHERE type = 'assistant' AND setting_key = 'default'
    """)
    op.drop_table(USER_SETTINGS)
