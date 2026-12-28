from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import asc
from sqlalchemy.sql import func
from uuid import UUID
from app.db import get_db
from app.models.product import Product
from app.models.inventory_movement import InventoryMovement
from app.models.price_history import PriceHistory
from app.schemas.product import ProductCreate, ProductUpdate, ProductOut
from app.schemas.inventory import PriceHistoryOut
from app.security import get_current_user, require_admin, require_manager

router = APIRouter(prefix="/api/products", tags=["products"], dependencies=[Depends(get_current_user)])


@router.get("", response_model=list[ProductOut])
def list_products(
    active: bool | None = Query(default=None),
    db: Session = Depends(get_db),
):
    query = db.query(Product)
    if active is not None:
        query = query.filter(Product.active == active)
    return query.order_by(asc(Product.name)).all()


@router.get("/{product_id}", response_model=ProductOut)
def get_product(product_id: UUID, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(404, "Producto no encontrado")
    return product


@router.post("", response_model=ProductOut, status_code=201, dependencies=[Depends(require_manager)])
def create_product(payload: ProductCreate, db: Session = Depends(get_db)):
    try:
        product = Product(**payload.model_dump())
        db.add(product)
        db.flush()  # asigna product.id sin cerrar la transacción

        db.add(PriceHistory(
            product_id=product.id,
            product_name=product.name,
            cost=product.cost,
            price=product.price,
        ))

        if payload.stock > 0:
            db.add(InventoryMovement(
                product_id=product.id,
                movement_type="initial",
                quantity_change=payload.stock,
                reference_id=None,
                notes="Stock inicial al crear el producto",
            ))

        db.commit()
        db.refresh(product)
        return product
    except Exception:
        db.rollback()
        raise


@router.put("/{product_id}", response_model=ProductOut, dependencies=[Depends(require_manager)])
def update_product(product_id: UUID, payload: ProductUpdate, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(404, "Producto no encontrado")

    price_changed = (
        float(payload.cost) != float(product.cost) or float(payload.price) != float(product.price)
    )

    for field, value in payload.model_dump().items():
        setattr(product, field, value)

    if price_changed:
        now = func.now()
        # Cierra la fila vigente (la que aún no tiene effective_to) para que
        # quede registrado hasta cuándo rigió el costo/precio anterior.
        (
            db.query(PriceHistory)
            .filter(PriceHistory.product_id == product.id, PriceHistory.effective_to.is_(None))
            .update({"effective_to": now})
        )
        db.add(PriceHistory(
            product_id=product.id,
            product_name=product.name,
            cost=product.cost,
            price=product.price,
            effective_from=now,
        ))

    db.commit()
    db.refresh(product)
    return product


@router.delete("/{product_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_product(product_id: UUID, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(404, "Producto no encontrado")
    db.delete(product)
    db.commit()


@router.get("/{product_id}/price-history", response_model=list[PriceHistoryOut], dependencies=[Depends(require_manager)])
def list_price_history(product_id: UUID, db: Session = Depends(get_db)):
    return (
        db.query(PriceHistory)
        .filter(PriceHistory.product_id == product_id)
        .order_by(PriceHistory.effective_from.desc())
        .all()
    )
