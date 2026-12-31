"""Citizen-submitted public events received through WhatsApp."""
from sqlalchemy import Column, Date, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text

from server.database.db import Base


class EventReport(Base):
    __tablename__ = "event_reports"
    __table_args__ = (
        UniqueConstraint("reference_id", name="uq_event_reports_reference_id"),
        UniqueConstraint("source_message_id", name="uq_event_reports_source_message_id"),
        Index(
            "uq_event_reports_location_request_message_id",
            "location_request_message_id",
            unique=True,
            postgresql_where=text("location_request_message_id IS NOT NULL AND location_request_message_id <> ''"),
            sqlite_where=text("location_request_message_id IS NOT NULL AND location_request_message_id != ''"),
        ),
        Index(
            "uq_event_reports_location_message_id",
            "location_message_id",
            unique=True,
            postgresql_where=text("location_message_id IS NOT NULL AND location_message_id <> ''"),
            sqlite_where=text("location_message_id IS NOT NULL AND location_message_id != ''"),
        ),
    )

    id = Column(Integer, primary_key=True)
    reference_id = Column(String(32), nullable=False, index=True)
    source_message_id = Column(String(100), nullable=True)
    citizen_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    whatsapp_citizen_id = Column(Integer, ForeignKey("whatsapp_citizens.id", ondelete="RESTRICT"), nullable=False, index=True)
    category = Column(String(80), nullable=False)
    event_date = Column(Date, nullable=False)
    event_time = Column(String(8), nullable=False)
    end_time = Column(String(8), nullable=True)
    cleaning_required = Column(String(40), nullable=True)
    location_address = Column(String(512), nullable=False)
    location_name = Column(String(255), nullable=True)
    maps_url = Column(String(512), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    location_request_message_id = Column(String(128), nullable=True)
    location_message_id = Column(String(128), nullable=True)
    location_received_at = Column(DateTime(timezone=True), nullable=True)
    location_expires_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(20), nullable=False, default="submitted", server_default="submitted", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
