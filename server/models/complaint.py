from sqlalchemy import Column, Integer, String, Float, Text, ForeignKey, DateTime
from sqlalchemy.sql import func
from server.database.db import Base

class Complaint(Base):
    __tablename__ = "complaints"

    id = Column(Integer, primary_key=True, index=True)
    tracking_number = Column(String(30), unique=True, index=True, nullable=False)
    tracking_secret = Column(String(64), nullable=True, index=True)
    citizen_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    whatsapp_citizen_id = Column(
        Integer,
        ForeignKey("whatsapp_citizens.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    ward = Column(String(50), nullable=False)
    location_address = Column(String(255), nullable=False)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    waste_type = Column(String(50), nullable=False) # Mixed Waste, Plastic Waste, Garbage Overflow, E-Waste
    description = Column(Text, nullable=True)
    image_url = Column(String(255), nullable=True)
    image_sha256 = Column(String(64), nullable=True, index=True)
    image_phash = Column(String(32), nullable=True, index=True)
    duplicate_of_complaint_id = Column(
        Integer,
        ForeignKey("complaints.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    duplicate_match_type = Column(String(20), nullable=True)
    duplicate_review_status = Column(String(20), nullable=True)
    ai_status = Column(String(20), nullable=True)
    ai_confidence = Column(Float, nullable=True)
    status = Column(String(20), default="Pending") # Pending, In Progress, Resolved / Completed
    assigned_driver_name = Column(String(100), nullable=True)
    assigned_driver_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now(), server_default=func.now())
