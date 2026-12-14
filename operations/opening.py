"""Manager-only opening-stock import. Never updates an existing SKU."""
from decimal import Decimal, InvalidOperation
from zipfile import ZipFile, BadZipFile

from django.core.exceptions import ValidationError
from django.db import transaction
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import Material, StockItem, ZERO
from .services import receipt, validate_count

HEADERS = ["Material family", "Kind", "SKU", "Label", "Width in", "Length in", "Unit", "Location", "Minimum qty", "Opening qty", "Opening total cost PHP", "Reference"]
SAMPLES = [
    ["Sintra 3mm white", "BOARD", "SIN3-48X96", "Full sheet", 48, 96, "PC", "Board rack", 3, 10, 4000, "Opening count"],
    ["Sintra 3mm white", "BOARD", "SIN3-24X48", "Reusable offcut", 24, 48, "PC", "Offcut rack", 0, 2, 200, "Opening count"],
    ["13 oz tarpaulin", "ROLL", "TARP13-54", "4.5 ft wide", 54, None, "FT", "Roll rack", 20, 164, 3800, "Opening count"],
    ["Eyelet 9mm", "SUPPLY", "EYELET9", "Eyelet", None, None, "PC", "Hardware rack", 100, 1000, 500, "Opening count"],
]


def template():
    wb = Workbook()
    ws = wb.active
    ws.title = "Opening stock"
    ws.append(HEADERS)
    example = wb.create_sheet("Example only")
    example.append(HEADERS)
    for row in SAMPLES:
        example.append(row)
    instructions = wb.create_sheet("Instructions")
    for row in [
        ["360 A.D. - opening inventory"],
        ["Fill Opening stock only. Example only is illustrative, not real inventory."],
        ["One row per new stock SKU (existing codes are rejected)."],
        ["Kind: BOARD, ROLL or SUPPLY. Family should include thickness, grade, color."],
        ["BOARD: width and length in inches, unit PC. ROLL: width only, unit FT (linear feet)."],
        ["SUPPLY: leave dimensions blank. Unit PC, FT, L, KG or M."],
        ["Opening total cost is for the entire opening quantity, not unit cost; use verified actual cost."],
        ["For zero opening quantity, enter zero total cost. This creates a stock SKU without a receipt."],
        ["Do not reimport a SKU. Later deliveries must be receipts; quantity corrections must be stock count adjustments."],
        ["No formulas. Up to 200 new SKUs per file. Run Validate only first, then reselect the same corrected file and post."],
    ]:
        instructions.append(row)
    instructions.column_dimensions["A"].width = 115
    for sheet in [ws, example]:
        sheet.freeze_panes = "A2"
        for index, cell in enumerate(sheet[1], 1):
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="242424")
            sheet.column_dimensions[get_column_letter(index)].width = [26,13,21,23,12,12,11,20,15,15,24,25][index-1]
    return wb


def _str(v, label, limit, required=True):
    v = str(v).strip() if v is not None else ""
    if len(v) > limit or (required and not v):
        raise ValidationError(f"{label}: enter a value up to {limit} characters.")
    return v


def _num(v, label, limit, places, blank=False):
    if blank and v in (None, ""):
        return None
    try:
        n = Decimal(str(v))
        if not n.is_finite() or n < 0 or n >= Decimal(10) ** (limit - places) or n != n.quantize(Decimal(10)**(-places)):
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError(f"{label}: enter a nonnegative number with at most {places} decimal places.")
    return n


def parse(file):
    if file.size > 1024 * 1024:
        raise ValidationError("Use an XLSX file under 1 MB (up to 200 SKUs).")
    try:
        with ZipFile(file) as z:
            if sum(i.file_size for i in z.infolist()) > 10 * 1024 * 1024:
                raise ValidationError("Workbook is too large when expanded.")
        file.seek(0)
        wb = load_workbook(file, read_only=True, data_only=False, keep_links=False)
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("Upload the provided XLSX template, not another file type.") from exc
    try:
        if "Opening stock" not in wb.sheetnames:
            raise ValidationError("Workbook must contain the Opening stock sheet.")
        ws = wb["Opening stock"]
        if ws.max_row and ws.max_row > 201:
            raise ValidationError("Maximum 200 data rows. Remove extra rows and try again.")
        if ws.max_column and ws.max_column > len(HEADERS):
            raise ValidationError("Keep the template columns unchanged.")
        iterator = ws.iter_rows(max_col=len(HEADERS))
        if [c.value for c in next(iterator, [])] != HEADERS:
            raise ValidationError("The template headers do not match.")
        rows, errors, codes, families = [], [], set(), {}
        existing_codes = set(StockItem.objects.values_list("code",flat=True))
        existing_materials = dict(Material.objects.values_list("name","kind"))
        for idx,cells in enumerate(iterator, 2):
            if idx > 201:
                raise ValidationError("Maximum 200 data rows.")
            values = [c.value for c in cells]
            if all(x is None or x == "" for x in values):
                continue
            try:
                if any(c.data_type == "f" for c in cells):
                    raise ValidationError("Replace formulas with actual values.")
                name,kind,code,label,w,l,unit,loc,minimum,number,total,ref = values
                name=_str(name,"Material family",160)
                kind=_str(kind,"Kind",8).upper()
                code=_str(code,"SKU",50)
                label=_str(label,"Label",100)
                unit=_str(unit,"Unit",3).upper()
                loc=_str(loc,"Location",100,False)
                ref=_str(ref,"Reference",200)
                if kind not in Material.Kind.values or unit not in StockItem.Unit.values:
                    raise ValidationError("Unknown Kind or Unit. Check Instructions.")
                if code in codes or code in existing_codes:
                    raise ValidationError(f"Duplicate or existing SKU: {code}. Do not overwrite stock.")
                if (name in families and families[name]!=kind) or (name in existing_materials and existing_materials[name]!=kind):
                    raise ValidationError("Material family exists with a different kind.")
                w=_num(w,"Width",9,3,True); l=_num(l,"Length",9,3,True)
                minimum=_num(minimum if minimum not in (None,"") else 0,"Minimum",14,4)
                number=_num(number,"Opening quantity",14,4)
                total=_num(total,"Opening total cost",14,2)
                if kind==Material.Kind.BOARD and (not w or not l or unit!=StockItem.Unit.PIECE):
                    raise ValidationError("Board needs positive width, length and PC unit.")
                if kind==Material.Kind.ROLL and (not w or l is not None or unit!=StockItem.Unit.FEET):
                    raise ValidationError("Roll needs positive width, blank length and FT unit.")
                if kind==Material.Kind.SUPPLY and (w is not None or l is not None):
                    raise ValidationError("Supplies must have blank dimensions.")
                if unit==StockItem.Unit.PIECE and number!=number.to_integral_value():
                    raise ValidationError("Stock in pieces must be a whole number.")
                if not number and total:
                    raise ValidationError("Zero opening quantity must have zero cost.")
                rows.append({"name":name,"kind":kind,"code":code,"label":label,"width_in":w,"length_in":l,"unit":unit,"location":loc,
                             "minimum":minimum,"quantity":number,"total":total,"reference":ref})
                families[name]=kind; codes.add(code)
            except ValidationError as exc:
                errors.append(f"Row {idx}: {' '.join(exc.messages)}")
        if errors:
            raise ValidationError(errors[:20])
        if not rows:
            raise ValidationError("No opening stock data found.")
        return rows
    finally:
        wb.close()


@transaction.atomic
def post(rows, actor):
    for row in rows:
        material,_ = Material.objects.get_or_create(name=row["name"], defaults={"kind":row["kind"]})
        if material.kind != row["kind"]:
            raise ValidationError(f"Material kind changed: {material.name}")
        item=StockItem.objects.create(material=material, **{k:row[k] for k in ["code","label","width_in","length_in","unit","location","minimum"]})
        if row["quantity"]:
            receipt(item,row["quantity"],row["total"],actor,row["reference"])
