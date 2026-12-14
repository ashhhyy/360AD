from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import Department, Job, JobAllocation, JobEvent, ActualExpense, StockItem, StockMove, Material, CountObservation, ReceiptRequest, ZERO

Q = Decimal("0.0001")
CENT = Decimal("0.01")


def qty(d):
    return d.quantize(Q, rounding=ROUND_HALF_UP)


def money(d):
    return d.quantize(CENT, rounding=ROUND_HALF_UP)


def validate_count(item, number, *, allow_zero=False):
    if number is None or number < 0 or (not allow_zero and not number):
        raise ValidationError("Enter a positive quantity.")
    if item.unit == StockItem.Unit.PIECE and number != number.to_integral_value():
        raise ValidationError("Pieces must be whole numbers.")


def lock_job(job, department):
    if not job:
        return None
    job = Job.objects.select_for_update().get(pk=job.pk)
    if not job.open:
        raise ValidationError("This job is closed. No additional stock or costs may be posted.")
    if department not in Department.values:
        raise ValidationError("Choose the department that actually used the material.")
    return job


def lock_items(ids):
    return {i.pk: i for i in StockItem.objects.select_for_update().filter(pk__in=ids).order_by("pk")}


def log_move(item, kind, quantity, value, actor, note, *, job=None, department="", waste=ZERO, waste_quantity=ZERO, batch=None, original=None):
    quantity = qty(quantity)
    value = qty(value)
    if item.quantity + quantity < 0 or item.value + value < 0:
        raise ValidationError("Not enough stock available.")
    if item.quantity + quantity == 0 and item.value + value != 0:
        raise ValidationError("A zero stock balance must also have zero inventory value.")
    item.quantity += quantity
    item.value += value
    item.save(update_fields=["quantity", "value"])
    return StockMove.objects.create(item=item, kind=kind, quantity=quantity, value=value, actor=actor, note=note,
                                    job=job, department=department, waste_sqft=qty(waste), waste_quantity=qty(waste_quantity), batch=batch or uuid4(), original_issue=original)


def outbound_value(item, number):
    if number > item.quantity:
        raise ValidationError(f"Only {item.quantity:g} {item.get_unit_display()} available.")
    return item.value if number == item.quantity else qty(item.average_cost * number)


@transaction.atomic
def receipt(item, number, total_cost, actor, reference, request=None):
    if request:
        request = ReceiptRequest.objects.select_for_update().get(pk=request.pk)
        if request.posted_move_id:
            raise ValidationError("Receipt has already been posted.")
        item, number, reference = request.item, request.quantity, request.reference
    item = lock_items([item.pk])[item.pk]
    if not item.active:
        raise ValidationError("Inactive stock item.")
    validate_count(item, number)
    if total_cost < 0:
        raise ValidationError("Cost cannot be negative.")
    move = log_move(item, StockMove.Kind.RECEIPT, number, total_cost, actor, reference)
    if request:
        request.posted_move = move
        request.save(update_fields=["posted_move"])
    return move


@transaction.atomic
def issue(item, number, job, department, actor, note, waste_number=ZERO, scrap=False):
    if not scrap and not job:
        raise ValidationError("Select a job when issuing stock.")
    if department not in Department.values:
        raise ValidationError("Select a department.")
    job = lock_job(job, department)
    item = lock_items([item.pk])[item.pk]
    if not item.active:
        raise ValidationError("Inactive stock item.")
    validate_count(item, number)
    if waste_number < 0 or waste_number > number:
        raise ValidationError("Waste cannot be greater than the total quantity issued.")
    validate_count(item, waste_number, allow_zero=True)
    value = outbound_value(item, number)
    return log_move(item, StockMove.Kind.SCRAP if scrap else StockMove.Kind.ISSUE, -number, -value, actor, note,
                    job=job, department=department, waste=item.area(number if scrap else waste_number), waste_quantity=number if scrap else waste_number)


@transaction.atomic
def return_issue(original, number, actor, note):
    # All postings use the job lock first, then the stock lock.
    if original.kind != StockMove.Kind.ISSUE or not original.job_id:
        raise ValidationError("Only issued material can be returned.")
    job = lock_job(original.job, original.department)
    item = lock_items([original.item_id])[original.item_id]
    original = StockMove.objects.select_for_update().get(pk=original.pk)
    validate_count(item, number)
    previous = original.returns.aggregate(n=Sum("quantity"), v=Sum("value"))
    remaining = -original.quantity - (previous["n"] or ZERO)
    remaining_value = -original.value - (previous["v"] or ZERO)
    # Waste recorded at original issue cannot be returned as usable stock.
    wasted_qty = original.waste_quantity
    if number > remaining - qty(wasted_qty):
        raise ValidationError("Return exceeds remaining usable quantity originally issued.")
    value = remaining_value if number == remaining else min(remaining_value, qty(-original.value / -original.quantity * number))
    return log_move(item, StockMove.Kind.RETURN, number, value, actor, note, job=job,
                    department=original.department, original=original)


@transaction.atomic
def cut(source, number, outputs, job, department, used_sqft, actor, note):
    if department not in Department.values:
        raise ValidationError("Choose a department.")
    job = lock_job(job, department)
    if not job and used_sqft:
        raise ValidationError("Choose a job for material actually used in production.")
    if used_sqft < 0:
        raise ValidationError("Used area cannot be negative.")
    ids = [source.pk] + [i.pk for i, n in outputs]
    if len(ids) != len(set(ids)):
        raise ValidationError("Each output must be a different stock SKU from the source and other outputs.")
    items = lock_items(ids)
    source = items[source.pk]
    if source.material.kind != Material.Kind.BOARD or not source.active:
        raise ValidationError("Choose an active sheet or board.")
    validate_count(source, number)
    input_area = source.area(number)
    retained_area = ZERO
    for target, n in outputs:
        target = items[target.pk]
        if target.material_id != source.material_id or not target.active:
            raise ValidationError("Cut pieces must have the same material, grade and thickness.")
        validate_count(target, n)
        if not (target.width_in <= source.width_in and target.length_in <= source.length_in or
                target.width_in <= source.length_in and target.length_in <= source.width_in):
            raise ValidationError("A cut piece cannot be larger than its parent sheet.")
        retained_area += target.area(n)
    if retained_area + used_sqft > input_area:
        raise ValidationError("Reusable area + job-used area exceeds the source sheet area.")
    if not outputs and not used_sqft:
        raise ValidationError("Use the Scrap action for a completely unusable sheet.")
    waste = input_area - retained_area - used_sqft
    full_value = outbound_value(source, number)
    batch = uuid4()
    log_move(source, StockMove.Kind.CUT_IN, -number, -full_value, actor, note, job=job,
             department=department, waste=waste, batch=batch)
    remaining_value = full_value
    for index, (target, n) in enumerate(outputs):
        target = items[target.pk]
        if retained_area == input_area and index == len(outputs) - 1:
            value = remaining_value
        else:
            value = min(remaining_value, qty(full_value * target.area(n) / input_area))
        remaining_value -= value
        log_move(target, StockMove.Kind.CUT_OUT, n, value, actor, note, job=job,
                 department=department, batch=batch)
    return batch


@transaction.atomic
def record_count(item, counted, actor, note):
    item = lock_items([item.pk])[item.pk]
    validate_count(item, counted, allow_zero=True)
    return CountObservation.objects.create(item=item, expected=item.quantity, counted=counted, actor=actor, note=note)


@transaction.atomic
def reconcile_count(observation, actor, *, approve, cost=ZERO):
    observation = CountObservation.objects.select_for_update().get(pk=observation.pk)
    if observation.reviewed_at:
        raise ValidationError("This count was already reviewed.")
    item = lock_items([observation.item_id])[observation.item_id]
    if approve:
        # A count is a point-in-time snapshot; do not reset a balance after later movements.
        if item.quantity != observation.expected or item.moves.filter(created_at__gte=observation.created_at).exists():
            raise ValidationError("Stock moved after this count. Record a fresh count before adjusting.")
        difference = observation.counted - item.quantity
        if difference:
            if difference < 0:
                value = -outbound_value(item, -difference)
            elif item.quantity:
                value = qty(item.average_cost * difference)
            else:
                value = cost
            if value < 0 and difference > 0 or cost < 0:
                raise ValidationError("Invalid adjustment cost.")
            log_move(item, StockMove.Kind.ADJUST, difference, value, actor, f"Count #{observation.pk}: {observation.note}"[:300])
    observation.reviewed_at = timezone.now()
    observation.reviewed_by = actor
    observation.adjusted = approve
    observation.save(update_fields=["reviewed_at", "reviewed_by", "adjusted"])


@transaction.atomic
def change_status(job, status, note, actor, manager, close_confirmed=False, **progress):
    job = Job.objects.select_for_update().get(pk=job.pk)
    if not job.open:
        raise ValidationError("Closed jobs cannot be changed.")
    if status not in Job.Status.values:
        raise ValidationError("Invalid status.")
    if not manager and status not in {Job.Status.WORK, Job.Status.READY}:
        raise ValidationError("Only management can close or cancel jobs.")
    if status == Job.Status.DELIVERED:
        if not close_confirmed:
            raise ValidationError("Confirm all real costs and stock returns are posted before closing.")
        if job.status != Job.Status.READY:
            raise ValidationError("Mark the job QC / ready before delivering it.")
        job.delivered_date = timezone.localdate()
    job.status = status
    job.save(update_fields=["status", "delivered_date"])
    JobEvent.objects.create(job=job, status=status, note=note, actor=actor, **progress)


@transaction.atomic
def add_expense(job, department, kind, description, amount, actor):
    job = lock_job(job, department)
    if amount <= 0:
        raise ValidationError("Amount must be positive.")
    return ActualExpense.objects.create(job=job, department=department, kind=kind, description=description, amount=amount, actor=actor)


@transaction.atomic
def reverse_expense(expense, actor, note):
    job = lock_job(expense.job, expense.department)
    expense = ActualExpense.objects.select_for_update().get(pk=expense.pk)
    if expense.reversal_of_id or hasattr(expense, "reversal"):
        raise ValidationError("This expense cannot be reversed again.")
    return ActualExpense.objects.create(job=job, department=expense.department, kind=expense.kind,
                                        description=f"Reversal #{expense.pk}: {note}"[:220],
                                        amount=-expense.amount, actor=actor, reversal_of=expense)


def job_totals(job):
    result = {d: {"department": label, "sales": ZERO, "estimate": ZERO, "material": ZERO, "expense": ZERO}
              for d, label in Department.choices}
    for a in job.allocations.all():
        result[a.department].update(sales=a.sales, estimate=a.estimate)
    for row in job.stock_moves.values("department").annotate(net=Sum("value")):
        result[row["department"]]["material"] = -row["net"]
    for row in job.expenses.values("department").annotate(net=Sum("amount")):
        result[row["department"]]["expense"] = row["net"]
    for row in result.values():
        row["actual"] = money(row["material"] + row["expense"])
        row["profit"] = row["sales"] - row["actual"]
        row["variance"] = row["actual"] - row["estimate"]
    return result
