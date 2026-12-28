from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy import cast, Date, func
from datetime import date as date_type
from uuid import UUID
from app.db import get_db
from app.models.sale import Sale
from app.models.sale_item import SaleItem
from app.models.product import Product
from app.models.inventory_movement import InventoryMovement
from app.models.payment import Payment
from app.models.customer_credit import CustomerCreditMovement
from app.services.customer_credit import apply_credit_to_sale, lock_customer
from app.schemas.sale import SaleCreate, SaleUpdate, SaleOut, SaleItemOut
from app.security import get_current_user, require_manager

router = APIRouter(prefix="/api/sales", tags=["sales"], dependencies=[Depends(get_current_user)])


@router.post("", response_model=SaleOut, status_code=201)
def create_sale(payload: SaleCreate, db: Session = Depends(get_db)):
    if payload.status == "credit" and payload.customer_id is None:
        raise HTTPException(422, "customer_id es obligatorio para ventas a crédito")

    # 1. Bloquear y validar stock de cada producto ANTES de escribir nada.
    #    SELECT ... FOR UPDATE evita condiciones de carrera si dos ventas
    #    del mismo producto llegan casi al mismo tiempo.
    products_by_id = {}
    for item in payload.items:
        product = (
            db.query(Product)
            .filter(Product.id == item.product_id)
            .with_for_update()
            .first()
        )
        if not product:
            raise HTTPException(404, f"Producto {item.product_id} no encontrado")
        if product.stock < item.quantity:
            raise HTTPException(
                422,
                f"Stock insuficiente para '{product.name}': disponible {product.stock}, solicitado {item.quantity}",
            )
        products_by_id[str(item.product_id)] = product

    # 2. Calcular totales
    total = sum(i.quantity * i.unit_price for i in payload.items)
    cost_total = sum(i.quantity * i.unit_cost for i in payload.items)
    amount_paid = total if payload.status == "paid" else 0

    try:
        # 3. Insertar la venta
        sale_kwargs = dict(
            customer_id=payload.customer_id,
            customer_name=payload.customer_name,
            total=total,
            cost_total=cost_total,
            status=payload.status,
            amount_paid=amount_paid,
            notes=payload.notes,
        )
        if payload.sale_date:
            sale_kwargs["sale_date"] = payload.sale_date
        sale = Sale(**sale_kwargs)
        db.add(sale)
        db.flush()  # asigna sale.id sin cerrar la transacción

        # 4. Insertar items, descontar stock, registrar movimientos
        sale_items = []
        for item in payload.items:
            subtotal = item.quantity * item.unit_price
            sale_item = SaleItem(
                sale_id=sale.id,
                product_id=item.product_id,
                product_name=item.product_name,
                quantity=item.quantity,
                unit_price=item.unit_price,
                unit_cost=item.unit_cost,
                subtotal=subtotal,
            )
            db.add(sale_item)
            sale_items.append(sale_item)

            product = products_by_id[str(item.product_id)]
            product.stock = float(product.stock) - item.quantity

            db.add(InventoryMovement(
                product_id=item.product_id,
                movement_type="sale",
                quantity_change=-item.quantity,
                reference_id=sale.id,
                notes=f"Venta #{sale.id}",
            ))

        # 5. Si el cliente tiene saldo a favor, se descuenta de esta venta fiada.
        apply_credit_to_sale(db, sale)

        db.commit()
        db.refresh(sale)

        # Cargar items y abonos para la respuesta
        sale.items = sale_items
        sale.payments = (
            db.query(Payment)
            .filter(Payment.sale_id == sale.id, Payment.kind == "receivable")
            .order_by(Payment.payment_date.asc(), Payment.created_at.asc())
            .all()
        )
        return sale

    except Exception:
        db.rollback()
        raise


@router.get("", response_model=list[SaleOut])
def list_sales(
    from_: date_type | None = Query(default=None, alias="from"),
    to: date_type | None = Query(default=None),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    query = db.query(Sale)
    if from_:
        query = query.filter(cast(Sale.sale_date, Date) >= from_)
    if to:
        query = query.filter(cast(Sale.sale_date, Date) <= to)
    if status:
        query = query.filter(Sale.status == status)
    sales = query.order_by(Sale.sale_date.desc()).all()

    if sales:
        sale_ids = [s.id for s in sales]
        all_items = db.query(SaleItem).filter(SaleItem.sale_id.in_(sale_ids)).all()
        items_by_sale = {}
        for item in all_items:
            items_by_sale.setdefault(item.sale_id, []).append(item)

        all_payments = (
            db.query(Payment)
            .filter(Payment.sale_id.in_(sale_ids), Payment.kind == "receivable")
            .order_by(Payment.payment_date.asc(), Payment.created_at.asc())
            .all()
        )
        payments_by_sale = {}
        for payment in all_payments:
            payments_by_sale.setdefault(payment.sale_id, []).append(payment)

        for s in sales:
            s.items = items_by_sale.get(s.id, [])
            s.payments = payments_by_sale.get(s.id, [])

    return sales


@router.get("/{sale_id}", response_model=SaleOut)
def get_sale(sale_id: UUID, db: Session = Depends(get_db)):
    sale = db.query(Sale).filter(Sale.id == sale_id).first()
    if not sale:
        raise HTTPException(404, "Venta no encontrada")
    sale.items = db.query(SaleItem).filter(SaleItem.sale_id == sale_id).all()
    sale.payments = (
        db.query(Payment)
        .filter(Payment.sale_id == sale_id, Payment.kind == "receivable")
        .order_by(Payment.payment_date.asc(), Payment.created_at.asc())
        .all()
    )
    return sale


@router.get("/{sale_id}/items", response_model=list[SaleItemOut])
def sale_items(sale_id: UUID, db: Session = Depends(get_db)):
    sale = db.query(Sale).filter(Sale.id == sale_id).first()
    if not sale:
        raise HTTPException(404, "Venta no encontrada")
    return db.query(SaleItem).filter(SaleItem.sale_id == sale_id).all()


@router.put("/{sale_id}", response_model=SaleOut)
def update_sale(sale_id: UUID, payload: SaleUpdate, db: Session = Depends(get_db)):
    if payload.status == "credit" and payload.customer_id is None:
        raise HTTPException(422, "customer_id es obligatorio para ventas a crédito")

    sale = (
        db.query(Sale)
        .filter(Sale.id == sale_id)
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(404, "Venta no encontrada")

    old_items = db.query(SaleItem).filter(SaleItem.sale_id == sale_id).all()

    # Bloquear una sola vez cada producto que sale o entra en la venta,
    # antes de tocar nada, mismo motivo que en create_sale.
    product_ids = {i.product_id for i in old_items if i.product_id} | {i.product_id for i in payload.items}
    products_by_id = {}
    for pid in product_ids:
        products_by_id[str(pid)] = db.query(Product).filter(Product.id == pid).with_for_update().first()

    for item in payload.items:
        if products_by_id.get(str(item.product_id)) is None:
            raise HTTPException(404, f"Producto {item.product_id} no encontrado")

    # Stock disponible = stock actual + lo que esta venta ya había descontado,
    # para poder validar contra la cantidad final sin bloquear por su propio consumo.
    available_by_id: dict[str, float] = {}
    for pid, product in products_by_id.items():
        available_by_id[pid] = float(product.stock)
    for item in old_items:
        if item.product_id:
            pid = str(item.product_id)
            available_by_id[pid] = available_by_id.get(pid, 0) + float(item.quantity)

    for item in payload.items:
        pid = str(item.product_id)
        if item.quantity > available_by_id.get(pid, 0):
            product = products_by_id[pid]
            raise HTTPException(
                422,
                f"Stock insuficiente para '{product.name}': disponible {available_by_id[pid]}, solicitado {item.quantity}",
            )

    new_total = sum(i.quantity * i.unit_price for i in payload.items)
    new_cost_total = sum(i.quantity * i.unit_cost for i in payload.items)

    if payload.status == "credit" and float(sale.amount_paid) > new_total + 0.001:
        raise HTTPException(
            422,
            f"El nuevo total ({new_total}) es menor que lo ya pagado ({sale.amount_paid}). "
            "Ajusta los productos o registra el ajuste correspondiente antes de editar.",
        )

    try:
        # Revertir el stock que había descontado la versión anterior de la venta.
        for item in old_items:
            if item.product_id:
                product = products_by_id.get(str(item.product_id))
                if product:
                    product.stock = float(product.stock) + float(item.quantity)
            db.delete(item)

        db.query(InventoryMovement).filter(
            InventoryMovement.reference_id == sale_id,
            InventoryMovement.movement_type == "sale",
        ).delete()

        new_items = []
        for item in payload.items:
            subtotal = item.quantity * item.unit_price
            sale_item = SaleItem(
                sale_id=sale.id,
                product_id=item.product_id,
                product_name=item.product_name,
                quantity=item.quantity,
                unit_price=item.unit_price,
                unit_cost=item.unit_cost,
                subtotal=subtotal,
            )
            db.add(sale_item)
            new_items.append(sale_item)

            product = products_by_id[str(item.product_id)]
            product.stock = float(product.stock) - item.quantity

            db.add(InventoryMovement(
                product_id=item.product_id,
                movement_type="sale",
                quantity_change=-item.quantity,
                reference_id=sale.id,
                notes=f"Venta #{sale.id} (editada)",
            ))

        sale.customer_id = payload.customer_id
        sale.customer_name = payload.customer_name
        sale.status = payload.status
        sale.notes = payload.notes
        sale.total = new_total
        sale.cost_total = new_cost_total
        sale.amount_paid = new_total if payload.status == "paid" else min(float(sale.amount_paid), new_total)
        if payload.sale_date:
            sale.sale_date = payload.sale_date

        db.commit()
        db.refresh(sale)

        sale.items = new_items
        sale.payments = (
            db.query(Payment)
            .filter(Payment.sale_id == sale_id, Payment.kind == "receivable")
            .order_by(Payment.payment_date.asc(), Payment.created_at.asc())
            .all()
        )
        return sale

    except Exception:
        db.rollback()
        raise


@router.delete("/{sale_id}", status_code=204, dependencies=[Depends(require_manager)])
def delete_sale(sale_id: UUID, db: Session = Depends(get_db)):
    sale = (
        db.query(Sale)
        .filter(Sale.id == sale_id)
        .with_for_update()
        .first()
    )
    if not sale:
        raise HTTPException(404, "Venta no encontrada")

    items = db.query(SaleItem).filter(SaleItem.sale_id == sale_id).all()
    product_ids = {i.product_id for i in items if i.product_id}
    products_by_id = {
        str(pid): db.query(Product).filter(Product.id == pid).with_for_update().first()
        for pid in product_ids
    }

    try:
        for item in items:
            if item.product_id:
                product = products_by_id.get(str(item.product_id))
                if product:
                    product.stock = float(product.stock) + float(item.quantity)

        db.query(InventoryMovement).filter(
            InventoryMovement.reference_id == sale_id,
            InventoryMovement.movement_type == "sale",
        ).delete()

        # El saldo a favor que esta venta había consumido vuelve al cliente.
        credit_used = float(
            db.query(func.coalesce(func.sum(Payment.amount), 0))
            .filter(Payment.sale_id == sale_id, Payment.from_credit.is_(True))
            .scalar()
        )
        if credit_used > 0 and sale.customer_id and lock_customer(db, sale.customer_id):
            db.add(CustomerCreditMovement(
                customer_id=sale.customer_id, amount=credit_used, kind="refund",
                notes="Devuelto por venta eliminada",
            ))

        db.delete(sale)  # cascada elimina los SaleItem y Payment asociados
        db.commit()
    except Exception:
        db.rollback()
        raise
    return None
