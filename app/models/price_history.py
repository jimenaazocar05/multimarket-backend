from sqlalchemy import Column, String, Numeric, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func
import uuid
from app.db import Base


class PriceHistory(Base):
    """Costo/precio vigente de un producto durante un rango de tiempo.

    Cada fila cubre [effective_from, effective_to). `effective_to` nulo
    significa que es el precio actualmente vigente. Al actualizar un
    producto se cierra la fila abierta y se abre una nueva.
    """

    __tablename__ = "price_history"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id = Column(UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False)
    product_name = Column(String, nullable=False)
    cost = Column(Numeric(12, 2), nullable=False)
    price = Column(Numeric(12, 2), nullable=False)
    effective_from = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    effective_to = Column(DateTime(timezone=True), nullable=True)
