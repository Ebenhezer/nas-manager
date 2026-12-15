"""Protected folders in the public share (Phase 19).

A protected folder is a top-level folder of the public share that opens
only with an access code. ``protected_folders`` holds one row per folder
name: the Argon2 hash of its code, its quota ledger, who made it and the
failed-attempt lockout. Rows are matched by name against whatever folder
the share uses now, so moving the share never exposes a folder: a folder
of the same name at the new place is protected too (fail closed).

``protected_folder_grants`` records which folders a visitor has unlocked.
The visitor's browser holds one random token in an HttpOnly cookie; only
its SHA-256 digest is stored, one row per unlocked folder.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, utcnow_naive


class ProtectedFolder(Base):
    __tablename__ = "protected_folders"

    # Short random public id used in URLs (never the folder name).
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    quota_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    used_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )
    # NULL when a visitor (no account) created it; visitor folders expire
    # after NAS_PUBLIC_PROTECTED_IDLE_DAYS without use, staff folders never.
    created_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_visitor: Mapped[bool] = mapped_column(
        nullable=False, default=False, server_default="0"
    )
    created_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )
    last_access_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )
    code_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )
    failed_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    first_failure_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProtectedFolderGrant(Base):
    __tablename__ = "protected_folder_grants"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    folder_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("protected_folders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
