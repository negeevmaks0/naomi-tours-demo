from __future__ import annotations

from sqlalchemy import String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Customer(Base):
    """Карточка человека в разделе «Люди»: то, что организатор дописал сам (поверх данных заявок)."""

    __tablename__ = "customers"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)  # people.key_of(заявка)
    name: Mapped[str] = mapped_column(String(100), default="")
    phone: Mapped[str] = mapped_column(String(32), default="")
    email: Mapped[str] = mapped_column(String(120), default="")
    city: Mapped[str] = mapped_column(String(80), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
