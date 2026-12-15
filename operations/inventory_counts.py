"""Recurring, manager-approved physical inventory workbook reconciliation."""
from datetime import date, datetime
from decimal import Decimal
from zipfile import ZipFile

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

from .models import Material, StockItem, StockMove, ZERO
from .opening import _num, _str
from . import services

SHEETS = ("Printing Media", "Fabrication Sheets", "Finishing & Supplies", "Tools & Equipment", "Wires & Cables")
HEADERS = ["SKU", "Material", "Size / spec", "Count unit", "On hand", "To order", "Delivered qty", "Delivered date", "Notes", "Kind", "Width in", "Length in", "Stock unit", "Units per count", "Added stock cost PHP", "Location"]
MAX_ROWS = 500


def sheet_for(item):
    if item.material.kind == Material.Kind.BOARD:
        return SHEETS[1]
    if item.material.kind == Material.Kind.ROLL:
        return SHEETS[2] if "laminat" in item.material.name.lower() else SHEETS[0]
    if item.code.upper().startswith("TL-") or " / tools" in item.location.lower():
        return SHEETS[3]
    if item.code.upper().startswith("WR-") or " / wires" in item.location.lower():
        return SHEETS[4]
    return SHEETS[2]


def template():
    wb = Workbook()
    wb.remove(wb.active)
    for name in SHEETS:
        ws = wb.create_sheet(name)
        ws['B2'] = '360 A.D. OPC | Inventory Count Sheet'
        ws['B2'].font = Font(bold=True, size=14, color='233B50')
        ws['B3'] = name
        ws['B5'] = 'Count date'; ws['E5'] = 'Counted by'
        ws['C5'].fill = ws['F5'].fill = PatternFill('solid', fgColor='FFF2CC')
        for idx, header in enumerate(HEADERS, 2):
            cell = ws.cell(6, idx, header)
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='233B50' if idx < 11 else '336B87')
            cell.alignment = Alignment(wrap_text=True, horizontal='center', vertical='center')
            ws.column_dimensions[get_column_letter(idx)].width = (23, 28, 30, 12, 12, 12, 14, 15, 59, 13, 11, 11, 13, 16, 20, 27)[idx-2]
        ws.column_dimensions['A'].width = 3
        ws.row_dimensions[6].height = 30
        ws.freeze_panes = 'B7'
        ws.sheet_view.showGridLines = False
    for item in StockItem.objects.filter(active=True).select_related('material'):
        ws = wb[sheet_for(item)]
        count_unit = {StockItem.Unit.PIECE: 'sheet' if item.material.kind == Material.Kind.BOARD else 'pc', StockItem.Unit.FEET: 'linear ft', StockItem.Unit.METER: 'meter', StockItem.Unit.LITER: 'liter', StockItem.Unit.KG: 'kg'}[item.unit]
        row = [item.code, item.material.name, item.label, count_unit, None, None, None, None, f'System balance at download: {item.quantity:g} {item.get_unit_display()}. Replace with actual count.', item.material.kind, item.width_in, item.length_in, item.unit, 1, None, item.location]
        idx = ws.max_row + 1
        for col, value in enumerate(row, 2):
            cell = ws.cell(idx, col, value)
            if isinstance(value, str):
                cell.data_type = 's'
            if col in (5, 6, 7, 8, 9, 10, 15, 16):
                cell.fill = PatternFill('solid', fgColor='FFF2CC')
    ws = wb.create_sheet('Instructions')
    for line in [
        '360 A.D. OPC - Recurring inventory count',
        'Enter the final physical balance, not an amount to add. Blank means skip; confirmed zero means empty.',
        'Keep existing SKU codes and specifications. New rows require a unique SKU and matching material, kind, dimensions and unit.',
        'Roll media is tracked in linear feet. Enter measured feet with factor 1, or count full-roll equivalents and enter feet per roll.',
        'For bottles/boxes/wire rolls, enter units per container (L, PC or M) or enter the measured total in the stock unit with factor 1.',
        'Board: width and length in inches, unit PC. Roll media: width in inches, blank length, unit FT. Supplies: blank dimensions.',
        'New positive stock, or an increase from zero, needs verified total added stock cost. Existing positive stock uses its existing average cost.',
        'To order and delivery fields are reference only. Use Receive delivery for receipts; Update price for supplier price changes.',
        'Validate and confirm in the app. Do not post stale counts after stock has moved. Existing quotations and selling prices stay unchanged.',
        'Clear added stock cost after posting and fill a fresh count date; download a fresh template before the next count.',
    ]:
        ws.append([line])
    ws.column_dimensions['A'].width = 120
    return wb


def as_text(v):
    return str(v).strip() if v is not None else ''


def decimal(v):
    return Decimal(v) if v is not None else None


def parse(file):
    if file.size > 2 * 1024 * 1024:
        raise ValidationError('Use an XLSX file under 2 MB.')
    try:
        with ZipFile(file) as z:
            if sum(i.file_size for i in z.infolist()) > 20 * 1024 * 1024:
                raise ValidationError('Workbook is too large when expanded.')
        file.seek(0)
        wb = load_workbook(file, read_only=True, data_only=False, keep_links=False)
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError('Upload the provided XLSX count workbook.') from exc
    try:
        rows, codes, errors = [], set(), []
        found = False
        processed = 0
        for name in SHEETS:
            if name not in wb.sheetnames:
                continue
            found = True
            ws = wb[name]
            if (ws.max_row or 0) > MAX_ROWS+6 or (ws.max_column or 0) > 17:
                raise ValidationError(f'{name}: keep the template columns and at most {MAX_ROWS} count rows.')
            if [c.value for c in next(ws.iter_rows(min_row=6, max_row=6, min_col=2, max_col=17))] != HEADERS:
                raise ValidationError(f'{name}: do not change the row 6 column headers.')
            date_cell = ws['C5']; by_cell = ws['F5']
            if date_cell.data_type == 'f' or by_cell.data_type == 'f':
                raise ValidationError(f'{name}: count date and counter must be values, not formulas.')
            counted_date = date_cell.value
            if isinstance(counted_date, datetime): counted_date = counted_date.date()
            counted_date = counted_date.isoformat() if isinstance(counted_date, date) else as_text(counted_date)
            counted_by = as_text(by_cell.value)[:60]
            for idx, cells in enumerate(ws.iter_rows(min_row=7, min_col=2, max_col=17), 7):
                if idx > MAX_ROWS+6:
                    raise ValidationError(f'{name}: maximum {MAX_ROWS} count rows.')
                values = [c.value for c in cells]
                if all(v in (None, '') for v in values):
                    continue
                processed += 1
                if processed > MAX_ROWS:
                    raise ValidationError(f'Maximum {MAX_ROWS} nonempty count rows per workbook.')
                src = f'{name}, row {idx}'
                try:
                    if any(c.data_type == 'f' for c in cells):
                        raise ValidationError('Use actual values, not formulas.')
                    code, family, label, count_unit, on_hand, to_order, delivery_qty, delivery_date, note, kind, w, l, unit, factor, cost, loc = values
                    code = _str(code, 'SKU', 50)
                    if code.casefold() in codes:
                        raise ValidationError(f'Duplicate SKU: {code}.')
                    codes.add(code.casefold())
                    family = _str(family, 'Material', 160)
                    label = _str(label if label not in (None, '') else family, 'Size / spec', 100)
                    kind = as_text(kind).upper(); unit = as_text(unit).upper()
                    loc = _str(loc, 'Location', 100, False)
                    on_hand = _num(on_hand, 'On hand', 14, 4, True)
                    factor = _num(factor, 'Units per count', 14, 4, True)
                    cost = _num(cost, 'Added stock cost PHP', 14, 2, True)
                    w = _num(w, 'Width in', 9, 3, True); l = _num(l, 'Length in', 9, 3, True)
                    reason = ''
                    if on_hand is None:
                        reason = 'No verified physical count.'
                    elif kind not in Material.Kind.values or unit not in StockItem.Unit.values:
                        reason = 'Enter a valid Kind and Stock unit.'
                    elif kind == Material.Kind.BOARD and (not w or not l or unit != StockItem.Unit.PIECE):
                        reason = 'Board needs verified width, length and PC stock unit.'
                    elif kind == Material.Kind.ROLL and (not w or l is not None or unit != StockItem.Unit.FEET):
                        reason = 'Roll media needs verified width, blank length and FT stock unit.'
                    elif kind == Material.Kind.SUPPLY and (w is not None or l is not None):
                        reason = 'Supplies must have blank width and length.'
                    elif on_hand and (not factor or not as_text(count_unit)):
                        reason = 'Verify count unit and units per count (roll length, pack size, etc.).'
                    quantity = None
                    if not reason:
                        quantity = _num(on_hand * (factor or ZERO), 'Converted stock count', 14, 4)
                        if unit == StockItem.Unit.PIECE and quantity != quantity.to_integral_value():
                            raise ValidationError('Converted piece quantity must be a whole number.')
                    info = '; '.join(x for x in [f'Physical count {counted_date[:40]}' if counted_date else 'Physical count (date not supplied)', f'Counted by {counted_by}' if counted_by else '', as_text(note)] if x)[:280]
                    rows.append(dict(src=src, code=code, name=family, label=label, kind=kind, unit=unit, location=loc,
                                     width_in=None if w is None else str(w), length_in=None if l is None else str(l),
                                     quantity=None if quantity is None else str(quantity), cost=None if cost is None else str(cost),
                                     note=info, reason=reason))
                except ValidationError as exc:
                    errors.append(f'{src}: {" ".join(exc.messages)}')
        if not found:
            raise ValidationError('Workbook must contain at least one of the inventory count sheets.')
        if errors:
            raise ValidationError(errors[:25])
        if not rows:
            raise ValidationError('No inventory data rows found.')
        return rows
    finally:
        wb.close()


def variant_key(name, kind, w, l, unit, label):
    return (name.casefold(), kind, w, l, unit, label.casefold() if kind == Material.Kind.SUPPLY else '')


def plan(rows, *, lock=False):
    # Lock in stable PK order before a confirmed post, so concurrent stock movements
    # cannot interleave with validation or reconciliation.
    qs = StockItem.objects.all().order_by('pk')
    if lock:
        qs = qs.select_for_update()
    items = list(qs.select_related('material'))
    by_code = {}
    variants = {}
    for i in items:
        by_code.setdefault(i.code.casefold(), []).append(i)
        key = variant_key(i.material.name, i.material.kind, i.width_in, i.length_in, i.unit, i.label)
        variants.setdefault(key, []).append(i)
    materials = {}
    for mat in Material.objects.all():
        materials.setdefault(mat.name.casefold(), []).append(mat)
    movement_ids = dict(StockMove.objects.order_by().values('item_id').annotate(last=Max('pk')).values_list('item_id', 'last'))
    ready, skipped, state, errors, new_variants = [], [], [], [], set()
    for row in rows:
        reason = row['reason']
        q = decimal(row['quantity']); cost = decimal(row['cost'])
        w = decimal(row['width_in']); l = decimal(row['length_in'])
        possible = by_code.get(row['code'].casefold(), [])
        item = possible[0] if len(possible) == 1 else None
        fam = materials.get(row['name'].casefold(), [])
        key = variant_key(row['name'], row['kind'], w, l, row['unit'], row['label'])
        if len(possible) > 1:
            errors.append(f"{row['src']}: SKU {row['code']} matches multiple codes.")
        elif not reason:
            if item:
                actual_key = variant_key(item.material.name, item.material.kind, item.width_in, item.length_in, item.unit, item.label)
                if not item.active:
                    reason = 'Existing SKU is inactive; management must review it.'
                elif actual_key != key:
                    errors.append(f"{row['src']}: SKU {row['code']} has different material/specification or stock unit. Download the current template and use its exact code/spec.")
            elif variants.get(key):
                matches = ', '.join(i.code for i in variants[key])
                errors.append(f"{row['src']}: matching material variant exists as {matches}. Use its existing SKU instead of creating a duplicate.")
            elif len(fam) > 1 or (fam and fam[0].kind != row['kind']):
                errors.append(f"{row['src']}: material family conflicts with the current catalog.")
            elif key in new_variants:
                errors.append(f"{row['src']}: duplicate new material variant in the workbook.")
            else:
                new_variants.add(key)
            if not reason and q and (item is None or item.quantity == ZERO) and cost is None:
                reason = 'Enter verified total added stock cost for new/zero-balance stock.'
        current = item.quantity if item else ZERO
        # Preview state also covers skipped rows because previously skipped rows must
        # not silently become eligible at confirmation.
        state.append([row['code'], item.pk if item else None, str(current), str(item.value) if item else None,
                      movement_ids.get(item.pk) if item else None, fam[0].pk if len(fam) == 1 else None, reason])
        display = dict(row, item=item, current=current, counted=q, difference=q-current if q is not None else None,
                       reason=reason, action='New SKU' if item is None else ('Unchanged' if current == q else 'Adjust count'),
                       family_name=fam[0].name if len(fam) == 1 else row['name'],
                       uses_added_cost=bool(q and (item is None or current == ZERO)), uses_average=bool(item and current and q is not None and q != current))
        (skipped if reason else ready).append(display)
    if errors:
        raise ValidationError(errors[:25])
    return ready, skipped, state


@transaction.atomic
def post(rows, expected_state, actor):
    ready, skipped, state = plan(rows, lock=True)
    if state != expected_state:
        raise ValidationError('Stock or catalog records changed after preview. Upload a fresh count and validate again.')
    if not ready:
        raise ValidationError('No verified rows are ready to post.')
    for row in ready:
        item = row['item']; q = row['counted']; cost = decimal(row['cost']) or ZERO
        if item is None:
            mat, _ = Material.objects.get_or_create(name=row['family_name'], defaults={'kind':row['kind']})
            if mat.kind != row['kind']:
                raise ValidationError('Material kind changed after preview.')
            item = StockItem.objects.create(material=mat, code=row['code'], label=row['label'], width_in=decimal(row['width_in']),
                                            length_in=decimal(row['length_in']), unit=row['unit'], location=row['location'],
                                            is_offcut=row['kind'] == Material.Kind.BOARD and (row['code'].upper().startswith('OFF-') or 'offcut' in row['label'].lower()))
            if q:
                services.receipt(item, q, cost, actor, f"Workbook opening: {row['note']}"[:300])
        else:
            observation = services.record_count(item, q, actor, row['note'][:300])
            services.reconcile_count(observation, actor, approve=True, cost=cost)
    return len(ready), len(skipped)
