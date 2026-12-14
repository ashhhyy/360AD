from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.auth.views import LoginView
from django.core.exceptions import ValidationError
from django.db import transaction, IntegrityError
from django.db.models import F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from openpyxl import Workbook

from core.models import Quotation
from . import forms, services, opening
from .access import allowed, can_operations, can_inventory, can_production, is_manager, INVENTORY, PRODUCTION
from .models import Department, Job, JobAllocation, JobEvent, ActualExpense, Material, StockItem, StockMove, CountObservation, ReceiptRequest, ZERO


class RoleLoginView(LoginView):
    def get_default_redirect_url(self):
        if not is_manager(self.request.user) and can_operations(self.request.user):
            from django.urls import reverse
            return reverse("ops_home")
        return super().get_default_redirect_url()


def _form(request, form, title, action, redirect_name, *, hint="", redirect_args=(), extra=None):
    if request.method == "POST" and form.is_valid():
        try:
            action(form)
        except ValidationError as exc:
            form.add_error(None, exc)
        except IntegrityError:
            form.add_error(None, "A conflicting record already exists. Refresh and check before trying again.")
        else:
            messages.success(request, "Saved successfully.")
            return redirect(redirect_name, *redirect_args)
    return render(request, "operations/form.html", {"form": form, "title": title, "hint": hint, **(extra or {})})


def _range(request):
    today = timezone.localdate()
    start = today.replace(day=1)
    end = today
    try:
        start = date.fromisoformat(request.GET.get("start", start.isoformat()))
        end = date.fromisoformat(request.GET.get("end", end.isoformat()))
        if start > end:
            raise ValueError
    except ValueError:
        start, end = today.replace(day=1), today
    return start, end


def _report(start, end):
    rows = {d: {"department": label, "sales": ZERO, "estimate": ZERO, "actual": ZERO, "profit": ZERO,
                "variance": ZERO, "wip": ZERO, "open_sales": ZERO, "cancelled": ZERO, "stock_loss": ZERO}
            for d, label in Department.choices}
    jobs = Job.objects.filter(Q(status__in=[Job.Status.OPEN, Job.Status.WORK, Job.Status.READY]) |
                              Q(status=Job.Status.DELIVERED, delivered_date__range=(start, end)) |
                              Q(status=Job.Status.CANCELLED, events__status=Job.Status.CANCELLED, events__created_at__date__range=(start, end))).distinct().prefetch_related("allocations")
    for j in jobs:
        for d, line in services.job_totals(j).items():
            row = rows[d]
            if j.status == Job.Status.DELIVERED:
                for k in ["sales", "estimate", "actual", "profit", "variance"]:
                    row[k] += line[k]
            elif j.status == Job.Status.CANCELLED:
                row["cancelled"] += line["actual"]
            else:
                row["wip"] += line["actual"]
                row["open_sales"] += line["sales"]
    # Stock-only cut losses and scrap are separate from job costs.
    for line in StockMove.objects.filter(job__isnull=True, kind__in=[StockMove.Kind.CUT_IN, StockMove.Kind.CUT_OUT, StockMove.Kind.SCRAP],
                                         created_at__date__range=(start, end)).values("department").annotate(net=Sum("value")):
        rows[line["department"]]["stock_loss"] = services.money(-line["net"])
    for row in rows.values():
        row["margin"] = row["profit"] / row["sales"] * Decimal("100") if row["sales"] else None
    return list(rows.values())


@allowed(can_operations)
def home(request):
    manager = is_manager(request.user)
    start, end = _range(request)
    open_jobs = Job.objects.filter(status__in=[Job.Status.OPEN, Job.Status.WORK, Job.Status.READY])
    ctx = {"open_count": open_jobs.count(), "overdue_count": open_jobs.filter(due_date__lt=timezone.localdate()).count(),
           "ready_count": open_jobs.filter(status=Job.Status.READY).count(),
           "low_count": StockItem.objects.filter(active=True, quantity__lte=F("minimum")).count(),
           "pending_receipts": ReceiptRequest.objects.filter(posted_move__isnull=True).count(),
           "pending_counts": CountObservation.objects.filter(reviewed_at__isnull=True).count(),
           "start": start, "end": end, "manager": manager, "today": timezone.localdate()}
    if manager:
        ctx["rows"] = _report(start, end)
        ctx["stock_count_loss"] = services.money(-(StockMove.objects.filter(kind=StockMove.Kind.ADJUST,
            created_at__date__range=(start,end), value__lt=0).aggregate(net=Sum("value"))["net"] or ZERO))
    return render(request, "operations/home.html", ctx)


@allowed(can_operations)
def job_list(request):
    jobs = Job.objects.all()
    if not is_manager(request.user):
        jobs = jobs.filter(status__in=[Job.Status.OPEN, Job.Status.WORK, Job.Status.READY])
    status = request.GET.get("status")
    if status in Job.Status.values:
        jobs = jobs.filter(status=status)
    q = request.GET.get("q", "").strip()
    if q:
        criteria = Q(project__icontains=q) | Q(client_name__icontains=q) | Q(quotation__quote_number__icontains=q)
        numeric = q.upper().removeprefix("JO-")
        if numeric.isdigit() and len(numeric) <= 18:
            criteria |= Q(pk=int(numeric))
        jobs = jobs.filter(criteria)
    return render(request, "operations/jobs.html", {"jobs": jobs[:300], "statuses": Job.Status.choices, "today": timezone.localdate()})


@allowed(is_manager)
def job_create(request, quote_pk=None):
    quote = get_object_or_404(Quotation, pk=quote_pk) if quote_pk else None
    if quote:
        existing = Job.objects.filter(quotation=quote).first()
        if existing:
            return redirect("ops_job_detail", existing.pk)
        if quote.status != Quotation.Status.ACCEPTED:
            messages.error(request, "Only accepted quotations can become job orders.")
            return redirect("quotation_detail", quote.pk)
    form = forms.JobForm(request.POST or None, quotation=quote)

    def create(f):
        with transaction.atomic():
            if quote:
                current = Quotation.objects.select_for_update().get(pk=quote.pk)
                if current.status != Quotation.Status.ACCEPTED or Job.objects.filter(quotation=current).exists():
                    raise ValidationError("Quotation is no longer available for conversion.")
                if current.subtotal != quote.subtotal or current.total_cost != quote.total_cost:
                    raise ValidationError("Quotation changed. Refresh and reallocate department totals.")
                if sum(s for d,s,e in f.allocations()) != current.subtotal or sum(e for d,s,e in f.allocations()) != current.total_cost:
                    raise ValidationError("Allocations no longer match the quotation. Refresh and try again.")
            c = f.cleaned_data
            j = Job.objects.create(quotation=quote, client_name=c["client_name"], project=c["project"],
                                   instructions=c["instructions"], due_date=c["due_date"], created_by=request.user)
            JobAllocation.objects.bulk_create([JobAllocation(job=j, department=d, sales=s, estimate=e) for d,s,e in f.allocations()])
            JobEvent.objects.create(job=j, status=j.status, note="Job opened; sales and estimated costs snapshotted.", actor=request.user)
    return _form(request, form, "Create job order", create, "ops_jobs",
                 hint="Allocate every peso of sales and quoted cost once. Use Other for events, corporate giveaways or creatives. A quote can be converted only once.",
                 extra={"quote": quote})


@allowed(can_operations)
def job_detail(request, pk):
    job = get_object_or_404(Job.objects.select_related("quotation"), pk=pk)
    if not is_manager(request.user) and not job.open:
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied
    ctx = {"job": job, "events": job.events.select_related("actor")[:100]}
    if is_manager(request.user):
        ctx.update(rows=services.job_totals(job).values(), expenses=job.expenses.select_related("actor"), moves=job.stock_moves.select_related("item", "actor"))
    return render(request, "operations/job_detail.html", ctx)


@allowed(can_production)
def job_status(request, pk):
    job = get_object_or_404(Job, pk=pk)
    manager = is_manager(request.user)
    if not job.open:
        return redirect("ops_jobs")
    return _form(request, forms.StatusForm(request.POST or None, manager=manager, initial={"status": job.status}),
                 f"Update {job.number}", lambda f: services.change_status(job, f.cleaned_data["status"], f.cleaned_data["note"],
                 request.user, manager, f.cleaned_data.get("close_confirmed", False), **f.progress()), "ops_job_detail", redirect_args=(pk,))


@allowed(is_manager)
def job_edit(request, pk):
    job = get_object_or_404(Job, pk=pk)
    if not job.open:
        return redirect("ops_job_detail", pk)
    form = forms.JobSettingsForm(request.POST or None, instance=job)
    def save(f):
        with transaction.atomic():
            locked = Job.objects.select_for_update().get(pk=pk)
            if not locked.open:
                raise ValidationError("Closed jobs cannot be edited.")
            f.save(commit=False)
            for field in ["project", "instructions", "due_date"]:
                setattr(locked, field, f.cleaned_data[field])
            locked.save(update_fields=["project", "instructions", "due_date"])
            JobEvent.objects.create(job=locked, status=locked.status, note="Job instructions / due date updated.", actor=request.user)
    return _form(request, form, f"Edit job ticket · {job.number}", save, "ops_job_detail", redirect_args=(pk,),
                 hint="Operational details only; quoted sales and estimated cost remain frozen.")


@allowed(is_manager)
def expense(request, pk):
    job = get_object_or_404(Job, pk=pk)
    return _form(request, forms.ExpenseForm(request.POST or None), f"Actual cost · {job.number}",
                 lambda f: services.add_expense(job, actor=request.user, **f.cleaned_data), "ops_job_detail", redirect_args=(pk,))


@allowed(is_manager)
def reverse_expense(request, pk):
    row = get_object_or_404(ActualExpense, pk=pk)
    from django import forms as df
    class Reason(df.Form):
        note = df.CharField(max_length=150)
    return _form(request, Reason(request.POST or None), f"Reverse actual cost #{pk}", lambda f: services.reverse_expense(row, request.user, f.cleaned_data["note"]),
                 "ops_job_detail", redirect_args=(row.job_id,))


@allowed(can_inventory)
def inventory(request):
    items = StockItem.objects.select_related("material").all()
    q = request.GET.get("q", "").strip()
    if q:
        items = items.filter(Q(code__icontains=q)|Q(label__icontains=q)|Q(material__name__icontains=q)|Q(location__icontains=q))
    if request.GET.get("low") == "1":
        items = items.filter(active=True, quantity__lte=F("minimum"))
    return render(request, "operations/inventory.html", {"items": items[:500]})


@allowed(is_manager)
def material_create(request):
    return _form(request, forms.MaterialForm(request.POST or None), "New material family", lambda f: f.save(), "ops_inventory",
                 hint="One family per exact material, grade, thickness and color. Store each size as a different stock SKU.")


@allowed(is_manager)
def stock_create(request):
    return _form(request, forms.StockItemForm(request.POST or None), "New stock SKU", lambda f: f.save(), "ops_inventory",
                 hint="Create full sheets, offcuts, roll widths and consumables as different SKUs. Add opening balances as receipts afterwards.")


@allowed(is_manager)
def stock_edit(request, pk):
    item = get_object_or_404(StockItem, pk=pk)
    return _form(request, forms.StockSettingsForm(request.POST or None, instance=item), f"Stock settings · {item.code}", lambda f: f.save(), "ops_inventory")


@allowed(can_inventory)
def receipt_request(request):
    def save(f):
        c = f.cleaned_data
        services.validate_count(c["item"], c["quantity"])
        ReceiptRequest.objects.create(**c, actor=request.user)
    return _form(request, forms.ReceiptRequestForm(request.POST or None), "Log incoming stock for approval",
                 save, "ops_receipts", hint="Stock becomes available only after management approves its purchase cost.")


@allowed(can_inventory)
def receipts(request):
    return render(request, "operations/receipts.html", {"receipts": ReceiptRequest.objects.select_related("item__material", "actor", "posted_move")[:200]})


@allowed(is_manager)
def receipt(request):
    def save(f):
        c = f.cleaned_data
        services.receipt(c["item"], c["quantity"], c["total_cost"], request.user, c["reference"])
    return _form(request, forms.ReceiptForm(request.POST or None), "Post receipt / opening balance", save, "ops_inventory")


@allowed(is_manager)
def approve_receipt(request, pk):
    r = get_object_or_404(ReceiptRequest, pk=pk)
    return _form(request, forms.ReceiptApprovalForm(request.POST or None), f"Approve receipt #{pk} · {r.item.code} × {r.quantity:g}",
                 lambda f: services.receipt(r.item, r.quantity, f.cleaned_data["total_cost"], request.user, r.reference, request=r),
                 "ops_receipts")


@allowed(can_inventory)
def issue(request, scrap=False):
    form = forms.IssueForm(request.POST or None, scrap=scrap)
    def save(f):
        c = f.cleaned_data
        services.issue(c["item"], c["quantity"], c["job"], c["department"], request.user, c["note"],
                       c.get("waste_quantity") or ZERO, scrap=scrap)
    return _form(request, form, "Record scrap" if scrap else "Issue material to job", save, "ops_inventory",
                 hint="Enter physical quantity removed; for rolls use actual linear feet, not printed square feet. Record only once.")


@allowed(can_inventory)
def stock_return(request):
    return _form(request, forms.ReturnForm(request.POST or None), "Return unused stock",
                 lambda f: services.return_issue(f.cleaned_data["original"], f.cleaned_data["quantity"], request.user, f.cleaned_data["note"]),
                 "ops_inventory", hint="Return uncut, reusable quantity to the same SKU. For new dimensions, use Cut Board instead.")


@allowed(can_inventory)
def offcut_create(request):
    def save(f):
        c = f.cleaned_data
        with transaction.atomic():
            material = Material.objects.select_for_update().get(pk=c["material"].pk, kind=Material.Kind.BOARD)
            w,l = sorted([c["width_in"], c["length_in"]])
            existing = StockItem.objects.filter(material=material, active=True, unit=StockItem.Unit.PIECE).filter(
                Q(width_in=w, length_in=l)|Q(width_in=l,length_in=w)).first()
            if existing:
                messages.info(request, f"Use existing SKU {existing.code}. No quantity was added.")
                return
            code = f"OFF-{material.pk}-{w.normalize():f}x{l.normalize():f}"
            StockItem.objects.create(material=material, code=code, label="Reusable offcut", width_in=w, length_in=l,
                                     unit=StockItem.Unit.PIECE, location=c["location"])
    return _form(request, forms.OffcutForm(request.POST or None), "Register reusable offcut size", save, "ops_cut",
                 hint="Create a zero-quantity offcut SKU or reuse an existing matching size. Then use Cut Board to record the physical conversion; this does not increase stock.")


@allowed(can_inventory)
def cut(request):
    form = forms.CutForm(request.POST or None)
    def save(f):
        c = f.cleaned_data
        services.cut(c["source"], Decimal(c["quantity"]), f.outputs(), c["job"], c["department"], c["used_sqft"], request.user, c["note"])
    return _form(request, form, "Cut board / keep reusable offcuts", save, "ops_inventory",
                 hint="Deduct whole source sheets and credit physically retained pieces at proportional material value. Use already-created output SKUs. Record job-used area and the remainder is scrap. Area check is not a nesting check.", extra={"cut_page": True})


@allowed(can_inventory)
def count(request):
    return _form(request, forms.CountForm(request.POST or None), "Record physical stock count",
                 lambda f: services.record_count(f.cleaned_data["item"], f.cleaned_data["counted"], request.user, f.cleaned_data["note"]),
                 "ops_counts", hint="A count is an observation, not a direct edit. Management reviews differences before adjusting stock.")


@allowed(can_inventory)
def counts(request):
    return render(request, "operations/counts.html", {"counts": CountObservation.objects.select_related("item__material", "actor", "reviewed_by")[:200]})


@allowed(is_manager)
def review_count(request, pk):
    count = get_object_or_404(CountObservation, pk=pk)
    return _form(request, forms.ReviewCountForm(request.POST or None), f"Review count #{pk} · {count.item.code}: {count.expected:g} → {count.counted:g}",
                 lambda f: services.reconcile_count(count, request.user, approve=f.cleaned_data["action"]=="approve", cost=f.cleaned_data.get("cost") or ZERO),
                 "ops_counts")


@allowed(can_inventory)
def movements(request):
    moves = StockMove.objects.select_related("item__material", "actor", "job")
    item = request.GET.get("item", "")
    if item.isdigit() and len(item) <= 18:
        moves = moves.filter(item_id=int(item))
    return render(request, "operations/moves.html", {"moves": moves[:300]})


@allowed(is_manager)
def operator_create(request):
    return _form(request, forms.OperatorForm(request.POST or None), "Create restricted staff login",
                 lambda f: f.save(), "ops_users", hint="Not a Django staff/admin account. Share the initial password privately; management controls activation.")


@allowed(is_manager)
def users(request):
    operators = User.objects.filter(is_staff=False, is_superuser=False, groups__name__in=[INVENTORY, PRODUCTION]).distinct().prefetch_related("groups")
    return render(request, "operations/users.html", {"operators": operators, "INVENTORY": INVENTORY, "PRODUCTION": PRODUCTION})


@allowed(is_manager)
@require_POST
def toggle_user(request, pk):
    user = get_object_or_404(User.objects.filter(is_staff=False, is_superuser=False, groups__name__in=[INVENTORY, PRODUCTION]).distinct(), pk=pk)
    user.is_active = not user.is_active
    user.save(update_fields=["is_active"])
    messages.success(request, "Account status updated.")
    return redirect("ops_users")


def _safe_cell(value):
    # Prevent user-entered Excel formulas.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def _row(sheet, *values):
    sheet.append([_safe_cell(v) for v in values])


@allowed(is_manager)
def export(request):
    start, end = _range(request)
    wb = Workbook()
    ws = wb.active
    ws.title = "Dept performance"
    _row(ws, "Delivered sales period", start.isoformat(), end.isoformat())
    _row(ws, "Department", "Delivered sales ex VAT", "Estimated cost", "Actual cost", "Gross profit", "Cost variance", "Current WIP cost", "Current open booked sales", "Cancelled job cost", "Stock-only loss")
    for r in _report(start, end):
        _row(ws, *(r[k] for k in ["department", "sales", "estimate", "actual", "profit", "variance", "wip", "open_sales", "cancelled", "stock_loss"]))
    ws = wb.create_sheet("Jobs")
    _row(ws, "Job", "Quotation", "Client", "Project", "Status", "Due", "Delivered", "Department", "Sales ex VAT", "Estimate", "Actual material", "Actual expenses")
    for j in Job.objects.select_related("quotation").prefetch_related("allocations"):
        for r in services.job_totals(j).values():
            _row(ws, j.number, j.quotation.quote_number if j.quotation else "", j.client_name, j.project, j.get_status_display(),
                 j.due_date, j.delivered_date, *(r[k] for k in ["department", "sales", "estimate", "material", "expense"]))
    ws = wb.create_sheet("Stock balances")
    _row(ws, "SKU", "Material", "Label", "Dimensions", "Location", "UOM", "Qty", "Value", "Average unit cost", "Min qty")
    for i in StockItem.objects.select_related("material"):
        _row(ws, i.code, i.material.name, i.label, i.dimensions, i.location, i.get_unit_display(), i.quantity, i.value, services.qty(i.average_cost), i.minimum)
    ws = wb.create_sheet("Stock movements")
    _row(ws, "Date/time Manila", "SKU", "Kind", "Qty signed", "Value signed", "Job", "Dept", "Waste sq.ft.", "Waste qty (issue UOM)", "User", "Note", "Batch")
    for m in StockMove.objects.select_related("item", "job", "actor").filter(created_at__date__range=(start,end)):
        _row(ws, timezone.localtime(m.created_at).strftime("%Y-%m-%d %H:%M"), m.item.code, m.get_kind_display(), m.quantity, m.value,
             m.job.number if m.job else "", m.get_department_display(), m.waste_sqft, m.waste_quantity, m.actor.username, m.note, str(m.batch))
    ws = wb.create_sheet("Actual expenses")
    _row(ws, "Date/time Manila", "Job", "Department", "Type", "Description", "Amount", "Entered by")
    for e in ActualExpense.objects.select_related("job", "actor").filter(created_at__date__range=(start,end)):
        _row(ws, timezone.localtime(e.created_at).strftime("%Y-%m-%d %H:%M"), e.job.number, e.get_department_display(), e.get_kind_display(), e.description, e.amount, e.actor.username)
    ws = wb.create_sheet("Production log")
    _row(ws, "Date/time Manila", "Job", "Department", "Work center", "Status", "Good output", "Rejected output", "Unit", "Labor minutes", "Machine minutes", "Entered by", "Note")
    for e in JobEvent.objects.select_related("job", "actor").filter(created_at__date__range=(start,end)):
        _row(ws, timezone.localtime(e.created_at).strftime("%Y-%m-%d %H:%M"), e.job.number, e.get_department_display(), e.work_center, e.get_status_display(),
             e.good_output, e.rejected_output, e.output_unit, e.labor_minutes, e.machine_minutes, e.actor.username, e.note)
    for ws in wb.worksheets:
        ws.freeze_panes = "A3" if ws.title == "Dept performance" else "A2"
        from openpyxl.styles import Font, PatternFill
        for cell in ws[2 if ws.title=="Dept performance" else 1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="252525")
        for col in ws.columns:
            from openpyxl.utils import get_column_letter
            ws.column_dimensions[get_column_letter(col[0].column)].width = min(55, max(15, max(len(str(c.value or "")) for c in col)+2))
    output = BytesIO()
    wb.save(output)
    response = HttpResponse(output.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = 'attachment; filename="360AD-operations.xlsx"'
    return response


@allowed(is_manager)
def opening_template(request):
    wb = opening.template()
    output=BytesIO()
    wb.save(output)
    response=HttpResponse(output.getvalue(),content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"]='attachment; filename="360AD-opening-stock.xlsx"'
    return response


@allowed(is_manager)
def opening_import(request):
    form=forms.OpeningImportForm(request.POST or None, request.FILES or None)
    preview=None
    if request.method=="POST" and form.is_valid():
        try:
            rows=opening.parse(form.cleaned_data["workbook"])
            if form.cleaned_data["action"]=="post":
                opening.post(rows,request.user)
                messages.success(request,f"Created {len(rows)} new SKU records with verified opening stock.")
                return redirect("ops_inventory")
            preview=rows
        except ValidationError as exc:
            form.add_error(None,exc)
        except IntegrityError:
            form.add_error(None,"A code or family changed during import. No rows were posted; validate again.")
    return render(request,"operations/opening.html",{"form":form,"preview":preview})
