from __future__ import annotations

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.product import Product


class CatalogAttribute(Base):
    __tablename__ = "catalog_attributes"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_catalog_attributes_slug"),
        Index("uq_catalog_attributes_name_lower", text("lower(name)"), unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_filterable: Mapped[bool] = mapped_column(default=True, nullable=False, server_default=text("true"))

    values: Mapped[list[CatalogAttributeValue]] = relationship(
        back_populates="attribute",
        cascade="all, delete-orphan",
        order_by="CatalogAttributeValue.name",
    )


class CatalogAttributeValue(Base):
    __tablename__ = "catalog_attribute_values"
    __table_args__ = (
        UniqueConstraint(
            "attribute_id",
            "slug",
            name="uq_catalog_attribute_values_attribute_slug",
        ),
        Index(
            "uq_catalog_attribute_values_attribute_name_lower",
            "attribute_id",
            text("lower(name)"),
            unique=True,
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    attribute_id: Mapped[int] = mapped_column(
        ForeignKey("catalog_attributes.id", ondelete="RESTRICT"),
        nullable=False,
    )
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    attribute: Mapped[CatalogAttribute] = relationship("CatalogAttribute", back_populates="values")
    product_assignments: Mapped[list[ProductCatalogAttributeValue]] = relationship(
        "ProductCatalogAttributeValue",
        back_populates="value",
        passive_deletes=True,
    )


class ProductCatalogAttributeValue(Base):
    __tablename__ = "product_catalog_attribute_values"
    __table_args__ = (
        Index("ix_product_catalog_attribute_values_value_product", "value_id", "product_id"),
        Index(
            "ix_product_catalog_attribute_values_aliases_gin",
            "aliases",
            postgresql_using="gin",
        ),
        CheckConstraint(
            "source IN ('manual', 'import', 'legacy')",
            name="product_catalog_attribute_values_source_valid",
        ),
    )

    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"),
        primary_key=True,
    )
    value_id: Mapped[int] = mapped_column(
        ForeignKey("catalog_attribute_values.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text),
        default=list,
        nullable=False,
        server_default=text("ARRAY[]::text[]"),
    )
    source: Mapped[str] = mapped_column(
        String(16),
        default="manual",
        nullable=False,
        server_default=text("'manual'"),
    )

    product: Mapped[Product] = relationship("Product", back_populates="catalog_attribute_values")
    value: Mapped[CatalogAttributeValue] = relationship(
        "CatalogAttributeValue",
        back_populates="product_assignments",
    )
