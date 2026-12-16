"""Personal settings owned by a user."""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, LargeBinary, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..base import HasId, JSON_VALUE, UTC_TIMESTAMP


class UserSetting(HasId):
    __tablename__ = "user_settings"
    __table_args__ = (
        UniqueConstraint("user_id", "type", "setting_key"),
        CheckConstraint("length(trim(type)) > 0", name="type_nonblank"),
        CheckConstraint("length(trim(setting_key)) > 0", name="key_nonblank"),
        CheckConstraint("type <> 'assistant' OR setting_key = 'default'", name="assistant_default_key"),
        CheckConstraint("api_key_ciphertext IS NULL OR length(api_key_ciphertext) > 0", name="ciphertext_nonempty"),
    )

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[str] = mapped_column(Text)
    setting_key: Mapped[str] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(JSON_VALUE)
    api_key_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(UTC_TIMESTAMP, server_default=func.now(), onupdate=func.now())
