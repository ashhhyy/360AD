from decimal import Decimal as D
from datetime import date
from io import BytesIO

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from core.models import Quotation, Client, Product, QuotationItem
from .models import Department, Job, JobAllocation, Material, StockItem, StockMove, ReceiptRequest, CountObservation, ActualExpense
from .access import INVENTORY, PRODUCTION
from . import services

P, F, O = Department.PRINT, Department.FAB, Department.OTHER


class OperationsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager = User.objects.create_user("owner", password="test-password", is_staff=True)
        cls.keeper = User.objects.create_user("keeper", password="test-password")
        cls.operator = User.objects.create_user("operator", password="test-password")
        cls.keeper.groups.add(Group.objects.create(name=INVENTORY))
        cls.operator.groups.add(Group.objects.create(name=PRODUCTION))
        cls.outsider = User.objects.create_user("outsider", password="test-password")
        cls.job = Job.objects.create(client_name="Client", project="Mixed signage", created_by=cls.manager)
        JobAllocation.objects.bulk_create([JobAllocation(job=cls.job, department=P, sales=1000, estimate=300),
                                          JobAllocation(job=cls.job, department=F, sales=2000, estimate=900),
                                          JobAllocation(job=cls.job, department=O, sales=0, estimate=0)])
        board = Material.objects.create(name="Sintra 3 mm white", kind=Material.Kind.BOARD)
        cls.sheet = StockItem.objects.create(material=board, code="BOARD", label="Full sheet", width_in=48, length_in=96)
        cls.half = StockItem.objects.create(material=board, code="HALF", label="Half sheet", width_in=48, length_in=48)
        cls.quarter = StockItem.objects.create(material=board, code="QTR", label="Quarter sheet", width_in=24, length_in=48)
        roll = Material.objects.create(name="13 oz tarp", kind=Material.Kind.ROLL)
        cls.roll = StockItem.objects.create(material=roll, code="TARP-54", label="4.5 ft roll", width_in=54, unit=StockItem.Unit.FEET)

    def receive(self):
        services.receipt(self.sheet, D(10), D(4000), self.manager, "Opening")
        services.receipt(self.roll, D(164), D(3800), self.manager, "Opening")

    def test_keeper_permissions_and_no_money_leak(self):
        self.receive()
        self.client.force_login(self.keeper)
        for name in ["ops_inventory", "ops_home", "ops_jobs", "ops_issue", "ops_cut", "ops_count", "ops_receipts", "ops_moves", "ops_offcut_create"]:
            res = self.client.get(reverse(name))
            self.assertEqual(res.status_code, 200, name)
        self.assertNotContains(self.client.get(reverse("ops_inventory")), "₱")
        self.assertNotContains(self.client.get(reverse("ops_job_detail", args=[self.job.pk])), "₱")
        for name in ["ops_export", "ops_receipt", "ops_job_create", "ops_users", "ops_material_create"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 403, name)
        self.assertEqual(self.client.get(reverse("quotation_list")).status_code, 302)
        self.assertEqual(self.client.post(reverse("ops_job_status", args=[self.job.pk]), {"status":"DELIVERED","note":"x"}).status_code, 403)

    def test_operator_and_login(self):
        self.client.post(reverse("login"), {"username": "operator", "password": "test-password"})
        self.assertEqual(self.client.get(reverse("ops_jobs")).status_code, 200)
        self.assertEqual(self.client.get(reverse("ops_inventory")).status_code, 403)
        self.assertRedirects(self.client.post(reverse("ops_job_status", args=[self.job.pk]), {"status":"WORK","note":"Started"}), reverse("ops_job_detail", args=[self.job.pk]))
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.WORK)
        response = self.client.post(reverse("ops_job_status", args=[self.job.pk]), {"status":"DELIVERED","note":"x","close_confirmed":"on"})
        self.assertEqual(response.status_code, 200)
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.WORK)

    def test_other_user_denied(self):
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(reverse("ops_home")).status_code, 403)

    def test_shell_pages_manager(self):
        self.client.force_login(self.manager)
        for name in ["ops_home","ops_jobs","ops_job_create","ops_inventory","ops_material_create","ops_stock_create","ops_receipt","ops_receipt_request","ops_issue","ops_return","ops_scrap","ops_cut","ops_counts","ops_count","ops_moves","ops_users","ops_user_create","ops_receipts"]:
            self.assertEqual(self.client.get(reverse(name)).status_code, 200, name)
        self.assertEqual(self.client.get(reverse("ops_job_detail", args=[self.job.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("ops_expense", args=[self.job.pk])).status_code, 200)

    def test_cut_conserves_stock_and_value(self):
        self.receive()
        services.cut(self.sheet, D(1), [(self.half,D(1)),(self.quarter,D(1))], self.job, F, D(6), self.keeper, "Job cut")
        self.sheet.refresh_from_db()
        self.half.refresh_from_db()
        self.quarter.refresh_from_db()
        self.assertEqual(self.sheet.quantity, D(9))
        self.assertEqual(self.half.quantity, D(1))
        self.assertEqual(self.half.value, D(200))
        self.assertEqual(self.quarter.value, D(100))
        self.assertEqual(self.job.stock_moves.get(kind="CUT_IN").waste_sqft, D(2))
        self.assertEqual(services.job_totals(self.job)[F]["material"], D(100))
        self.assertEqual(self.sheet.value+self.half.value+self.quarter.value, D(3900))

    def test_invalid_cut_rolls_back(self):
        self.receive()
        with self.assertRaises(ValidationError):
            services.cut(self.sheet, D(1), [(self.half,D(3))], self.job, F, D(0), self.keeper, "Impossible")
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity, D(10))
        self.assertFalse(self.job.stock_moves.exists())

    def test_roll_issue_returns_and_prevents_negative(self):
        self.receive()
        move = services.issue(self.roll, D(10), self.job, P, self.keeper, "Print run", D(2))
        with self.assertRaises(ValidationError):
            services.issue(self.roll, D(1000), self.job, P, self.keeper, "Too much")
        self.assertEqual(move.waste_sqft, D(9))
        self.assertEqual(move.waste_quantity, D(2))
        services.return_issue(move, D(3), self.keeper, "Unused")
        with self.assertRaises(ValidationError):
            services.return_issue(move, D(6), self.keeper, "Excess return")
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.quantity, D(157))
        self.assertGreater(services.job_totals(self.job)[P]["material"], 0)

    def test_receipt_keeper_request_manager_price(self):
        self.client.force_login(self.keeper)
        res = self.client.post(reverse("ops_receipt_request"), {"item": self.sheet.pk,"quantity":"3","reference":"DR-XYZ"})
        self.assertRedirects(res, reverse("ops_receipts"))
        r = ReceiptRequest.objects.get()
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity, 0)
        self.assertEqual(self.client.post(reverse("ops_approve_receipt",args=[r.pk]),{"total_cost":"1200"}).status_code,403)
        self.client.force_login(self.manager)
        self.assertRedirects(self.client.post(reverse("ops_approve_receipt",args=[r.pk]),{"total_cost":"1200"}),reverse("ops_receipts"))
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity,D(3))
        self.assertEqual(self.sheet.value,D(1200))
        self.client.post(reverse("ops_approve_receipt",args=[r.pk]),{"total_cost":"1200"})
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity,D(3))

    def test_count_review_stale_and_approval(self):
        self.receive()
        obs=services.record_count(self.sheet,D(8),self.keeper,"Counted")
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity,D(10))
        services.reconcile_count(obs,self.manager,approve=True)
        self.sheet.refresh_from_db()
        self.assertEqual(self.sheet.quantity,D(8))
        self.assertEqual(self.sheet.value,D(3200))
        obs2=services.record_count(self.sheet,D(7),self.keeper,"Counted")
        services.issue(self.sheet,D(1),self.job,F,self.keeper,"Job")
        with self.assertRaises(ValidationError):
            services.reconcile_count(obs2,self.manager,approve=True)

    def test_close_and_reports(self):
        self.receive()
        services.issue(self.sheet,D(1),self.job,F,self.keeper,"Material")
        e = services.add_expense(self.job,P,ActualExpense.Kind.LABOR,"Labor",D(100),self.manager)
        services.reverse_expense(e,self.manager,"Wrong entry")
        services.add_expense(self.job,P,ActualExpense.Kind.LABOR,"Correct labor",D(150),self.manager)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("ops_home")), "Open booked sales")
        services.change_status(self.job,Job.Status.READY,"QC",self.operator,False)
        services.change_status(self.job,Job.Status.DELIVERED,"Delivered",self.manager,True,True)
        with self.assertRaises(ValidationError):
            services.issue(self.sheet,D(1),self.job,F,self.keeper,"Closed")
        workbook=load_workbook(BytesIO(self.client.get(reverse("ops_export")).content),data_only=True)
        rows=list(workbook["Dept performance"].values)
        self.assertEqual(rows[2][1:5], (1000,300,150,850))
        self.assertEqual(rows[3][1:5], (2000,900,400,1600))

    def test_accepted_quote_one_conversion_and_allocations(self):
        client=Client.objects.create(name="Mixed client")
        q=Quotation.objects.create(client=client,project_name="Quote job",created_by=self.manager,status=Quotation.Status.ACCEPTED)
        product=Product.objects.create(name="Banner",pricing_type=Product.PricingType.AREA,walk_in_rate=25,tie_up_rate=20)
        QuotationItem.objects.create(quotation=q,product=product,quantity=1,selling_rate=25,cost_total=800,selling_total=1900)
        self.client.force_login(self.manager)
        url=reverse("ops_job_from_quote",args=[q.pk])
        self.assertEqual(self.client.get(url).status_code,200)
        data={"project":"Quote job","print_sales":"1000","print_estimate":"300","fab_sales":"900","fab_estimate":"500","other_sales":"0","other_estimate":"0"}
        bad=dict(data, print_sales="1001")
        self.assertContains(self.client.post(url,bad),"must add up exactly")
        self.assertFalse(Job.objects.filter(quotation=q).exists())
        self.assertRedirects(self.client.post(url,data),reverse("ops_jobs"))
        job=Job.objects.get(quotation=q)
        self.assertRedirects(self.client.get(url),reverse("ops_job_detail",args=[job.pk]))
        self.assertEqual(job.allocations.count(),3)
        self.assertRedirects(self.client.post(reverse("quotation_delete",args=[q.pk])),reverse("quotation_detail",args=[q.pk]))
        self.assertTrue(Quotation.objects.filter(pk=q.pk).exists())

    def test_offcut_creation_and_employee_role(self):
        self.client.force_login(self.keeper)
        data={"material":self.sheet.material_id,"width_in":"12","length_in":"36","location":"Rack"}
        self.assertRedirects(self.client.post(reverse("ops_offcut_create"),data),reverse("ops_cut"))
        self.assertRedirects(self.client.post(reverse("ops_offcut_create"),dict(data,width_in="36",length_in="12")),reverse("ops_cut"))
        self.assertEqual(StockItem.objects.filter(label="Reusable offcut").count(),1)
        self.client.force_login(self.manager)
        post={"username":"newkeeper","role":INVENTORY,"password1":"Secret-pass-5793","password2":"Secret-pass-5793"}
        self.assertRedirects(self.client.post(reverse("ops_user_create"),post),reverse("ops_users"))
        u=User.objects.get(username="newkeeper")
        self.assertFalse(u.is_staff)
        self.assertTrue(u.groups.filter(name=INVENTORY).exists())

    def test_manager_stock_issue_form(self):
        self.receive()
        self.client.force_login(self.keeper)
        data={"item":self.roll.pk,"quantity":"10","job":self.job.pk,"department":P,"waste_quantity":"2","note":"Print"}
        self.assertRedirects(self.client.post(reverse("ops_issue"),data),reverse("ops_inventory"))
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.quantity,D(154))

    def test_structured_progress_log(self):
        self.client.force_login(self.operator)
        data={"status":"WORK","note":"Batch 1 completed","department":P,"work_center":"Eco-solvent",
              "good_output":"25","rejected_output":"2","output_unit":"pcs","labor_minutes":"120","machine_minutes":"60"}
        self.assertRedirects(self.client.post(reverse("ops_job_status",args=[self.job.pk]),data),reverse("ops_job_detail",args=[self.job.pk]))
        event=self.job.events.first()
        self.assertEqual(event.good_output,D(25))
        self.assertEqual(event.rejected_output,D(2))
        self.assertEqual(event.labor_minutes,120)
        self.assertEqual(event.department,P)
        self.assertEqual(event.machine_minutes,60)

    def test_opening_import_validate_then_post(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from .opening import template, SAMPLES
        wb=template()
        wb["Opening stock"].append(SAMPLES[0])
        b=BytesIO();wb.save(b)
        url=reverse("ops_opening_import")
        upload=lambda: SimpleUploadedFile("stock.xlsx",b.getvalue(),content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.post(url,{"action":"post","workbook":upload()}).status_code,403)
        self.client.force_login(self.manager)
        self.assertContains(self.client.post(url,{"action":"validate","workbook":upload()}),"Validation passed")
        self.assertFalse(StockItem.objects.filter(code=SAMPLES[0][2]).exists())
        self.assertRedirects(self.client.post(url,{"action":"post","workbook":upload()}),reverse("ops_inventory"))
        item=StockItem.objects.get(code=SAMPLES[0][2])
        self.assertEqual(item.quantity,D(10))
        self.assertEqual(item.value,D(4000))
        self.assertContains(self.client.post(url,{"action":"post","workbook":upload()}),"Duplicate or existing SKU")
        self.assertEqual(StockMove.objects.filter(item=item).count(),1)

    def test_cut_form(self):
        self.receive()
        self.client.force_login(self.keeper)
        data={"source":self.sheet.pk,"quantity":"1","job":self.job.pk,"department":F,"used_sqft":"6","note":"Cut",
              "output_1":self.half.pk,"pieces_1":"1","output_2":self.quarter.pk,"pieces_2":"1"}
        self.assertRedirects(self.client.post(reverse("ops_cut"),data),reverse("ops_inventory"))
        self.assertEqual(self.job.stock_moves.count(),3)
