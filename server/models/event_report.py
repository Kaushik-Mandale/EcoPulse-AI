"""Citizen-submitted public events received through WhatsApp."""
from sqlalchemy import Column, Date, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint, func
from server.database.db import Base


class EventReport(Base):
    __tablename__ = "event_reports"
    __table_args__ = (
        UniqueConstraint("reference_id", name="uq_event_reports_reference_id"),
        UniqueConstraint("source_message_id", name="uq_event_reports_source_message_id"),
    )

    id = Column(Integer, primary_key=True)
    reference_id = Column(String(32), nullable=False, index=True)
    source_message_id = Column(String(100), nullable=True)
    citizen_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    whatsapp_citizen_id = Column(Integer, ForeignKey("whatsapp_citizens.id", ondelete="RESTRICT"), nullable=False, index=True)
    category = Column(String(80), nullable=False)
    event_date = Column(Date, nullable=False)
    event_time = Column(String(8), nullable=False)
    event_start_time = Column(String(16), nullable=True)
    event_end_time = Column(String(16), nullable=True)
    cleaning_required = Column(String(40), nullable=True)
    location_address = Column(String(512), nullable=False)
    maps_link = Column(String(512), nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    status = Column(String(20), nullable=False, default="submitted", server_default="submitted")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


def check_event_reports_schema(engine) -> bool:
    """
    Read-only validation checking whether migration 007_whatsapp_event_reports.sql
    has been applied. Does NOT execute ALTER TABLE or CREATE INDEX at runtime.
    Logs a clear schema compatibility error if required table/columns are missing.
    """
    from sqlalchemy import inspect
    import logging
    log = logging.getLogger(__name__)
    try:
        insp = inspect(engine)
        if "event_reports" not in insp.get_table_names():
            log.warning(
                "[SCHEMA COMPATIBILITY] Table 'event_reports' not found. "
                "Authoritative migration required: execute migrations/007_whatsapp_event_reports.sql."
            )
            return False
        cols = {col["name"] for col in insp.get_columns("event_reports")}
        required = {
            "id", "reference_id", "source_message_id", "citizen_id",
            "whatsapp_citizen_id", "category", "event_date", "event_time",
            "location_address", "latitude", "longitude", "status", "created_at"
        }
        missing = required - cols
        if missing:
            log.error(
                "[SCHEMA COMPATIBILITY ERROR] Table 'event_reports' missing columns: %s. "
                "Authoritative migration required: execute migrations/007_whatsapp_event_reports.sql.",
                sorted(missing)
            )
            return False
        optional_flow_cols = {"event_start_time", "event_end_time", "cleaning_required", "maps_link"}
        missing_flow = optional_flow_cols - cols
        if missing_flow:
            log.warning(
                "[SCHEMA COMPATIBILITY] Table 'event_reports' missing Flow columns: %s. "
                "Execute migrations/008_whatsapp_flow_event_fields.sql and migrations/009_event_report_maps_link.sql before enabling Flow persistence.",
                sorted(missing_flow),
            )
        return True
    except Exception as e:
        log.warning("[SCHEMA] Error inspecting event_reports schema: %s", e)
        return False
