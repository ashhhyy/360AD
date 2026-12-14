# 360 A.D Pricing & Quotation CRM

Admin-only MVP for managing clients, materials and production costs, sellable products, itemized cost recipes, quotations, gross profit, and Excel exports.

## Included in this version

- Admin-only authentication; every application screen requires a staff account.
- Client CRUD.
- Material and production cost CRUD for sticker, laminate, board, ink, electricity, manpower, machines, finishing, installation, packaging, and custom costs.
- Sellable product CRUD with separate Walk-In and Tie-Up rates.
- Itemized cost recipes with area, piece, or fixed-per-job calculation bases.
- Saved quotation headers and line items.
- Permanent quotation cost snapshots.
- True cost, selling price, gross profit, GP margin, VAT, and grand total.
- Dashboard project selector with combined material/production consumption and cost totals.
- Project-level custom costs for delivery, parking, permits, outsourced labor, and other one-off expenses.
- Excel export for individual quotations, all quotations in one workbook, and all master data.
- Dashboard quick calculator for multi-item estimates that are never saved as quotations.
- Feet, inches, millimeters, centimeters, and meters for area measurements, all normalized to the same square-foot pricing basis.
- Admin quotation-number override with automatic sequence protection.
- Searchable/type-ahead dropdowns plus sortable and searchable data tables.
- Reusable numbers for deleted Draft/Test quotations while issued numbers remain protected.
- Starter data based on `Copy of 360AD Pricing Calculator.xlsx`.
- SQLite locally and PostgreSQL through `DATABASE_URL` when hosted.

Sales accounts are intentionally not part of this MVP. They can be added later after permissions are approved.

## Run locally

```bash
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS/Linux
source .venv/bin/activate

pip install -r requirements.txt
python manage.py migrate
python manage.py seed_360ad
python manage.py createsuperuser
python manage.py runserver
```

Open `http://127.0.0.1:8000` and sign in with the superuser you created.

## Free deployment

Recommended free MVP setup:

1. Push this project to a free GitHub repository.
2. Create a free Neon PostgreSQL database and copy its connection string.
3. Create a free Render Web Service using `render.yaml`.
4. Set `DATABASE_URL` to the Neon connection string.
5. Set `ADMIN_EMAIL` and a strong `ADMIN_PASSWORD` in Render's environment variables. The build creates the Admin account automatically.

Render's free web service sleeps when idle. Neon is used because Render's local filesystem is temporary and must not store the production SQLite database.

## Calculation rules

For area-based products:

```text
Area per piece = converted width in feet × converted height in feet
Pricing quantity = area per piece × quantity
Component cost = pricing quantity × recipe usage × component unit cost
```

Width and height may be entered in feet, inches, millimeters, centimeters, or meters. The CRM converts the entered dimensions to square feet before applying the product's selling rate and area-based cost recipe, so equivalent dimensions produce the same quotation.

For piece-based products:

```text
Component cost = quantity × recipe usage × component unit cost
```

Fixed components are charged once per quotation line. The product buffer is then added as a separate cost snapshot line.

```text
Gross Profit = Selling Price before VAT − True Cost
GP Margin % = Gross Profit ÷ Selling Price before VAT
```

VAT is not included in gross profit.

Administrators can optionally enter a manual selling-price override on a quotation item. The override is the final selling price before VAT and replaces the automatic rate, other charges, discount, and minimum-price calculation for that line. Leaving it blank keeps the normal automatic calculation.

Custom project costs are included in total true cost and reduce gross profit. They do not increase the quotation selling price. Material consumption is calculated from each saved cost snapshot as `usage factor × base quantity`, then matching components are combined across all items in the selected quotation/project.

Quotation numbering uses a database-locked yearly sequence. Existing quotation numbers `360AD-2026-00001` through `00054` are permanently reserved, and new 2026 quotations begin at `00055`. Deleting a Draft or Test quotation releases only that number for safe reuse; issued statuses cannot be deleted from the CRM. Later years begin at `00001`. The sequence settings can be changed with `QUOTE_SEQUENCE_START_YEAR`, `QUOTE_SEQUENCE_START_NUMBER`, and `QUOTE_RESERVED_THROUGH_NUMBER`.

Administrators may also enter a unique quotation number when creating or editing a quotation. If the override follows the standard `360AD-YYYY-NNNNN` format, the yearly automatic sequence moves safely beyond it and the number is removed from the reusable-number pool.

## Important pricing review

The starter data preserves the workbook's current selling rates, but production recipes are now itemized from the Materials sheet. Review these records before using the app for live customer prices:

- Materials & Costs
- Sellable Products
- Each product's Cost Recipe

The attached workbook contains differences between aggregate PRICING costs and itemized MATERIALS costs, so the website treats the itemized recipe as the source of truth.

## Operations extension — job orders and online stock

The existing quotation calculator and cost recipes are unchanged. This additive module introduces:

- Accepted quote → one job order, with frozen sales before VAT and estimate allocated exactly once across Printing, Fabrication and Other Services. Walk-in work may use a manual job instead (never create both for the same sale).
- Actual material costs from stock receipts/issues/returns/scrap/board conversions at weighted average; actual labor, machine, outsource and other expenses posted separately. Production progress logs include good/rejected output, person-minutes, machine-minutes and work center.
- A delivered-job period report and current open-job/WIP dashboard, plus an Excel export. A delivered job is the internal sales milestone, not a tax invoice or cash collection ledger.
- Material families with specific stock sizes, in pieces for boards or linear feet for rolls. Cut boards remove the parent and credit offcuts at proportional value in a single transaction; pickup/return and physical-count reconciliation are traceable.
- Non-staff Inventory Keeper and Production Operator accounts created under Operations → Staff accounts. Accounts cannot access legacy pricing screens, financial reports or Django admin. Do not grant them Django staff/superuser privileges.

### Initial rollout

1. Back up the production Neon database before deployment. Deploy this branch in a staging environment with a separate database, then verify accepted-quote conversion, opening balances, sample issue/cut/return/count, the restricted employee logins, and Excel export.
2. The existing Render build runs `python manage.py migrate`; the operations migration only adds new tables, not rewriting existing quotations. Do not seed demo inventory or new job sales in production.
3. Create exact material families and variants. Use 48 × 96 inches, pcs for a typical 4 × 8 ft board; 54 inches, linear ft for a 4.5 ft roll. Actual sizes/costs must be checked. Use distinct offcut SKUs; a keeper can register a zero-qty offcut SKU while the cut transaction creates its stock.
4. Inventory opening stock: post verified physical counts and historical landed cost using opening receipts. Do not use a receipt for quantities already entered. Review supplier receipt requests with actual cost, excluding recoverable VAT where applicable.
5. Create one restricted account per person; share passwords privately and use the system admin for resets if needed. The keeper logs each stock movement and end-of-day count; the operator logs progress. Managers review discrepancies, allocate sales, post other actual costs and confirm final closure. Never enter a stock cost again as a non-stock expense.
6. Close jobs only once physically delivered/QC passed and all actual costs/returns are recorded. Cancelled costs are displayed separately. Post corrections before closure; finalized jobs cannot accept additional transactions in this version.
7. Reconcile legacy quote pricing and actual stock costing independently. Shared costs, barcode/roll-level batches, reservations, payment and statutory invoicing, purchase orders, multi-location, automated rate calculation and partial deliveries are a later phase.

Run regression tests locally:

```bash
python manage.py collectstatic --noinput
python manage.py test --noinput
python manage.py makemigrations --check --dry-run
```

To accelerate first-day stock setup, management can download and fill the Bulk opening stock Excel template. Validate it before posting. Imports are transactional, reject existing SKU codes, and never overwrite balances. Example rows are on a separate sheet and are not imported.

### Supplier purchase prices and quotation cost synchronization

Inventory & prices now separates **latest supplier purchase price** from **weighted-average inventory value**. An inventory keeper can enter the cost of one full sheet, full roll (including the supplier's full length in feet), piece or other stock unit, plus the VAT basis and source reference. The review screen shows the exact conversion before posting and warns about large changes. Optionally enter the number of units delivered to create a pending receipt request at the reported invoice total; management still verifies the quantity and actual valuation before posting.

Management must connect each exact full purchasable stock size to its matching quotation cost item once using **Quotation connection**. There is only one stock price source per quotation cost item. An unconnected purchase price is recorded without changing quotation costs. Never link an offcut or a different grade, thickness or width. A 48 × 96 inch board at ₱900 costs ₱28.1250/sq.ft.; a 54-inch-wide × 164-foot roll at ₱3,800 costs ₱5.1491/sq.ft. Use the same VAT basis as the connected cost item. For consumables, only directly compatible units may be connected; ink per-liter to per-square-foot coverage requires a separately measured recipe, not a guessed conversion.

On confirmation, only the linked material **unit cost** is updated. Walk-in, tie-up, minimum selling prices, saved quotation totals and cost breakdowns, job allocations, and historical stock valuations are not repriced. The existing quote edit form keeps saved material rates unless an admin explicitly refreshes the cost snapshot or changes the product. New lines and quick estimates use the current cost. Price changes and syncs retain their source reference, time, employee and previous/new rate. Cost links and changes are reviewed, stale confirmations are rejected, and connection settings are manager-only.

The admin dashboard's monthly line chart has two separate views: accepted quotation sales/estimated costs by quotation date, and delivered job sales/actual costs by delivery date. It excludes draft/test/rejected quotations from sales, never adds accepted quotations and delivered jobs together, excludes VAT, and refreshes once a minute while open. Exact totals are shown separately from the plotted values; individual job/quotation costs stay available on their respective detail screens.
