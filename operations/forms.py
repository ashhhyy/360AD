from decimal import Decimal

from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User, Group
from django.db import transaction

from .access import INVENTORY, PRODUCTION
from .models import ActualExpense, Department, Job, Material, StockItem, StockMove, ZERO


def amount(**kwargs):
    return forms.DecimalField(max_digits=14, decimal_places=2, min_value=ZERO, **kwargs)


def quantity(**kwargs):
    return forms.DecimalField(max_digits=14, decimal_places=4, min_value=Decimal("0.0001"), **kwargs)


class OpsFormMixin:
    """Reuse the CRM's responsive inputs and searchable select widgets."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()

    def style_fields(self):
        for field in self.fields.values():
            if not isinstance(field.widget, forms.CheckboxInput):
                current = field.widget.attrs.get("class", "")
                if "form-control" not in current.split():
                    field.widget.attrs["class"] = f"{current} form-control".strip()


class JobForm(OpsFormMixin, forms.Form):
    client_name = forms.CharField(max_length=180)
    project = forms.CharField(max_length=220)
    instructions = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    due_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    print_sales = amount(label="Printing sales (before VAT)", initial=0)
    print_estimate = amount(label="Printing estimated cost", initial=0)
    fab_sales = amount(label="Fabrication sales (before VAT)", initial=0)
    fab_estimate = amount(label="Fabrication estimated cost", initial=0)
    other_sales = amount(label="Other services sales (before VAT)", initial=0)
    other_estimate = amount(label="Other services estimated cost", initial=0)

    def __init__(self, *args, quotation=None, **kwargs):
        self.quotation = quotation
        super().__init__(*args, **kwargs)
        if quotation:
            self.fields["client_name"].initial = str(quotation.client)
            self.fields["project"].initial = quotation.project_name or quotation.quote_number
            self.fields["instructions"].initial = "\n".join(
                f"{i.product.name} × {i.quantity:g}" +
                (f" — {i.description}" if i.description else "") +
                (f" | {i.width:g} × {i.height:g} {i.get_unit_display()}" if i.width and i.height else "")
                for i in quotation.items.select_related("product")
            )
            self.fields["client_name"].disabled = True

    def allocations(self):
        c = self.cleaned_data
        return [(d, c[f"{prefix}_sales"], c[f"{prefix}_estimate"]) for d, prefix in
                [(Department.PRINT, "print"), (Department.FAB, "fab"), (Department.OTHER, "other")]]

    def clean(self):
        c = super().clean()
        if self._errors:
            return c
        if self.quotation:
            if sum(s for d, s, e in self.allocations()) != self.quotation.subtotal:
                raise forms.ValidationError("Department sales must add up exactly to the quotation subtotal before VAT.")
            if sum(e for d, s, e in self.allocations()) != self.quotation.total_cost:
                raise forms.ValidationError("Department estimated costs must add up exactly to the quotation total cost.")
        return c


class MaterialForm(OpsFormMixin, forms.ModelForm):
    class Meta:
        model = Material
        fields = ["name", "kind", "cost_item"]


class StockItemForm(OpsFormMixin, forms.ModelForm):
    class Meta:
        model = StockItem
        fields = ["material", "code", "label", "width_in", "length_in", "unit", "location", "minimum"]
        labels = {"width_in": "Width (inches)", "length_in": "Length (inches, boards only)", "minimum": "Low-stock level"}

    def clean(self):
        c = super().clean()
        material, unit = c.get("material"), c.get("unit")
        if not material:
            return c
        w, l = c.get("width_in"), c.get("length_in")
        if material.kind == Material.Kind.BOARD and (not w or not l or unit != StockItem.Unit.PIECE):
            raise forms.ValidationError("Boards require width and length in inches, and pcs as the stock unit.")
        if material.kind == Material.Kind.ROLL and (not w or l or unit != StockItem.Unit.FEET):
            raise forms.ValidationError("Roll media requires width in inches, blank length, and linear ft as the unit.")
        if material.kind == Material.Kind.SUPPLY and (w or l):
            raise forms.ValidationError("Consumables do not need width or length.")
        return c


class StockSettingsForm(OpsFormMixin, forms.ModelForm):
    class Meta:
        model = StockItem
        fields = ["label", "location", "minimum", "active"]

    def clean_active(self):
        active = self.cleaned_data["active"]
        if not active and self.instance.quantity:
            raise forms.ValidationError("Items with stock on hand cannot be deactivated.")
        return active


def stock_field(**kwargs):
    return forms.ModelChoiceField(queryset=StockItem.objects.filter(active=True).select_related("material"), **kwargs)


def job_field(**kwargs):
    return forms.ModelChoiceField(queryset=Job.objects.filter(status__in=[Job.Status.OPEN, Job.Status.WORK, Job.Status.READY]), **kwargs)


class ReceiptRequestForm(OpsFormMixin, forms.Form):
    item = stock_field(label="Stock item")
    quantity = quantity()
    reference = forms.CharField(max_length=200, help_text="Supplier / DR / invoice / opening balance reference.")


class ReceiptForm(ReceiptRequestForm):
    total_cost = amount(label="Total purchase cost for this quantity (₱)", help_text="Use the approved landed cost; exclude recoverable VAT. For opening balance, use verified historical cost.")


class ReceiptApprovalForm(OpsFormMixin, forms.Form):
    total_cost = ReceiptForm.base_fields["total_cost"]


class IssueForm(OpsFormMixin, forms.Form):
    item = stock_field(label="Stock item")
    quantity = quantity(label="Total physically removed")
    job = job_field(required=False, label="Job order")
    department = forms.ChoiceField(choices=Department.choices)
    waste_quantity = forms.DecimalField(max_digits=14, decimal_places=4, initial=0, min_value=ZERO, required=False,
                                       help_text="Part of the total removed, not extra. Use for unusable roll length/whole pieces.")
    note = forms.CharField(max_length=300, help_text="Job details / waste reason.")

    def __init__(self, *args, scrap=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["job"].required = not scrap
        if scrap:
            del self.fields["waste_quantity"]
        else:
            self.fields["job"].required = True


class ReturnForm(OpsFormMixin, forms.Form):
    original = forms.ModelChoiceField(queryset=StockMove.objects.filter(kind=StockMove.Kind.ISSUE, job__status__in=[Job.Status.OPEN, Job.Status.WORK, Job.Status.READY]).select_related("item__material", "job"), label="Original issue")
    quantity = quantity(label="Usable quantity returned")
    note = forms.CharField(max_length=300)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["original"].label_from_instance = lambda m: f"#{m.pk} · {m.job.number} · {m.item.code} · {-m.quantity:g} {m.item.get_unit_display()} ({m.created_at:%m/%d})"


class CutForm(OpsFormMixin, forms.Form):
    source = forms.ModelChoiceField(queryset=StockItem.objects.filter(active=True, material__kind=Material.Kind.BOARD).select_related("material"), label="Source board / sheet")
    quantity = forms.IntegerField(min_value=1, label="Number of source pieces", initial=1)
    job = job_field(required=False, label="Job order (blank for pre-cut stock)")
    department = forms.ChoiceField(choices=Department.choices, initial=Department.FAB)
    used_sqft = forms.DecimalField(min_value=ZERO, max_digits=14, decimal_places=4, initial=0,
                                   label="Area used for job (sq.ft.)", help_text="Exclude pieces kept in stock. Remaining area becomes scrap.")
    note = forms.CharField(max_length=300, help_text="Confirm physical pieces fit the source. Record cutting / waste reason.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for i in range(1, 4):
            self.fields[f"output_{i}"] = forms.ModelChoiceField(queryset=StockItem.objects.filter(active=True, material__kind=Material.Kind.BOARD).select_related("material"),
                                                               required=False, label=f"Reusable output {i} (optional)")
            self.fields[f"pieces_{i}"] = forms.IntegerField(min_value=1, required=False, label=f"Output {i} pcs")
        self.style_fields()

    def clean(self):
        c = super().clean()
        for i in range(1, 4):
            if bool(c.get(f"output_{i}")) != bool(c.get(f"pieces_{i}")):
                self.add_error(f"output_{i}", "Select the cut-piece SKU and enter its quantity together.")
        return c

    def outputs(self):
        return [(self.cleaned_data[f"output_{i}"], Decimal(self.cleaned_data[f"pieces_{i}"])) for i in range(1, 4) if self.cleaned_data.get(f"output_{i}")]


class CountForm(OpsFormMixin, forms.Form):
    item = stock_field(label="Stock item")
    counted = forms.DecimalField(max_digits=14, decimal_places=4, min_value=ZERO, label="Physically counted quantity")
    note = forms.CharField(max_length=300, required=False)


class ReviewCountForm(OpsFormMixin, forms.Form):
    action = forms.ChoiceField(choices=[("approve", "Approve and adjust stock"), ("dismiss", "Dismiss – no adjustment")])
    cost = amount(label="Total cost of gain only if current stock is zero (₱)", initial=0, required=False)


class ExpenseForm(OpsFormMixin, forms.Form):
    department = forms.ChoiceField(choices=Department.choices)
    kind = forms.ChoiceField(choices=ActualExpense.Kind.choices)
    description = forms.CharField(max_length=220, help_text="Example: 2.5 hours labor × ₱100/hour; do not re-enter stock already issued.")
    amount = amount(label="Actual cost (₱)")


class StatusForm(OpsFormMixin, forms.Form):
    status = forms.ChoiceField(choices=Job.Status.choices)
    note = forms.CharField(max_length=500, label="Progress / QC / delivery note")
    department = forms.ChoiceField(choices=[("", "General update")] + list(Department.choices), required=False)
    work_center = forms.CharField(max_length=100, required=False, help_text="Printer, laser, fabrication bench, install, etc.")
    output_unit = forms.CharField(max_length=40, required=False, help_text="pcs, sq.ft., sheets, etc. Report incremental output, not running totals.")
    good_output = forms.DecimalField(max_digits=12, decimal_places=2, required=False, min_value=ZERO, label="Good output this update")
    rejected_output = forms.DecimalField(max_digits=12, decimal_places=2, required=False, min_value=ZERO, label="Rejected / reprint output this update")
    labor_minutes = forms.IntegerField(min_value=0, max_value=1000000, required=False, label="Total person-minutes (optional)", help_text="2 workers × 60 minutes = 120 person-minutes.")
    machine_minutes = forms.IntegerField(min_value=0, max_value=1000000, required=False, label="Machine minutes (optional)")
    close_confirmed = forms.BooleanField(required=False, label="Confirm all actual costs and unused stock returns are recorded.")

    def __init__(self, *args, manager=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not manager:
            self.fields["status"].choices = [(Job.Status.WORK, Job.Status.WORK.label), (Job.Status.READY, Job.Status.READY.label)]
            del self.fields["close_confirmed"]

    def clean(self):
        c = super().clean()
        fields = ["good_output", "rejected_output", "labor_minutes", "machine_minutes"]
        for k in fields:
            c[k] = c.get(k) or 0
        if any(c[k] for k in fields) and not c.get("department"):
            self.add_error("department", "Select the department whose production is being reported.")
        if (c["good_output"] or c["rejected_output"]) and not c.get("output_unit"):
            self.add_error("output_unit", "Enter the output unit.")
        return c

    def progress(self):
        return {k: self.cleaned_data[k] for k in ["department", "work_center", "output_unit", "good_output", "rejected_output", "labor_minutes", "machine_minutes"]}


class JobSettingsForm(OpsFormMixin, forms.ModelForm):
    class Meta:
        model = Job
        fields = ["project", "instructions", "due_date"]
        widgets = {"due_date": forms.DateInput(attrs={"type":"date"})}


class OperatorForm(OpsFormMixin, UserCreationForm):
    role = forms.ChoiceField(choices=[(INVENTORY, INVENTORY), (PRODUCTION, PRODUCTION)])
    first_name = forms.CharField(required=False, max_length=150)
    last_name = forms.CharField(required=False, max_length=150)

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "first_name", "last_name", "role")

    @transaction.atomic
    def save(self, commit=True):
        user = super().save(commit=False)
        user.is_staff = False
        user.is_superuser = False
        user.save()
        group, _ = Group.objects.get_or_create(name=self.cleaned_data["role"])
        user.groups.add(group)
        return user


class OffcutForm(OpsFormMixin, forms.Form):
    material = forms.ModelChoiceField(queryset=Material.objects.filter(kind=Material.Kind.BOARD))
    width_in = forms.DecimalField(max_digits=9, decimal_places=3, min_value=Decimal("0.001"), label="Width (inches)")
    length_in = forms.DecimalField(max_digits=9, decimal_places=3, min_value=Decimal("0.001"), label="Length (inches)")
    location = forms.CharField(required=False, max_length=100, label="Offcut rack / location")


class OpeningImportForm(OpsFormMixin, forms.Form):
    workbook = forms.FileField(help_text="Use the downloaded XLSX template. Existing stock codes cannot be overwritten.")
    action = forms.ChoiceField(choices=[("validate", "Validate only (no changes)"), ("post", "Post all opening records")], initial="validate")
