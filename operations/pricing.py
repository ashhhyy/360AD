"""Replacement cost pricing. Purchase price, stock value and selling price are distinct.

Only an explicitly verified stock-SKU-to-cost-item association is allowed to update
the quotation cost master. Nothing in this module updates selling rates, quotation
rows, historical stock movements, job allocations, or job expenses.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction

from core.models import CostItem
from .models import Material, PurchasePrice, QuoteCostSync, StockItem, StockPriceLink, ReceiptRequest


RATE = Decimal("0.0001")
MAX_RATE = Decimal("9999999999.9999")
PURCHASABLE = [
    CostItem.Category.MATERIAL, CostItem.Category.LAMINATE, CostItem.Category.BOARD,
    CostItem.Category.INK, CostItem.Category.FINISHING, CostItem.Category.PACKAGING,
    CostItem.Category.OTHER,
]


def compatible(item, cost_item):
    """Only conversions with unambiguous, verified units are supported."""
    if not item.active or item.reusable:
        raise ValidationError("Only an active full supplier purchase size can drive quotation costs.")
    if not cost_item.active or cost_item.category not in PURCHASABLE:
        raise ValidationError("Choose an active material/supply cost item, not labor, equipment, or electricity.")
    if item.material.kind == Material.Kind.BOARD:
        if item.unit != StockItem.Unit.PIECE or not item.width_in or not item.length_in:
            raise ValidationError("Board dimensions must be positive and the stock unit must be pieces.")
        if cost_item.unit not in {CostItem.Unit.SQFT, CostItem.Unit.PIECE}:
            raise ValidationError("A board can link only to a cost per square foot or per whole sheet (piece).")
    elif item.material.kind == Material.Kind.ROLL:
        if item.unit != StockItem.Unit.FEET or not item.width_in:
            raise ValidationError("Roll width and stock unit (linear feet) are required.")
        if cost_item.unit != CostItem.Unit.SQFT:
            raise ValidationError("A roll can link only to a cost per square foot.")
    else:
        # Never guess ink coverage or other unit conversions.
        if cost_item.unit == CostItem.Unit.PIECE and item.unit != StockItem.Unit.PIECE:
            raise ValidationError("The quotation cost is per piece but this stock item is not measured in pieces.")
        if cost_item.unit not in {CostItem.Unit.PIECE, CostItem.Unit.UNIT}:
            raise ValidationError("Supplies can link only when the cost uses the same stock unit (piece or unit). Ink coverage per sq.ft. must remain a separate measured calculation.")


def validate_purchase(item, amount, roll_length_ft):
    if not item.active or item.reusable:
        raise ValidationError("Only active full supplier stock can have a purchase price. Reusable cut pieces keep their inventory value.")
    if amount is None or not amount.is_finite() or amount <= 0:
        raise ValidationError("Enter a positive purchase price.")
    if item.material.kind == Material.Kind.ROLL:
        if not item.width_in or not roll_length_ft or not roll_length_ft.is_finite() or roll_length_ft <= 0:
            raise ValidationError("Enter the full supplier roll length in feet (not the remaining length).")
    elif roll_length_ft is not None:
        raise ValidationError("Roll length applies only to roll media.")
    if item.material.kind == Material.Kind.BOARD and (not item.width_in or not item.length_in):
        raise ValidationError("The sheet's dimensions must be set first.")


def conversion(item, amount, roll_length_ft, cost_item, vat_inclusive):
    validate_purchase(item, amount, roll_length_ft)
    compatible(item, cost_item)
    if vat_inclusive != cost_item.vat_inclusive:
        raise ValidationError("Use the same VAT basis as the quotation cost item. No VAT conversion is inferred.")
    divisor = Decimal("1")
    if cost_item.unit == CostItem.Unit.SQFT:
        if item.material.kind == Material.Kind.BOARD:
            divisor = item.width_in * item.length_in / Decimal("144")
        else:
            divisor = item.width_in / Decimal("12") * roll_length_ft
    try:
        rate = (amount / divisor).quantize(RATE, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ZeroDivisionError):
        raise ValidationError("The calculated unit price is out of range. Verify the dimensions and purchase price.")
    if rate <= 0 or rate > MAX_RATE:
        raise ValidationError("The calculated unit price is out of range. Verify the dimensions and purchase price.")
    return divisor, rate


def unit_rate(item, amount, roll_length_ft):
    """Stock receipt unit equivalent; independent of quotation link."""
    validate_purchase(item, amount, roll_length_ft)
    return amount / roll_length_ft if item.material.kind == Material.Kind.ROLL else amount



def receipt_details(item, amount, roll_length_ft, received_packages):
    """Optional invoice: convert full package count to stock units, not revenue."""
    if received_packages is None:
        return None
    if not received_packages.is_finite() or received_packages <= 0:
        raise ValidationError("Enter a positive number received or leave this field blank.")
    if item.material.kind in {Material.Kind.BOARD,Material.Kind.ROLL} or item.unit == StockItem.Unit.PIECE:
        if received_packages != received_packages.to_integral_value():
            raise ValidationError("Full rolls, sheets and pieces must be whole numbers.")
    stock_quantity=received_packages*(roll_length_ft if item.material.kind==Material.Kind.ROLL else Decimal(1))
    rounded_qty=stock_quantity.quantize(RATE)
    if stock_quantity!=rounded_qty:
        raise ValidationError("The quantity needs more than four decimal places. Check the roll length and number received.")
    stock_quantity=rounded_qty
    reported_total=(received_packages*amount).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    request=ReceiptRequest(item=item,quantity=stock_quantity,reported_total_cost=reported_total,reference="preview")
    request.clean_fields(exclude=["actor"])
    return {"quantity":stock_quantity,"total":reported_total}


def linked_cost(item):
    link = StockPriceLink.objects.filter(item=item).select_related("cost_item").first()
    return link.cost_item if link else None


def review_price(item, *, amount, roll_length_ft, vat_inclusive, supplier, reference):
    validate_purchase(item, amount, roll_length_ft)
    # A positive value must be representable in the purchase record.
    record = PurchasePrice(item=item, amount=amount, roll_length_ft=roll_length_ft, vat_inclusive=vat_inclusive,
                           supplier=supplier, reference=reference)
    record.clean_fields(exclude=["actor", "synced_cost_item", "previous_quote_rate", "new_quote_rate"])
    cost = linked_cost(item)
    divisor, rate = conversion(item, amount, roll_length_ft, cost, vat_inclusive) if cost else (None, None)
    old = item.current_purchase
    new_unit = unit_rate(item, amount, roll_length_ft)
    previous_unit = unit_rate(item, old.amount, old.roll_length_ft) if old else None
    difference = (new_unit - previous_unit) / previous_unit * Decimal(100) if previous_unit else None
    # Compare equivalent stock units even if supplier roll length changed.
    quote_difference=(rate-cost.unit_cost)/cost.unit_cost*Decimal(100) if cost and cost.unit_cost else None
    return {"cost": cost, "divisor": divisor, "rate": rate, "previous": old,
            "unit_rate": new_unit, "previous_unit": previous_unit, "difference": difference,
            "quote_difference":quote_difference}


def sync_rate(cost, purchase, actor):
    _, rate = conversion(purchase.item, purchase.amount, purchase.roll_length_ft, cost, purchase.vat_inclusive)
    previous = cost.unit_cost
    # Synchronize only the replacement cost. Product rates & quote snapshots stay untouched.
    cost.unit_cost = rate
    cost.save(update_fields=["unit_cost", "updated_at"])
    QuoteCostSync.objects.create(purchase=purchase, cost_item=cost, old_rate=previous, new_rate=rate,
                                 rate_unit=cost.unit, actor=actor)
    return previous, rate


@transaction.atomic
def post_price(item_id, actor, *, amount, roll_length_ft, vat_inclusive, supplier, reference,
               expected_purchase, expected_cost, expected_rate, received_packages=None, expected_new_rate=None, expected_unit=None):
    item = StockItem.objects.select_for_update().select_related("material").get(pk=item_id)
    if (item.current_purchase_id or 0) != expected_purchase:
        raise ValidationError("Someone changed this price after your review. Open the item and review the latest figures.")
    link = StockPriceLink.objects.filter(item=item).first()
    if (link.cost_item_id if link else 0) != expected_cost:
        raise ValidationError("The quotation connection changed. Reopen the item and review it again.")
    cost = CostItem.objects.select_for_update().get(pk=link.cost_item_id) if link else None
    if cost and cost.unit_cost != expected_rate:
        raise ValidationError("The quotation cost was changed after your review. Reopen the item and review the new rate.")
    validate_purchase(item, amount, roll_length_ft)
    delivery=receipt_details(item,amount,roll_length_ft,received_packages)
    purchase = PurchasePrice(item=item, amount=amount, roll_length_ft=roll_length_ft, vat_inclusive=vat_inclusive,
                             supplier=supplier, reference=reference, actor=actor, synced_cost_item=cost)
    if cost:
        _, rate = conversion(item, amount, roll_length_ft, cost, vat_inclusive)
        if expected_new_rate is not None and (rate!=expected_new_rate or cost.unit!=expected_unit):
            raise ValidationError("The calculated rate or unit changed since review. Review the updated values before saving.")
        purchase.previous_quote_rate = cost.unit_cost
        purchase.new_quote_rate = rate
    purchase.full_clean()
    purchase.save()
    item.current_purchase = purchase
    item.save(update_fields=["current_purchase"])
    if cost:
        sync_rate(cost, purchase, actor)
    if delivery:
        ReceiptRequest.objects.create(item=item,quantity=delivery["quantity"],reported_total_cost=delivery["total"],
                                      reference=reference,actor=actor)
    return purchase


@transaction.atomic
def connect(item_id, cost_item_id, actor, *, expected_purchase, expected_cost, expected_quote_rate, expected_new_rate=None, expected_unit=None):
    item = StockItem.objects.select_for_update().select_related("material").get(pk=item_id)
    cost = CostItem.objects.select_for_update().get(pk=cost_item_id)
    compatible(item, cost)
    existing = StockPriceLink.objects.filter(item=item).first()
    if (existing.cost_item_id if existing else 0) != expected_cost or (item.current_purchase_id or 0) != expected_purchase or cost.unit_cost != expected_quote_rate:
        raise ValidationError("The price or connection changed after your review. Review again before connecting.")
    if StockPriceLink.objects.filter(cost_item=cost).exclude(item=item).exists():
        raise ValidationError("This quotation cost already has a different stock price source. Disconnect it first.")
    if item.current_purchase_id:
        _, rate=conversion(item, item.current_purchase.amount, item.current_purchase.roll_length_ft, cost, item.current_purchase.vat_inclusive)
        if expected_new_rate is not None and (rate!=expected_new_rate or cost.unit!=expected_unit):
            raise ValidationError("The calculated rate or unit changed after your review.")
    if expected_unit is not None and cost.unit!=expected_unit:
        raise ValidationError("The quotation cost unit changed after your review.")
    if existing:
        existing.cost_item = cost
        existing.connected_by = actor
        existing.save(update_fields=["cost_item","connected_by"])
    else:
        StockPriceLink.objects.create(item=item, cost_item=cost, connected_by=actor)
    if item.current_purchase_id:
        sync_rate(cost, item.current_purchase, actor)


@transaction.atomic
def disconnect(item_id, expected_cost):
    item = StockItem.objects.select_for_update().get(pk=item_id)
    link = StockPriceLink.objects.filter(item=item).first()
    if not link or link.cost_item_id != expected_cost:
        raise ValidationError("The connection changed. Refresh first.")
    link.delete()
