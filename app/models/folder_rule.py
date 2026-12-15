"""Private and shared folders on the Files page (Phase 22).

A ``folder_rules`` row restricts one folder (and everything inside it) to
its owner and the people or groups in ``folder_rule_grants``. A folder with
no row is visible to everyone who can open its location, which is how the
Files page always worked.

Rows are keyed by the location (a NAS root's path, or a USB drive's id from
its marker file, so the rule follows the drive to a new mount folder) and
the folder's path inside it. The web app enforces these rules; Samba, SSH,
backups and remote sync jobs do not.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow_naive

if TYPE_CHECKING:
    from app.models.user import User

LOCATION_NAS = "nas"
LOCATION_REMOVABLE = "removable"


class FolderRule(Base):
    __tablename__ = "folder_rules"
    __table_args__ = (
        UniqueConstraint("location_kind", "location_key", "path", name="uq_folder_rules_path"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    location_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    location_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    # POSIX path inside the location, NFC-normalised, never empty.
    path: Mapped[str] = mapped_column(String(4096), nullable=False)
    # The folder's inode when the rule was written (NAS roots only): lets a
    # folder renamed outside the app (Samba, SSH) keep its rule.
    inode: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # False: the folder is visible to everyone; the row only remembers who
    # made it, so that person can make it private later.
    restricted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="1"
    )
    # NULL once the owner's account is deleted: then only admins can open it.
    owner_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow_naive, server_default=func.now()
    )

    grants: Mapped[list[FolderRuleGrant]] = relationship(
        back_populates="rule", cascade="all, delete-orphan", lazy="selectin"
    )
    owner: Mapped[User | None] = relationship(lazy="selectin")


class FolderRuleGrant(Base):
    __tablename__ = "folder_rule_grants"
    __table_args__ = (
        CheckConstraint("(user_id IS NULL) <> (group_id IS NULL)", name="one_target"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rule_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("folder_rules.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    group_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("groups.id", ondelete="CASCADE"), nullable=True, index=True
    )
    can_edit: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )

    rule: Mapped[FolderRule] = relationship(back_populates="grants")
