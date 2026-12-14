import json
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, ProtectedError, Q, Sum, Exists, OuterRef
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .forms import (
    ClientForm,
    CostItemForm,
    ProductCostComponentForm,
    ProductForm,
    QuotationAdditionalCostForm,
    QuotationForm,
    QuotationItemExtraCostForm,
    QuotationItemForm,
)
from .models import (
    Client,
    CostItem,
    Product,
    ProductCostComponent,
    Quotation,
    QuotationAdditionalCost,
    QuotationCostSnapshot,
    QuotationItem,
    QuotationItemExtraCost,
)
from .services import calculate_quick_item, recalculate_quotation_item, capture_saved_costs
from . import reporting


admin_required = user_passes_test(lambda user: user.is_authenticated and user.is_active and user.is_staff, login_url="login")


def _project_consumption_summary(quotation):
    if quotation is None:
        return []
    consumed_quantity = ExpressionWrapper(
        F("usage_quantity") * F("computed_quantity"),
        output_field=DecimalField(max_digits=28, decimal_places=4),
    )
    return list(
        QuotationCostSnapshot.objects.filter(quotation_item__quotation=quotation)
        .values("name", "category", "unit_label")
        .annotate(
            total_consumed=Sum(consumed_quantity),
            total_cost=Sum("total_cost"),
        )
        .order_by("category", "name")
    )


@admin_required
def dashboard(request):
    year,mode=reporting.selection(request.GET)
    years=sorted(set(reporting.available_years())|{year},reverse=True)
    context = {
        "client_count": Client.objects.filter(active=True).count(),
        "cost_item_count": CostItem.objects.filter(active=True).count(),
        "product_count": Product.objects.filter(active=True).count(),
        "quotation_count": Quotation.objects.count(),
        "recent_quotations": Quotation.objects.select_related("client", "created_by")[:8],
        "quick_products": Product.objects.filter(active=True).annotate(has_cutter_plotter=Exists(ProductCostComponent.objects.filter(product_id=OuterRef("pk"), cost_item__is_cutter_plotter=True))).order_by("name"),
        "trend":reporting.monthly_project_trend(year,mode),
        "trend_years":years,
    }
    return render(request, "core/dashboard.html", context)


@admin_required
def project_trend(request):
    year,mode=reporting.selection(request.GET)
    response=JsonResponse(reporting.monthly_project_trend(year,mode))
    response["Cache-Control"]="no-store"
    return response


def _decimal_from_payload(payload, key, default="0", *, allow_blank=True):
    value = payload.get(key, default)
    if value in (None, "") and allow_blank:
        return Decimal(default)
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{key.replace('_', ' ').title()} must be a valid number.") from exc


@admin_required
@require_POST
def quick_calculator_preview(request):
    try:
        payload = json.loads(request.body or "{}")
        product = Product.objects.prefetch_related("cost_components__cost_item").get(
            pk=int(payload.get("product_id")), active=True
        )
        quantity = _decimal_from_payload(payload, "quantity", "1")
        width = _decimal_from_payload(payload, "width")
        height = _decimal_from_payload(payload, "height")
        other_charges = _decimal_from_payload(payload, "other_charges")
        discount = _decimal_from_payload(payload, "discount")
        extra_cost = _decimal_from_payload(payload, "extra_cost")
        include_cutter_plotter = payload.get("include_cutter_plotter", False)
        if not isinstance(include_cutter_plotter, bool):
            raise ValueError("Cutter plotter must be selected or unselected.")
        unit = payload.get("unit", QuotationItem.Unit.FEET)
        override_value = payload.get("selling_price_override")
        selling_override = None if override_value in (None, "") else _decimal_from_payload(
            payload, "selling_price_override"
        )
        if quantity <= 0:
            raise ValueError("Quantity must be greater than zero.")
        if product.pricing_type == Product.PricingType.AREA and (width <= 0 or height <= 0):
            raise ValueError("Width and height are required for area-based products.")
        if unit not in QuotationItem.Unit.values:
            raise ValueError("Please select a valid measurement unit.")
        if min(other_charges, discount, extra_cost) < 0 or (selling_override is not None and selling_override < 0):
            raise ValueError("Charges, discounts, extra cost, and overrides cannot be negative.")

        calculation = calculate_quick_item(
            product,
            customer_type=payload.get("customer_type", Quotation.CustomerType.WALK_IN),
            width=width,
            height=height,
            unit=unit,
            quantity=quantity,
            other_charges=other_charges,
            discount=discount,
            selling_price_override=selling_override,
            extra_cost=extra_cost,
            include_cutter_plotter=include_cutter_plotter,
        )
        return JsonResponse(
            {
                "product": product.name,
                "pricing_type": product.pricing_type,
                "pricing_quantity": float(calculation["pricing_quantity"]),
                "selling_rate": float(calculation["selling_rate"]),
                "cost_total": float(calculation["cost_total"]),
                "selling_total": float(calculation["selling_total"]),
                "gross_profit": float(calculation["gross_profit"]),
                "gp_margin": float(calculation["gp_margin"]),
                "breakdown": [
                    {
                        "name": line["name"],
                        "basis": line["basis"],
                        "consumed": float(line["consumed"]),
                        "unit": line["unit"],
                        "total": float(line["total"]),
                    }
                    for line in calculation["breakdown"]
                ],
            }
        )
    except (Product.DoesNotExist, TypeError, ValueError, json.JSONDecodeError) as exc:
        message = "Please select a valid product." if isinstance(exc, (Product.DoesNotExist, TypeError)) else str(exc)
        return JsonResponse({"error": message}, status=400)


def _save_form(request, form_class, template, redirect_name, instance=None, title="", success="Saved successfully."):
    form = form_class(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, success)
        return redirect(redirect_name)
    return render(request, template, {"form": form, "title": title})


def _delete_object(request, obj, redirect_name, label):
    if request.method == "POST":
        try:
            obj.delete()
            messages.success(request, f"{label} deleted.")
        except ProtectedError:
            messages.error(request, f"{label} cannot be deleted because it is already used. Mark it inactive instead.")
        return redirect(redirect_name)
    return render(request, "core/confirm_delete.html", {"object": obj, "label": label})


@admin_required
def client_list(request):
    query = request.GET.get("q", "").strip()
    clients = Client.objects.all()
    if query:
        clients = clients.filter(Q(name__icontains=query) | Q(company__icontains=query) | Q(contact_number__icontains=query))
    return render(request, "core/clients.html", {"clients": clients, "query": query})


@admin_required
def client_create(request):
    return _save_form(request, ClientForm, "core/form.html", "client_list", title="Add Client", success="Client added.")


@admin_required
def client_edit(request, pk):
    client = get_object_or_404(Client, pk=pk)
    return _save_form(request, ClientForm, "core/form.html", "client_list", client, "Edit Client", "Client updated.")


@admin_required
def client_delete(request, pk):
    return _delete_object(request, get_object_or_404(Client, pk=pk), "client_list", "Client")


@admin_required
def cost_item_list(request):
    query = request.GET.get("q", "").strip()
    items = CostItem.objects.all()
    if query:
        items = items.filter(Q(name__icontains=query) | Q(category__icontains=query) | Q(supplier__icontains=query))
    return render(request, "core/materials/list.html", {"items": items, "query": query})


@admin_required
def cost_item_create(request):
    return _save_form(request, CostItemForm, "core/form.html", "cost_item_list", title="Add Cost Item", success="Cost item added.")


@admin_required
def cost_item_edit(request, pk):
    with transaction.atomic():
        items=CostItem.objects.select_for_update() if request.method=="POST" else CostItem.objects
        item=get_object_or_404(items,pk=pk)
        return _save_form(request, CostItemForm, "core/form.html", "cost_item_list", item, "Edit Cost Item", "Cost item updated.")


@admin_required
def cost_item_delete(request, pk):
    return _delete_object(request, get_object_or_404(CostItem, pk=pk), "cost_item_list", "Cost item")


@admin_required
def product_list(request):
    query = request.GET.get("q", "").strip()
    products = Product.objects.all()
    if query:
        products = products.filter(name__icontains=query)
    return render(request, "core/products/list.html", {"products": products, "query": query})


@admin_required
def product_create(request):
    form = ProductForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        product = form.save()
        messages.success(request, "Product added. Add its itemized cost recipe next.")
        return redirect("product_detail", pk=product.pk)
    return render(request, "core/form.html", {"form": form, "title": "Add Sellable Product"})


@admin_required
def product_edit(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ProductForm(request.POST or None, instance=product)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Product updated.")
        return redirect("product_detail", pk=product.pk)
    return render(request, "core/form.html", {"form": form, "title": "Edit Product"})


@admin_required
def product_detail(request, pk):
    product = get_object_or_404(Product, pk=pk)
    return render(request, "core/products/detail.html", {"product": product})


@admin_required
def product_delete(request, pk):
    return _delete_object(request, get_object_or_404(Product, pk=pk), "product_list", "Product")


@admin_required
def component_create(request, product_pk):
    product = get_object_or_404(Product, pk=product_pk)
    form = ProductCostComponentForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        component = form.save(commit=False)
        component.product = product
        component.save()
        messages.success(request, "Cost component added.")
        return redirect("product_detail", pk=product.pk)
    return render(request, "core/form.html", {"form": form, "title": f"Add Cost Component – {product.name}"})


@admin_required
def component_edit(request, pk):
    component = get_object_or_404(ProductCostComponent, pk=pk)
    form = ProductCostComponentForm(request.POST or None, instance=component)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Cost component updated.")
        return redirect("product_detail", pk=component.product_id)
    return render(request, "core/form.html", {"form": form, "title": "Edit Cost Component"})


@admin_required
def component_delete(request, pk):
    component = get_object_or_404(ProductCostComponent, pk=pk)
    product_id = component.product_id
    if request.method == "POST":
        component.delete()
        messages.success(request, "Cost component deleted.")
        return redirect("product_detail", pk=product_id)
    return render(request, "core/confirm_delete.html", {"object": component, "label": "Cost component"})


@admin_required
def quotation_list(request):
    query = request.GET.get("q", "").strip()
    quotations = Quotation.objects.select_related("client", "created_by")
    if query:
        quotations = quotations.filter(
            Q(quote_number__icontains=query)
            | Q(client__name__icontains=query)
            | Q(client__company__icontains=query)
            | Q(project_name__icontains=query)
        )
    return render(request, "core/quotations/list.html", {"quotations": quotations, "query": query})


@admin_required
def quotation_create(request):
    form = QuotationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        quotation = form.save(commit=False)
        quotation.created_by = request.user
        quotation.save()
        messages.success(request, "Quotation created. Add products and services below.")
        return redirect("quotation_detail", pk=quotation.pk)
    return render(request, "core/form.html", {"form": form, "title": "New Quotation"})


@admin_required
def quotation_edit(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    form = QuotationForm(request.POST or None, instance=quotation)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Quotation details updated.")
        return redirect("quotation_detail", pk=quotation.pk)
    return render(request, "core/form.html", {"form": form, "title": f"Edit {quotation.quote_number}"})


@admin_required
def quotation_detail(request, pk):
    quotation = get_object_or_404(
        Quotation.objects.select_related("client", "created_by").prefetch_related(
            "items__product", "items__cost_breakdown", "items__extra_costs__cost_item", "additional_costs__created_by"
        ),
        pk=pk,
    )
    return render(
        request,
        "core/quotations/detail.html",
        {"quotation": quotation, "consumption_summary": _project_consumption_summary(quotation)},
    )


@admin_required
def quotation_delete(request, pk):
    quotation = get_object_or_404(Quotation, pk=pk)
    if hasattr(quotation, "production_job"):
        messages.error(request, "A quotation linked to a production job cannot be deleted.")
        return redirect("quotation_detail", pk=quotation.pk)
    if request.method == "POST":
        released_number = quotation.quote_number
        number_will_be_reused = quotation.number_can_be_reused
        try:
            with transaction.atomic():
                quotation.delete()
        except ProtectedError:
            messages.error(request, "This quotation is linked to a production record.")
            return redirect("quotation_detail", pk=quotation.pk)
        if number_will_be_reused:
            messages.success(request, f"Quotation deleted. {released_number} is available for reuse.")
        else:
            messages.success(request, f"Quotation deleted. {released_number} will not be reused.")
        return redirect("quotation_list")
    return render(
        request,
        "core/confirm_delete.html",
        {
            "object": quotation,
            "label": "quotation",
            "warning": (
                "This permanently deletes the quotation, its items, and all saved cost details. "
                "Approved and Accepted quotation numbers are kept retired and will not be reused."
            ),
        },
    )


@admin_required
def quotation_item_create(request, quote_pk):
    quotation = get_object_or_404(Quotation, pk=quote_pk)
    form = QuotationItemForm(request.POST or None, quotation=quotation)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.quotation = quotation
        with transaction.atomic():
            item.save()
            recalculate_quotation_item(item)
        messages.success(request, "Quotation item added with itemized cost snapshot.")
        return redirect("quotation_detail", pk=quotation.pk)
    return render(request, "core/form.html", {"form": form, "title": f"Add Item – {quotation.quote_number}"})


@admin_required
def quotation_item_edit(request, pk):
    item = get_object_or_404(QuotationItem.objects.select_related("quotation", "product"), pk=pk)
    original_product=item.product_id
    saved=capture_saved_costs(item)
    form = QuotationItemForm(request.POST or None, instance=item, quotation=item.quotation)
    if request.method == "POST" and form.is_valid():
        refresh=form.cleaned_data.get("refresh_current_costs") or form.cleaned_data["product"].pk!=original_product
        if not saved and not refresh and set(form.changed_data)-{"description","refresh_current_costs"}:
            form.add_error(None,"This older line has no saved breakdown. To change its quantities or rates, explicitly select Refresh this line with today's material costs.")
        else:
            with transaction.atomic():
                item = form.save()
                if saved or refresh:
                    recalculate_quotation_item(item,saved=None if refresh else saved,minimum_override=saved["minimum"] if saved and original_product==item.product_id else None)
            messages.success(request, "Quotation item updated." + (" Saved material rates preserved." if saved and not refresh else ""))
            return redirect("quotation_detail", pk=item.quotation_id)
    return render(request, "core/form.html", {"form": form, "title": "Edit Quotation Item"})


@admin_required
def quotation_item_delete(request, pk):
    item = get_object_or_404(QuotationItem, pk=pk)
    quotation_id = item.quotation_id
    if request.method == "POST":
        item.delete()
        messages.success(request, "Quotation item deleted.")
        return redirect("quotation_detail", pk=quotation_id)
    return render(request, "core/confirm_delete.html", {"object": item, "label": "Quotation item"})


@admin_required
def extra_cost_create(request, item_pk):
    item = get_object_or_404(QuotationItem.objects.select_related("quotation", "product"), pk=item_pk)
    saved=capture_saved_costs(item)
    form = QuotationItemExtraCostForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if saved is None:
            form.add_error(None,"This line has no saved cost breakdown. Review and explicitly refresh its costs before adding an extra.")
            return render(request,"core/form.html",{"form":form,"title":f"Add Job-Specific Cost – {item.product.name}"})
        with transaction.atomic():
            extra = form.save(commit=False)
            extra.quotation_item = item
            extra.save()
            recalculate_quotation_item(item,saved=saved)
        messages.success(request, "Job-specific cost added and totals recalculated.")
        return redirect("quotation_detail", pk=item.quotation_id)
    return render(request, "core/form.html", {"form": form, "title": f"Add Job-Specific Cost – {item.product.name}"})


@admin_required
def extra_cost_edit(request, pk):
    extra = get_object_or_404(QuotationItemExtraCost.objects.select_related("quotation_item__quotation"), pk=pk)
    saved=capture_saved_costs(extra.quotation_item)
    form = QuotationItemExtraCostForm(request.POST or None, instance=extra)
    if request.method == "POST" and form.is_valid():
        if saved is None:
            form.add_error(None,"Review and explicitly refresh this line's missing cost breakdown before editing extras.")
            return render(request,"core/form.html",{"form":form,"title":"Edit Job-Specific Cost"})
        with transaction.atomic():
            extra = form.save()
            recalculate_quotation_item(extra.quotation_item,saved=saved)
        messages.success(request, "Job-specific cost updated.")
        return redirect("quotation_detail", pk=extra.quotation_item.quotation_id)
    return render(request, "core/form.html", {"form": form, "title": "Edit Job-Specific Cost"})


@admin_required
def extra_cost_delete(request, pk):
    extra = get_object_or_404(QuotationItemExtraCost.objects.select_related("quotation_item__quotation"), pk=pk)
    item = extra.quotation_item
    if request.method == "POST":
        saved=capture_saved_costs(item)
        if saved is None:
            messages.error(request,"Review and explicitly refresh this line's missing cost breakdown before deleting extras.")
            return redirect("quotation_detail",pk=item.quotation_id)
        with transaction.atomic():
            extra.delete()
            recalculate_quotation_item(item,saved=saved)
        messages.success(request, "Job-specific cost deleted.")
        return redirect("quotation_detail", pk=item.quotation_id)
    return render(request, "core/confirm_delete.html", {"object": extra, "label": "Job-specific cost"})


def _additional_cost_redirect(request, quotation_id):
    if request.GET.get("return") == "dashboard":
        return redirect(f"{reverse('dashboard')}?quotation={quotation_id}")
    return redirect("quotation_detail", pk=quotation_id)


@admin_required
def quotation_additional_cost_create(request, quote_pk):
    quotation = get_object_or_404(Quotation, pk=quote_pk)
    form = QuotationAdditionalCostForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        cost = form.save(commit=False)
        cost.quotation = quotation
        cost.created_by = request.user
        cost.save()
        messages.success(request, "Custom project cost added and GP recalculated.")
        return _additional_cost_redirect(request, quotation.pk)
    return render(
        request,
        "core/form.html",
        {"form": form, "title": f"Add Project Cost – {quotation.quote_number}"},
    )


@admin_required
def quotation_additional_cost_edit(request, pk):
    cost = get_object_or_404(QuotationAdditionalCost.objects.select_related("quotation"), pk=pk)
    form = QuotationAdditionalCostForm(request.POST or None, instance=cost)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Custom project cost updated and GP recalculated.")
        return _additional_cost_redirect(request, cost.quotation_id)
    return render(request, "core/form.html", {"form": form, "title": "Edit Project Cost"})


@admin_required
def quotation_additional_cost_delete(request, pk):
    cost = get_object_or_404(QuotationAdditionalCost.objects.select_related("quotation"), pk=pk)
    quotation_id = cost.quotation_id
    if request.method == "POST":
        cost.delete()
        messages.success(request, "Custom project cost deleted and GP recalculated.")
        return _additional_cost_redirect(request, quotation_id)
    return render(request, "core/confirm_delete.html", {"object": cost, "label": "Project additional cost"})


def _excel_response(workbook, filename):
    stream = BytesIO()
    workbook.save(stream)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def _style_sheet(sheet, widths=None):
    header_fill = PatternFill("solid", fgColor="17324D")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in sheet[1]:
        if cell.value is not None:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for index, width in enumerate(widths or [], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width


JO_COST_HEADERS = [
    "INK",
    "TARP",
    "EYELET",
    "CLEAR STICKER",
    "WHITE STICKER",
    "LAMINATE",
    "SINTRABOARD",
    "ACRYLIC",
    "PANAFLEX",
    "BACKLIT",
    "OTHER MATS",
    "SUBLI",
    "DTF",
    "HEAT PRESS",
    "MUG PRESS",
    "CUTTER PLATTER",
    "VERSACUT",
    "DX5",
    "EPSON",
    "CLOTH/SHIRTS/POLO",
    "TAHI",
    "TRANSPO",
    "LALAMOVE",
    "PACKAGING",
    "TAPE",
    "WASTAGE",
]


def _jo_cost_header(name, category=""):
    """Place a saved cost in the closest matching JO CHECKLIST column."""
    normalized = " ".join(str(name or "").upper().replace("–", "-").split())
    category = str(category or "").upper()

    ignored_categories = {
        CostItem.Category.ELECTRICITY,
        CostItem.Category.MANPOWER,
        "BUFFER / OVERHEAD",
        "OVERHEAD",
    }
    ignored_keywords = ("ELECTRICITY", "MANPOWER", "PRODUCTION BUFFER", "OVERHEAD")
    if category in ignored_categories or any(keyword in normalized for keyword in ignored_keywords):
        return None

    keyword_columns = [
        (("LALAMOVE", "COURIER", "DELIVERY"), "LALAMOVE"),
        (("TRANSPORT", "TRANSPO", "TRAVEL", "PARKING"), "TRANSPO"),
        (("PANAFLEX",), "PANAFLEX"),
        (("BACKLIT",), "BACKLIT"),
        (("SINTRA",), "SINTRABOARD"),
        (("ACRYLIC",), "ACRYLIC"),
        (("EYELET",), "EYELET"),
        (("LAMINATE", "LAMINATION"), "LAMINATE"),
        (("CLEAR STICKER", "CLEAR VINYL", "HOLOGRAM STICKER"), "CLEAR STICKER"),
        (("WHITE STICKER", "WHITE GLOSSY", "VINYL STICKER"), "WHITE STICKER"),
        (("BANNER", "TARPAULIN", "TARP"), "TARP"),
        (("SUBLIMATION", "SUBLI"), "SUBLI"),
        (("HEAT PRESS",), "HEAT PRESS"),
        (("MUG PRESS",), "MUG PRESS"),
        (("DTF",), "DTF"),
        (("CUTTER", "PLOTTER", "CUTTING"), "CUTTER PLATTER"),
        (("VERSACUT",), "VERSACUT"),
        (("DX5", "ECO-SOLVENT PRINTER"), "DX5"),
        (("EPSON",), "EPSON"),
        (("SEWING", "TAHI"), "TAHI"),
        (("SHIRT", "POLO", "CLOTH", "FABRIC", "TOTE"), "CLOTH/SHIRTS/POLO"),
        (("PACKAGING", "PACKAGE"), "PACKAGING"),
        (("TAPE",), "TAPE"),
        (("WASTAGE", "WASTE"), "WASTAGE"),
        (("INK",), "INK"),
    ]
    for keywords, header in keyword_columns:
        if any(keyword in normalized for keyword in keywords):
            return header

    category_columns = {
        CostItem.Category.INK: "INK",
        CostItem.Category.LAMINATE: "LAMINATE",
        CostItem.Category.PACKAGING: "PACKAGING",
    }
    return category_columns.get(category, "OTHER MATS")


def _jo_project_description(quotation, item):
    if item is None:
        return quotation.project_name or "Quotation without line items"
    item_description = item.description.strip() or item.product.name
    project_name = quotation.project_name.strip()
    if project_name and project_name.casefold() != item_description.casefold():
        return f"{project_name} - {item_description}"
    return item_description


def _create_jo_checklist_sheet(workbook, quotations, *, use_active=False):
    """Add a JO CHECKLIST-style view without changing any saved CRM data."""
    if use_active:
        sheet = workbook.active
        sheet.title = "JO CHECKLIST"
    else:
        sheet = workbook.create_sheet("JO CHECKLIST", 0)

    headers = [
        "",
        "DATE ",
        "JO#",
        "QT",
        "PROJ. NAME OOR DESCRPTION",
        "CLIENT",
        "SELLING COST",
        "",
        "APPROVED",
        "PAID",
        "ORDER OF:",
        "REMARKS/NOTES",
        "",
        *JO_COST_HEADERS,
        "TOTAL",
        "NET PROFIT",
    ]

    sheet.merge_cells("A1:AO1")
    sheet["A1"] = "360 A.D - JO CHECKLIST"
    sheet.merge_cells("I2:J2")
    sheet["I2"] = "STATUS"
    sheet.merge_cells("N2:AM2")
    sheet["N2"] = "ITEMIZED PROJECT COSTS"
    sheet.merge_cells("AN2:AO2")
    sheet["AN2"] = "FINANCIALS"
    for column, value in enumerate(headers, start=1):
        sheet.cell(3, column, value)

    approved_statuses = {Quotation.Status.APPROVED, Quotation.Status.ACCEPTED}
    row_number = 4
    job_number = 1
    for quotation in quotations:
        items = list(quotation.items.all())
        rows = items or [None]
        prepared_by = quotation.created_by.get_full_name() or quotation.created_by.username
        for item_index, item in enumerate(rows):
            buckets = {header: Decimal("0") for header in JO_COST_HEADERS}
            if item is not None:
                for cost in item.cost_breakdown.all():
                    header = _jo_cost_header(cost.name, cost.category)
                    if header is not None:
                        buckets[header] += cost.total_cost
            if item_index == 0:
                for cost in quotation.additional_costs.all():
                    header = _jo_cost_header(cost.name, cost.category)
                    if header is not None:
                        buckets[header] += cost.amount

            selling = item.selling_total if item is not None else Decimal("0")
            values = [
                job_number,
                quotation.quotation_date,
                quotation.quote_number,
                item.quantity if item is not None else None,
                _jo_project_description(quotation, item),
                str(quotation.client),
                selling,
                None,
                quotation.status in approved_statuses,
                None,
                prepared_by.upper(),
                quotation.notes if item_index == 0 else "",
                None,
                *[buckets[header] or None for header in JO_COST_HEADERS],
            ]
            for column, value in enumerate(values, start=1):
                if isinstance(value, Decimal):
                    value = float(value)
                sheet.cell(row_number, column, value)
            sheet.cell(row_number, 40, f"=SUM(N{row_number}:AM{row_number})")
            sheet.cell(row_number, 41, f"=G{row_number}-AN{row_number}")
            row_number += 1
        job_number += 1

    last_row = max(row_number - 1, 3)
    navy = "17324D"
    gold = "F2B134"
    pale_gold = "FFF4D6"
    pale_blue = "EEF4F8"
    white = "FFFFFF"
    light_border = Side(style="thin", color="D9E1E8")
    border = Border(bottom=light_border)

    sheet["A1"].fill = PatternFill("solid", fgColor=navy)
    sheet["A1"].font = Font(color=white, bold=True, size=16)
    sheet["A1"].alignment = Alignment(horizontal="left", vertical="center")
    for group_cell in (sheet["I2"], sheet["N2"], sheet["AN2"]):
        group_cell.fill = PatternFill("solid", fgColor=gold)
        group_cell.font = Font(color=navy, bold=True)
        group_cell.alignment = Alignment(horizontal="center", vertical="center")
    for cell in sheet[3]:
        if cell.column not in {8, 13}:
            cell.fill = PatternFill("solid", fgColor=navy)
            cell.font = Font(color=white, bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for row in range(4, last_row + 1):
        row_fill = PatternFill("solid", fgColor=pale_blue if row % 2 == 0 else white)
        for cell in sheet[row]:
            if cell.column not in {8, 13}:
                cell.fill = row_fill
                cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=cell.column in {5, 6, 12})
        if sheet.cell(row, 9).value:
            sheet.cell(row, 9).fill = PatternFill("solid", fgColor="D9EAD3")
        else:
            sheet.cell(row, 9).fill = PatternFill("solid", fgColor=pale_gold)

    widths = [5, 13, 22, 10, 42, 28, 16, 3, 12, 10, 18, 32, 3] + [15] * 26 + [16, 16]
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[1].height = 28
    sheet.row_dimensions[2].height = 22
    sheet.row_dimensions[3].height = 42
    for row in range(4, last_row + 1):
        sheet.row_dimensions[row].height = 30

    for row in range(4, last_row + 1):
        sheet.cell(row, 2).number_format = 'dd-mmm-yyyy'
        sheet.cell(row, 4).number_format = '#,##0.00'
        for column in [7, *range(14, 42)]:
            sheet.cell(row, column).number_format = '#,##0.00'
        for column in {1, 3, 4, 9, 10, 11}:
            sheet.cell(row, column).alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)

    sheet.freeze_panes = "H4"
    sheet.auto_filter.ref = f"A3:AO{last_row}"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.tabColor = gold
    sheet.print_title_rows = "1:3"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.print_options.horizontalCentered = True
    return sheet


def _prefetched_quotation_totals(quotation):
    items = list(quotation.items.all())
    additional_costs = list(quotation.additional_costs.all())
    item_cost = sum((item.cost_total for item in items), Decimal("0"))
    additional_cost = sum((cost.amount for cost in additional_costs), Decimal("0"))
    subtotal = sum((item.selling_total for item in items), Decimal("0"))
    true_cost = item_cost + additional_cost
    vat_amount = (subtotal * quotation.vat_percent / Decimal("100")).quantize(Decimal("0.01"))
    gross_profit = subtotal - true_cost
    gp_margin = gross_profit / subtotal * Decimal("100") if subtotal else Decimal("0")
    return {
        "items": items,
        "additional_costs": additional_costs,
        "item_cost": item_cost,
        "additional_cost": additional_cost,
        "true_cost": true_cost,
        "subtotal": subtotal,
        "vat_amount": vat_amount,
        "grand_total": subtotal + vat_amount,
        "gross_profit": gross_profit,
        "gp_margin": gp_margin,
    }


@admin_required
def quotation_export_excel(request, pk):
    quotation = get_object_or_404(
        Quotation.objects.select_related("client", "created_by").prefetch_related(
            "items__product", "items__cost_breakdown", "additional_costs__created_by"
        ),
        pk=pk,
    )
    workbook = Workbook()
    _create_jo_checklist_sheet(workbook, [quotation], use_active=True)
    summary = workbook.create_sheet("Quotation")
    summary.append(["360 A.D QUOTATION", quotation.quote_number, "Date", quotation.quotation_date])
    summary.append(["Client", str(quotation.client), "Project", quotation.project_name])
    summary.append(["Customer Type", quotation.get_customer_type_display(), "Status", quotation.get_status_display()])
    summary.append([])
    summary.append(
        ["Product", "Description", "Width", "Height", "Unit", "Qty", "Area/pc", "Rate", "Manual Override", "Cost", "Selling"]
    )
    for item in quotation.items.all():
        summary.append(
            [
                item.product.name,
                item.description,
                float(item.width) if item.width is not None else None,
                float(item.height) if item.height is not None else None,
                item.get_unit_display(),
                float(item.quantity),
                float(item.area_per_piece),
                float(item.selling_rate),
                float(item.selling_price_override) if item.selling_price_override is not None else None,
                float(item.cost_total),
                float(item.selling_total),
            ]
        )
    last_item_row = summary.max_row
    summary.append([])
    first_total_row = summary.max_row + 1
    summary.append(["Itemized Production Cost", float(quotation.item_cost_total)])
    summary.append(["Custom Project Costs", float(quotation.additional_cost_total)])
    summary.append(["Total True Cost", float(quotation.total_cost)])
    summary.append(["Subtotal", float(quotation.subtotal)])
    summary.append(["Gross Profit", float(quotation.gross_profit)])
    gp_row = summary.max_row + 1
    summary.append(["GP Margin %", float(quotation.gp_margin) / 100])
    vat_rate_row = summary.max_row + 1
    summary.append(["VAT %", float(quotation.vat_percent) / 100])
    summary.append(["VAT Amount", float(quotation.vat_amount)])
    summary.append(["Grand Total", float(quotation.grand_total)])
    last_total_row = summary.max_row
    summary.freeze_panes = "A6"
    summary.column_dimensions["A"].width = 28
    summary.column_dimensions["B"].width = 28
    for column in range(3, 12):
        summary.column_dimensions[get_column_letter(column)].width = 14
    dark_fill = PatternFill("solid", fgColor="17324D")
    gold_fill = PatternFill("solid", fgColor="F2B134")
    for cell in summary[1]:
        cell.fill = dark_fill
        cell.font = Font(color="FFFFFF", bold=True)
    for cell in summary[5]:
        cell.fill = dark_fill
        cell.font = Font(color="FFFFFF", bold=True)
    summary.auto_filter.ref = f"A5:K{last_item_row}"
    for row in summary.iter_rows(min_row=6, max_row=last_item_row, min_col=3, max_col=7):
        for cell in row:
            cell.number_format = '#,##0.00'
    for row in summary.iter_rows(min_row=6, max_row=last_item_row, min_col=8, max_col=11):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for row_number in range(first_total_row, last_total_row + 1):
        summary.cell(row_number, 1).font = Font(bold=True)
        summary.cell(row_number, 2).number_format = '₱#,##0.00'
    summary.cell(last_total_row, 1).fill = gold_fill
    summary.cell(last_total_row, 2).fill = gold_fill
    summary.cell(last_total_row, 1).font = Font(bold=True)
    summary.cell(last_total_row, 2).font = Font(bold=True)
    summary.cell(gp_row, 2).number_format = "0.00%"
    summary.cell(vat_rate_row, 2).number_format = "0.00%"

    project_costs = workbook.create_sheet("Project Cost Summary")
    project_costs.append(["Cost Item", "Category", "Total Consumed", "Unit", "Total Cost"])
    for line in _project_consumption_summary(quotation):
        project_costs.append(
            [
                line["name"],
                line["category"],
                None if line["unit_label"] == "cost only" else float(line["total_consumed"]),
                line["unit_label"],
                float(line["total_cost"]),
            ]
        )
    _style_sheet(project_costs, [32, 24, 18, 18, 18])
    for cell in project_costs["C"][1:]:
        cell.number_format = '#,##0.00'
    for cell in project_costs["E"][1:]:
        cell.number_format = '₱#,##0.00'

    costs = workbook.create_sheet("Itemized Costs")
    costs.append(
        [
            "Product",
            "Cost Component",
            "Category",
            "Basis",
            "Unit",
            "Unit Cost",
            "Usage Factor",
            "Base Quantity",
            "Total Consumed",
            "Total Cost",
        ]
    )
    for item in quotation.items.all():
        for line in item.cost_breakdown.all():
            costs.append(
                [
                    item.product.name,
                    line.name,
                    line.category,
                    line.basis,
                    line.unit_label,
                    float(line.unit_cost),
                    float(line.usage_quantity),
                    float(line.computed_quantity),
                    None if line.unit_label == "cost only" else float(line.consumed_quantity),
                    float(line.total_cost),
                ]
            )
    _style_sheet(costs, [28, 30, 22, 24, 16, 14, 14, 16, 18, 16])
    for row in costs.iter_rows(min_row=2, min_col=6, max_col=10):
        row[0].number_format = '₱#,##0.00'
        row[1].number_format = '#,##0.00'
        row[2].number_format = '#,##0.00'
        row[3].number_format = '#,##0.00'
        row[4].number_format = '₱#,##0.00'

    additional_costs = workbook.create_sheet("Project Additional Costs")
    additional_costs.append(["Cost", "Category", "Notes", "Added By", "Amount"])
    for cost in quotation.additional_costs.all():
        additional_costs.append(
            [
                cost.name,
                cost.get_category_display(),
                cost.notes,
                cost.created_by.get_full_name() or cost.created_by.username,
                float(cost.amount),
            ]
        )
    _style_sheet(additional_costs, [30, 24, 40, 24, 18])
    for cell in additional_costs["E"][1:]:
        cell.number_format = '₱#,##0.00'

    return _excel_response(workbook, f"{quotation.quote_number}.xlsx")


@admin_required
def quotations_export_all_excel(request):
    quotations = list(
        Quotation.objects.select_related("client", "created_by")
        .prefetch_related("items__product", "items__cost_breakdown", "additional_costs__created_by")
        .order_by("quotation_date", "quote_number")
    )
    workbook = Workbook()
    _create_jo_checklist_sheet(workbook, quotations, use_active=True)
    summary = workbook.create_sheet("Quotation Summary")
    summary.append(
        [
            "Quotation No.",
            "Date",
            "Status",
            "Client",
            "Company",
            "Project",
            "Customer Type",
            "Prepared By",
            "Items",
            "Production Cost",
            "Additional Cost",
            "True Cost",
            "Selling Before VAT",
            "Gross Profit",
            "GP Margin",
            "VAT Rate",
            "VAT Amount",
            "Grand Total",
        ]
    )
    item_details = workbook.create_sheet("Item Details")
    item_details.append(
        [
            "Quotation No.",
            "Status",
            "Date",
            "Client",
            "Project",
            "Product",
            "Description",
            "Width",
            "Height",
            "Unit",
            "Quantity",
            "Area / Piece",
            "Pricing Quantity",
            "Rate",
            "Manual Override",
            "Line Cost",
            "Line Selling",
            "Line GP",
        ]
    )
    costs = workbook.create_sheet("Cost Breakdown")
    costs.append(
        [
            "Quotation No.",
            "Product",
            "Cost Component",
            "Category",
            "Basis",
            "Unit",
            "Unit Cost",
            "Usage Factor",
            "Base Quantity",
            "Total Consumed",
            "Total Cost",
        ]
    )
    additional_costs_sheet = workbook.create_sheet("Project Additional Costs")
    additional_costs_sheet.append(
        ["Quotation No.", "Client", "Project", "Cost", "Category", "Notes", "Added By", "Amount"]
    )
    monthly_data = defaultdict(
        lambda: {
            "quotation_count": 0,
            "draft_test_count": 0,
            "approved_count": 0,
            "approved_sales": Decimal("0"),
            "approved_cost": Decimal("0"),
            "approved_gp": Decimal("0"),
        }
    )
    approved_statuses = {Quotation.Status.APPROVED, Quotation.Status.ACCEPTED}

    for quotation in quotations:
        totals = _prefetched_quotation_totals(quotation)
        prepared_by = quotation.created_by.get_full_name() or quotation.created_by.username
        summary.append(
            [
                quotation.quote_number,
                quotation.quotation_date,
                quotation.get_status_display(),
                quotation.client.name,
                quotation.client.company,
                quotation.project_name,
                quotation.get_customer_type_display(),
                prepared_by,
                len(totals["items"]),
                float(totals["item_cost"]),
                float(totals["additional_cost"]),
                float(totals["true_cost"]),
                float(totals["subtotal"]),
                float(totals["gross_profit"]),
                float(totals["gp_margin"]) / 100,
                float(quotation.vat_percent) / 100,
                float(totals["vat_amount"]),
                float(totals["grand_total"]),
            ]
        )
        for item in totals["items"]:
            item_details.append(
                [
                    quotation.quote_number,
                    quotation.get_status_display(),
                    quotation.quotation_date,
                    str(quotation.client),
                    quotation.project_name,
                    item.product.name,
                    item.description,
                    float(item.width) if item.width is not None else None,
                    float(item.height) if item.height is not None else None,
                    item.get_unit_display(),
                    float(item.quantity),
                    float(item.area_per_piece),
                    float(item.pricing_quantity),
                    float(item.selling_rate),
                    float(item.selling_price_override) if item.selling_price_override is not None else None,
                    float(item.cost_total),
                    float(item.selling_total),
                    float(item.selling_total - item.cost_total),
                ]
            )
            for line in item.cost_breakdown.all():
                costs.append(
                    [
                        quotation.quote_number,
                        item.product.name,
                        line.name,
                        line.category,
                        line.basis,
                        line.unit_label,
                        float(line.unit_cost),
                        float(line.usage_quantity),
                        float(line.computed_quantity),
                        None if line.unit_label == "cost only" else float(line.consumed_quantity),
                        float(line.total_cost),
                    ]
                )
        for cost in totals["additional_costs"]:
            additional_costs_sheet.append(
                [
                    quotation.quote_number,
                    str(quotation.client),
                    quotation.project_name,
                    cost.name,
                    cost.get_category_display(),
                    cost.notes,
                    cost.created_by.get_full_name() or cost.created_by.username,
                    float(cost.amount),
                ]
            )

        month = quotation.quotation_date.strftime("%Y-%m")
        monthly_data[month]["quotation_count"] += 1
        if quotation.status in {Quotation.Status.DRAFT, Quotation.Status.TEST}:
            monthly_data[month]["draft_test_count"] += 1
        if quotation.status in approved_statuses:
            monthly_data[month]["approved_count"] += 1
            monthly_data[month]["approved_sales"] += totals["subtotal"]
            monthly_data[month]["approved_cost"] += totals["true_cost"]
            monthly_data[month]["approved_gp"] += totals["gross_profit"]

    monthly = workbook.create_sheet("Monthly Summary")
    monthly.append(
        [
            "Month",
            "All Quotations",
            "Draft / Test",
            "Approved / Accepted",
            "Approved Sales",
            "Approved True Cost",
            "Approved Gross Profit",
            "Approved GP Margin",
        ]
    )
    for month, values in sorted(monthly_data.items()):
        approved_margin = (
            values["approved_gp"] / values["approved_sales"] if values["approved_sales"] else Decimal("0")
        )
        monthly.append(
            [
                month,
                values["quotation_count"],
                values["draft_test_count"],
                values["approved_count"],
                float(values["approved_sales"]),
                float(values["approved_cost"]),
                float(values["approved_gp"]),
                float(approved_margin),
            ]
        )

    _style_sheet(summary, [22, 13, 14, 24, 24, 30, 16, 20, 10, 17, 17, 17, 20, 17, 14, 12, 15, 17])
    _style_sheet(item_details, [22, 14, 13, 24, 28, 28, 36, 11, 11, 11, 12, 14, 16, 14, 17, 15, 15, 15])
    _style_sheet(costs, [22, 28, 30, 22, 24, 16, 14, 14, 15, 16, 15])
    _style_sheet(additional_costs_sheet, [22, 24, 28, 28, 22, 36, 20, 15])
    _style_sheet(monthly, [14, 16, 14, 20, 18, 20, 22, 20])

    for row in summary.iter_rows(min_row=2, min_col=10, max_col=14):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for row in summary.iter_rows(min_row=2, min_col=17, max_col=18):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for cell in summary["O"][1:]:
        cell.number_format = "0.00%"
    for cell in summary["P"][1:]:
        cell.number_format = "0.00%"
    for row in item_details.iter_rows(min_row=2, min_col=8, max_col=13):
        for cell in row:
            cell.number_format = '#,##0.00'
    for row in item_details.iter_rows(min_row=2, min_col=14, max_col=18):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for row in costs.iter_rows(min_row=2, min_col=7, max_col=11):
        for cell in row:
            cell.number_format = '₱#,##0.00' if cell.column in {7, 11} else '#,##0.00'
    for cell in additional_costs_sheet["H"][1:]:
        cell.number_format = '₱#,##0.00'
    for row in monthly.iter_rows(min_row=2, min_col=5, max_col=7):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for cell in monthly["H"][1:]:
        cell.number_format = "0.00%"

    return _excel_response(workbook, "360AD-all-quotations.xlsx")


@admin_required
def master_data_export_excel(request):
    workbook = Workbook()
    materials = workbook.active
    materials.title = "Cost Items"
    materials.append(["Name", "Category", "Supplier", "Unit", "Unit Cost", "VAT Inclusive", "Active", "Notes"])
    for item in CostItem.objects.all():
        materials.append(
            [item.name, item.get_category_display(), item.supplier, item.get_unit_display(), float(item.unit_cost), item.vat_inclusive, item.active, item.notes]
        )
    _style_sheet(materials, [30, 24, 22, 18, 14, 14, 10, 36])
    for cell in materials["E"][1:]:
        cell.number_format = '₱#,##0.00'

    products = workbook.create_sheet("Products")
    products.append(["Product", "Pricing Type", "Basis", "Walk-In Rate", "Tie-Up Rate", "Minimum", "Buffer %", "Active"])
    for product in Product.objects.all():
        products.append(
            [
                product.name,
                product.get_pricing_type_display(),
                product.pricing_basis,
                float(product.walk_in_rate),
                float(product.tie_up_rate),
                float(product.minimum_price),
                float(product.buffer_percent) / 100,
                product.active,
            ]
        )
    _style_sheet(products, [32, 18, 16, 16, 16, 14, 12, 10])
    for row in products.iter_rows(min_row=2, min_col=4, max_col=6):
        for cell in row:
            cell.number_format = '₱#,##0.00'
    for cell in products["G"][1:]:
        cell.number_format = "0.00%"

    recipes = workbook.create_sheet("Cost Recipes")
    recipes.append(["Product", "Cost Item", "Category", "Basis", "Usage Quantity", "Unit Cost", "Sequence", "Notes"])
    for component in ProductCostComponent.objects.select_related("product", "cost_item"):
        recipes.append(
            [
                component.product.name,
                component.cost_item.name,
                component.cost_item.get_category_display(),
                component.get_basis_display(),
                float(component.usage_quantity),
                float(component.cost_item.unit_cost),
                component.sequence,
                component.notes,
            ]
        )
    _style_sheet(recipes, [32, 30, 22, 22, 16, 14, 10, 36])
    for cell in recipes["E"][1:]:
        cell.number_format = '#,##0.00'
    for cell in recipes["F"][1:]:
        cell.number_format = '₱#,##0.00'

    clients = workbook.create_sheet("Clients")
    clients.append(["Name", "Company", "Contact", "Email", "Address", "TIN", "Active", "Notes"])
    for client in Client.objects.all():
        clients.append([client.name, client.company, client.contact_number, client.email, client.address, client.tax_id, client.active, client.notes])
    _style_sheet(clients, [24, 28, 18, 28, 38, 18, 10, 36])

    return _excel_response(workbook, "360AD-master-data.xlsx")
