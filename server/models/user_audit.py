"""Append-only audit log model for user-management actions."""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, func
from sqlalchemy.dialects.postgresql import JSONB
from server.database.db import Base


class UserManagementAuditLog(Base):
    __tablename__ = "user_management_audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_email = Column(String(120), nullable=True)
    actor_role = Column(String(20), nullable=True)
    target_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    target_email = Column(String(120), nullable=True)
    action = Column(String(50), nullable=False)
    old_values = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    new_values = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
