from decimal import Decimal
from uuid import uuid4

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

ZERO = Decimal("0")
NONNEG = [MinValueValidator(ZERO)]
POS = [MinValueValidator(Decimal("0.0001"))]


class Department(models.TextChoices):
    PRINT = "PRINT", "Printing"
    FAB = "FAB", "Fabrication"
    OTHER = "OTHER", "Other services"


class Job(models.Model):
    class Status(models.TextChoices):
        OPEN = "OPEN", "Queued"
        WORK = "WORK", "In production"
        READY = "READY", "QC / ready"
        DELIVERED = "DELIVERED", "Delivered / closed"
        CANCELLED = "CANCELLED", "Cancelled"

    quotation = models.OneToOneField("core.Quotation", null=True, blank=True, on_delete=models.PROTECT, related_name="production_job")
    client_name = models.CharField(max_length=180)
    project = models.CharField(max_length=220)
    instructions = models.TextField(blank=True)
    due_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    delivered_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]

    @property
    def number(self):
        return f"JO-{self.pk:06d}"

    @property
    def open(self):
        return self.status in {self.Status.OPEN, self.Status.WORK, self.Status.READY}

    def __str__(self):
        return f"{self.number} – {self.project}"


class JobAllocation(models.Model):
    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="allocations")
    department = models.CharField(max_length=10, choices=Department.choices)
    sales = models.DecimalField(max_digits=14, decimal_places=2, validators=NONNEG)
    estimate = models.DecimalField(max_digits=14, decimal_places=2, validators=NONNEG)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "department"], name="ops_job_one_department")]


class JobEvent(models.Model):
    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="events")
    status = models.CharField(max_length=12, choices=Job.Status.choices)
    note = models.CharField(max_length=500)
    department = models.CharField(max_length=10, choices=Department.choices, blank=True)
    work_center = models.CharField(max_length=100, blank=True)
    output_unit = models.CharField(max_length=40, blank=True)
    good_output = models.DecimalField(max_digits=12, decimal_places=2, default=0, validators=NONNEG)
    rejected_output = models.DecimalField(max_digits=12, decimal_places=2, default=0, validators=NONNEG)
    labor_minutes = models.PositiveIntegerField(default=0)
    machine_minutes = models.PositiveIntegerField(default=0)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class ActualExpense(models.Model):
    class Kind(models.TextChoices):
        LABOR = "LABOR", "Labor"
        MACHINE = "MACHINE", "Machine / electricity"
        INK = "INK", "Ink / non-stock consumable"
        OUTSOURCE = "OUTSOURCE", "Outsource"
        INSTALL = "INSTALL", "Installation / delivery"
        OTHER = "OTHER", "Other direct cost"

    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="expenses")
    department = models.CharField(max_length=10, choices=Department.choices)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    description = models.CharField(max_length=220)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    reversal_of = models.OneToOneField("self", null=True, blank=True, on_delete=models.PROTECT, related_name="reversal")

    class Meta:
        ordering = ["-id"]


class Material(models.Model):
    class Kind(models.TextChoices):
        BOARD = "BOARD", "Board / sheet"
        ROLL = "ROLL", "Roll media"
        SUPPLY = "SUPPLY", "Consumable / hardware"

    name = models.CharField(max_length=160, unique=True, help_text="Include grade and thickness, e.g. Sintra 3 mm white or 13 oz tarp.")
    kind = models.CharField(max_length=8, choices=Kind.choices)
    cost_item = models.ForeignKey("core.CostItem", null=True, blank=True, on_delete=models.PROTECT, help_text="Optional reference to the existing pricing cost item; stock valuation remains separate.")

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class StockItem(models.Model):
    class Unit(models.TextChoices):
        PIECE = "PC", "pcs"
        FEET = "FT", "linear ft"
        LITER = "L", "liters"
        KG = "KG", "kg"
        METER = "M", "meters"

    material = models.ForeignKey(Material, on_delete=models.PROTECT, related_name="variants")
    code = models.CharField(max_length=50, unique=True)
    label = models.CharField(max_length=100, help_text="Full sheet, reusable offcut, roll width, etc.")
    width_in = models.DecimalField(max_digits=9, decimal_places=3, null=True, blank=True, validators=POS)
    length_in = models.DecimalField(max_digits=9, decimal_places=3, null=True, blank=True, validators=POS)
    unit = models.CharField(max_length=3, choices=Unit.choices, default=Unit.PIECE)
    location = models.CharField(max_length=100, blank=True)
    minimum = models.DecimalField(max_digits=14, decimal_places=4, default=0, validators=NONNEG)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=0, editable=False)
    value = models.DecimalField(max_digits=18, decimal_places=4, default=0, editable=False)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["material__name", "code"]
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gte=0), name="ops_stock_qty_nonnegative"),
            models.CheckConstraint(condition=models.Q(value__gte=0), name="ops_stock_value_nonnegative"),
        ]

    @property
    def average_cost(self):
        return self.value / self.quantity if self.quantity else ZERO

    @property
    def dimensions(self):
        if self.material.kind == Material.Kind.BOARD:
            return f"{self.width_in.normalize():f} × {self.length_in.normalize():f} in"
        if self.material.kind == Material.Kind.ROLL:
            return f"{self.width_in.normalize():f} in wide"
        return self.get_unit_display()

    @property
    def low(self):
        return self.quantity <= self.minimum

    def area(self, quantity):
        if self.material.kind == Material.Kind.BOARD:
            return quantity * self.width_in * self.length_in / Decimal("144")
        if self.material.kind == Material.Kind.ROLL:
            return quantity * self.width_in / Decimal("12")
        return ZERO

    def __str__(self):
        return f"{self.code} – {self.material.name}: {self.label} ({self.dimensions})"


class StockMove(models.Model):
    class Kind(models.TextChoices):
        RECEIPT = "RECEIPT", "Receipt / opening stock"
        ISSUE = "ISSUE", "Issue to job"
        RETURN = "RETURN", "Return unused"
        SCRAP = "SCRAP", "Scrap"
        CUT_IN = "CUT_IN", "Cut source"
        CUT_OUT = "CUT_OUT", "Reusable cut piece"
        ADJUST = "ADJUST", "Count adjustment"

    item = models.ForeignKey(StockItem, on_delete=models.PROTECT, related_name="moves")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    quantity = models.DecimalField(max_digits=14, decimal_places=4)
    value = models.DecimalField(max_digits=18, decimal_places=4)
    job = models.ForeignKey(Job, null=True, blank=True, on_delete=models.PROTECT, related_name="stock_moves")
    department = models.CharField(max_length=10, choices=Department.choices, blank=True)
    waste_sqft = models.DecimalField(max_digits=16, decimal_places=4, default=0)
    waste_quantity = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    original_issue = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="returns")
    batch = models.UUIDField(default=uuid4, editable=False, db_index=True)
    note = models.CharField(max_length=300)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class CountObservation(models.Model):
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT)
    expected = models.DecimalField(max_digits=14, decimal_places=4)
    counted = models.DecimalField(max_digits=14, decimal_places=4, validators=NONNEG)
    note = models.CharField(max_length=300, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="ops_counts")
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="ops_count_reviews")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    adjusted = models.BooleanField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]

    @property
    def difference(self):
        return self.counted - self.expected


class ReceiptRequest(models.Model):
    item = models.ForeignKey(StockItem, on_delete=models.PROTECT)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, validators=POS)
    reference = models.CharField(max_length=200)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="ops_receipts")
    created_at = models.DateTimeField(auto_now_add=True)
    posted_move = models.OneToOneField(StockMove, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-id"]
