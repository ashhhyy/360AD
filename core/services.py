from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction

from .models import CostItem, Product, ProductCostComponent, QuotationCostSnapshot, QuotationItem


MONEY = Decimal("0.01")


def money(value):
    return Decimal(value).quantize(MONEY, rounding=ROUND_HALF_UP)


def calculate_quick_item(
    product,
    *,
    customer_type,
    width=Decimal("0"),
    height=Decimal("0"),
    unit="FT",
    quantity=Decimal("1"),
    other_charges=Decimal("0"),
    discount=Decimal("0"),
    selling_price_override=None,
    extra_cost=Decimal("0"),
    include_cutter_plotter=False,
):
    """Calculate a quotation line without creating any database record."""
    if product.pricing_type == Product.PricingType.AREA:
        area_per_piece = QuotationItem.area_in_square_feet(width, height, unit)
        pricing_quantity = area_per_piece * quantity
    else:
        area_per_piece = Decimal("0")
        pricing_quantity = quantity

    breakdown = []
    production_subtotal = Decimal("0")
    components = list(product.cost_components.select_related("cost_item").all())
    if include_cutter_plotter and not any(c.cost_item.is_cutter_plotter for c in components):
        raise ValueError("This product has no configured cutter plotter cost. Untick the box or add its cutter plotter recipe in Sellable Products.")
    for component in components:
        if component.cost_item.is_cutter_plotter and not include_cutter_plotter:
            continue
        if component.basis == ProductCostComponent.Basis.AREA:
            computed_quantity = area_per_piece * quantity
            basis_label = "Area × quantity"
        elif component.basis == ProductCostComponent.Basis.PIECE:
            computed_quantity = quantity
            basis_label = "Quantity"
        else:
            computed_quantity = Decimal("1")
            basis_label = "Fixed per job"

        total = money(component.cost_item.unit_cost * component.usage_quantity * computed_quantity)
        production_subtotal += total
        breakdown.append(
            {
                "name": component.cost_item.name,
                "basis": basis_label,
                "consumed": component.usage_quantity * computed_quantity,
                "unit": component.cost_item.consumption_unit,
                "total": total,
            }
        )

    buffer_amount = money(production_subtotal * product.buffer_percent / Decimal("100"))
    if buffer_amount:
        breakdown.append(
            {
                "name": f"Production buffer ({product.buffer_percent}%)",
                "basis": "Percentage of itemized costs",
                "consumed": Decimal("0"),
                "unit": "cost only",
                "total": buffer_amount,
            }
        )
    if extra_cost:
        breakdown.append(
            {
                "name": "Extra production cost",
                "basis": "Quick estimate adjustment",
                "consumed": Decimal("0"),
                "unit": "cost only",
                "total": money(extra_cost),
            }
        )

    total_cost = money(production_subtotal + buffer_amount + extra_cost)
    selling_rate = product.tie_up_rate if customer_type == "TIE_UP" else product.walk_in_rate
    if selling_price_override is not None:
        selling_total = max(money(selling_price_override), Decimal("0"))
    else:
        calculated_selling = money(pricing_quantity * selling_rate + other_charges - discount)
        selling_total = max(money(product.minimum_price), calculated_selling, Decimal("0"))
    gross_profit = money(selling_total - total_cost)
    gp_margin = gross_profit / selling_total * Decimal("100") if selling_total else Decimal("0")

    return {
        "product": product,
        "area_per_piece": area_per_piece,
        "pricing_quantity": pricing_quantity,
        "selling_rate": selling_rate,
        "cost_total": total_cost,
        "selling_total": selling_total,
        "gross_profit": gross_profit,
        "gp_margin": gp_margin,
        "breakdown": breakdown,
    }


def capture_saved_costs(item):
    """Capture the exact recipe and rates already saved on an existing quote line.

    Extra rows were historically numbered by the order of extra cost records. Capture
    that association BEFORE the user adds, edits, or deletes an extra.
    A legacy minimum can be inferred only if it actually bound the saved total;
    otherwise use zero rather than silently applying today's new minimum.
    """
    rows=list(item.cost_breakdown.all())
    if not rows:
        return None
    base=[r for r in rows if not r.basis.startswith("Job-specific:") and r.basis!="Percentage of itemized costs"]
    buffer=next((r.unit_cost for r in rows if r.basis=="Percentage of itemized costs"),Decimal("0"))
    by_sequence={r.sequence:r for r in rows if r.basis.startswith("Job-specific:")}
    extras={}
    for idx, extra in enumerate(item.extra_costs.all(),start=1):
        row=by_sequence.get(900+idx)
        if row:
            extras[extra.pk]=(extra.cost_item_id,row)
    minimum=item.minimum_price_snapshot
    if minimum is None:
        raw=money(item.pricing_quantity*item.selling_rate+item.other_charges-item.discount)
        minimum=item.selling_total if item.selling_price_override is None and item.selling_total>max(raw,Decimal("0")) else Decimal("0")
    return {"base":base,"extras":extras,"buffer":buffer,"minimum":minimum}


def _basis_quantity(item,basis,extra=False):
    if basis==ProductCostComponent.Basis.AREA or basis in ("Area × quantity","Job-specific: area × quantity"):
        return item.area_per_piece*item.quantity,"Job-specific: area × quantity" if extra else "Area × quantity"
    if basis==ProductCostComponent.Basis.PIECE or basis in ("Quantity","Job-specific: quantity"):
        return item.quantity,"Job-specific: quantity" if extra else "Quantity"
    return Decimal("1"),"Job-specific: fixed usage" if extra else "Fixed per job"


@transaction.atomic
def recalculate_quotation_item(item, *, saved=None, minimum_override=None):
    """New item: today's master rates. Existing item: opt into preserved snapshot rates.

    Purchase price changes never call this function. Existing-quote edits pass saved
    costs unless the admin deliberately changes the product or requests current costs.
    """
    snapshots=[]
    subtotal=Decimal("0")
    saved_has_cutter = saved is not None and any(row.is_cutter_plotter for row in saved["base"])
    if saved is None:
        components = list(item.product.cost_components.all())
    elif item.include_cutter_plotter and not saved_has_cutter:
        # Explicit opt-in on an existing quote: use today's cutter cost only,
        # retaining all unrelated historical recipe rates.
        components = list(item.product.cost_components.filter(cost_item__is_cutter_plotter=True))
    else:
        components = []
    extras=list(item.extra_costs.all())
    # Read all needed current material rates in one query, avoiding mixed values
    # for the same material in product recipe and job-specific extras.
    cost_ids={c.cost_item_id for c in components}|{e.cost_item_id for e in extras}
    costs=CostItem.objects.in_bulk(cost_ids)
    def make_row(name,category,basis,unit_label,unit_cost,usage,computed,sequence,is_cutter_plotter=False):
        nonlocal subtotal
        total=money(unit_cost*usage*computed)
        subtotal+=total
        snapshots.append(QuotationCostSnapshot(quotation_item=item,name=name,category=category,basis=basis,
                unit_label=unit_label,unit_cost=unit_cost,usage_quantity=usage,computed_quantity=computed,total_cost=total,sequence=sequence,is_cutter_plotter=is_cutter_plotter))

    if saved is not None:
        for row in saved["base"]:
            if row.is_cutter_plotter and not item.include_cutter_plotter:
                continue
            computed,basis=_basis_quantity(item,row.basis)
            make_row(row.name,row.category,basis,row.unit_label,row.unit_cost,row.usage_quantity,computed,row.sequence,is_cutter_plotter=row.is_cutter_plotter)

    for component in components:
        cost=costs[component.cost_item_id]
        if cost.is_cutter_plotter and not item.include_cutter_plotter:
            continue
        # When preserving saved rates, only a newly selected cutter may be added.
        if saved is not None and not cost.is_cutter_plotter:
            continue
        computed,basis=_basis_quantity(item,component.basis)
        make_row(cost.name,cost.get_category_display(),basis,cost.consumption_unit,cost.unit_cost,component.usage_quantity,computed,component.sequence,is_cutter_plotter=cost.is_cutter_plotter)
    for index,extra in enumerate(extras,start=1):
        cost=costs[extra.cost_item_id]
        computed,basis=_basis_quantity(item,extra.basis,extra=True)
        old=saved["extras"].get(extra.pk) if saved is not None else None
        if old and old[0]==extra.cost_item_id:
            row=old[1]
            make_row(row.name,row.category,basis,row.unit_label,row.unit_cost,extra.usage_quantity,computed,900+index)
        else:
            make_row(cost.name,cost.get_category_display(),basis,cost.consumption_unit,cost.unit_cost,extra.usage_quantity,computed,900+index)

    buffer_percent=saved["buffer"] if saved is not None else item.product.buffer_percent
    minimum=minimum_override if minimum_override is not None else (saved["minimum"] if saved is not None else item.product.minimum_price)
    buffer_amount=money(subtotal*buffer_percent/Decimal("100"))
    if buffer_amount:
        snapshots.append(QuotationCostSnapshot(quotation_item=item,name=f"Production buffer ({buffer_percent}%)",
                category="Buffer / Overhead",basis="Percentage of itemized costs",unit_label="cost only",unit_cost=buffer_percent,
                usage_quantity=Decimal("1"),computed_quantity=subtotal,total_cost=buffer_amount,sequence=999))
    total_cost=money(subtotal+buffer_amount)
    if item.selling_price_override is not None:
        selling_total=max(money(item.selling_price_override),Decimal("0.00"))
    else:
        calculated_selling=money(item.pricing_quantity*item.selling_rate+item.other_charges-item.discount)
        selling_total=max(money(minimum),calculated_selling,Decimal("0.00"))

    item.cost_breakdown.all().delete()
    QuotationCostSnapshot.objects.bulk_create(snapshots)
    type(item).objects.filter(pk=item.pk).update(cost_total=total_cost,selling_total=selling_total,minimum_price_snapshot=minimum)
    item.cost_total=total_cost
    item.selling_total=selling_total
    item.minimum_price_snapshot=minimum
    return item
