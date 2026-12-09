from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, Integer, JSON, String, UniqueConstraint, Index
from sqlalchemy.orm import relationship

from src.db import Base
from src.monthly_menu_identity import canonical_identity_index


class WeeklyMenu(Base):
    __tablename__ = "weekly_menus"

    id = Column(String, primary_key=True)
    week_start = Column(Date, nullable=True)
    filename = Column(String, nullable=True)
    items = relationship("MenuItem", back_populates="menu", cascade="all, delete-orphan")


class MenuItem(Base):
    __tablename__ = "menu_items"

    id = Column(String, primary_key=True)
    weekly_menu_id = Column(String, ForeignKey("weekly_menus.id"), nullable=False)
    name = Column(String, nullable=False)
    unit_type = Column(String, nullable=True)
    qty_per_serving = Column(Float, nullable=True)
    temp_type = Column(String, nullable=True)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)
    facility_override = Column(String, nullable=True)

    menu = relationship("WeeklyMenu", back_populates="items")


class MenuMaster(Base):
    __tablename__ = "menu_masters"
    __table_args__ = (
        Index("ix_menu_masters_name_id", "name", "id"),
    )

    id = Column(String, primary_key=True)
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": revision}
    name = Column(String, nullable=False)
    normalized_name = Column(String, nullable=False, index=True, unique=True)
    unit_type = Column(String, nullable=True)
    qty_per_serving = Column(Float, nullable=True)
    bag_max_qty = Column(Float, nullable=True)
    bag_max_unit = Column(String, nullable=True)
    temp_type = Column(String, nullable=True)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)
    condiments = Column(JSON, nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    overrides = relationship(
        "MenuFacilityOverride",
        back_populates="menu",
        cascade="all, delete-orphan",
    )


class MenuFacilityOverride(Base):
    __tablename__ = "menu_facility_overrides"
    __table_args__ = (UniqueConstraint("menu_master_id", "facility_id", name="uq_menu_facility_override_scope"),)

    id = Column(String, primary_key=True)
    menu_master_id = Column(String, ForeignKey("menu_masters.id"), nullable=False)
    facility_id = Column(String, nullable=False)
    unit_type = Column(String, nullable=True)
    qty_per_serving = Column(Float, nullable=True)
    bag_max_qty = Column(Float, nullable=True)
    bag_max_unit = Column(String, nullable=True)
    temp_type = Column(String, nullable=True)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)

    menu = relationship("MenuMaster", back_populates="overrides")


class MonthlyMenu(Base):
    __tablename__ = "monthly_menus"

    id = Column(String, primary_key=True)
    month_start = Column(Date, nullable=True)
    filename = Column(String, nullable=True)
    items = relationship("MonthlyMenuItem", back_populates="menu", cascade="all, delete-orphan")
    entries = relationship(
        "MonthlyMenuEntry",
        back_populates="menu",
        cascade="all, delete-orphan",
    )


class MonthlyMenuItem(Base):
    __tablename__ = "monthly_menu_items"
    __table_args__ = (
        canonical_identity_index(),
    )

    id = Column(String, primary_key=True)
    monthly_menu_id = Column(String, ForeignKey("monthly_menus.id"), nullable=False)
    menu_master_id = Column(String, ForeignKey("menu_masters.id"), nullable=True)
    name = Column(String, nullable=False)
    unit_type = Column(String, nullable=True)
    qty_per_serving = Column(Float, nullable=True)
    temp_type = Column(String, nullable=True)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)
    diet_type = Column(String, nullable=True)
    facility_override = Column(String, nullable=True)
    master_resolution_mode = Column(String, nullable=True)
    bag_max_qty = Column(Float, nullable=True)
    bag_max_unit = Column(String, nullable=True)

    menu = relationship("MonthlyMenu", back_populates="items")


class MonthlyMenuEntry(Base):
    __tablename__ = "monthly_menu_entries"

    id = Column(String, primary_key=True)
    monthly_menu_id = Column(String, ForeignKey("monthly_menus.id"), nullable=False)
    menu_date = Column(Date, nullable=False)
    daypart = Column(String, nullable=False)
    name = Column(String, nullable=False)
    category = Column(String, nullable=True)
    diet_type = Column(String, nullable=True)
    slot_index = Column(Integer, nullable=True)
    facility_override = Column(String, nullable=True)

    menu = relationship("MonthlyMenu", back_populates="entries")


class MenuRule(Base):
    __tablename__ = "menu_rules"

    id = Column(String, primary_key=True)
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": revision}
    rule_type = Column(String, nullable=False)
    match_type = Column(String, nullable=True)
    menu_pattern = Column(String, nullable=True)
    facility_id = Column(String, nullable=True)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)
    diet_type = Column(String, nullable=True)
    unit_type = Column(String, nullable=True)
    qty_per_serving = Column(Float, nullable=True)
    priority = Column(Integer, nullable=True)
    deleted_at = Column(DateTime, nullable=True)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class BaseMenuCycleItem(Base):
    __tablename__ = "base_menu_cycle_items"

    id = Column(String, primary_key=True)
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": revision}
    cycle_day = Column(Integer, nullable=False)
    daypart = Column(String, nullable=True)
    category = Column(String, nullable=True)
    name = Column(String, nullable=False)
    diet_type = Column(String, nullable=True)
    slot_index = Column(Integer, nullable=True)


class MenuEditRevision(Base):
    """Explicit, narrow CAS authority for editor list generations."""

    __tablename__ = "menu_edit_revisions"

    scope = Column(String, primary_key=True)
    revision = Column(Integer, nullable=False, default=1, server_default="1")


class MonthlyMenuImport(Base):
    __tablename__ = "monthly_menu_imports"

    id = Column(String, primary_key=True)
    month_id = Column(String, nullable=False, index=True)
    revision = Column(Integer, nullable=False, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": revision}
    state = Column(String, nullable=False)
    source_json = Column(JSON, nullable=False)
    review_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class MenuEditorRevisionColumnOwnership(Base):
    """Formal 0030 ownership record for revision columns."""

    __tablename__ = "menu_editor_revision_column_ownership"
    __table_args__ = (
        CheckConstraint(
            "ownership IN ('0030', 'preexisting')",
            name="ck_menu_editor_revision_column_ownership_value",
        ),
    )

    table_name = Column(String, primary_key=True)
    column_name = Column(String, primary_key=True)
    ownership = Column(String, nullable=False)
