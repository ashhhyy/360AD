from datetime import date
from decimal import Decimal as D
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.models import Client, CostItem, Product, ProductCostComponent, Quotation, QuotationItem, QuotationAdditionalCost
from core.services import recalculate_quotation_item, calculate_quick_item
from .access import INVENTORY, PRODUCTION
from .models import StockItem, Material, StockPriceLink, PurchasePrice, QuoteCostSync, ReceiptRequest, StockMove, Job, JobAllocation, ActualExpense, Department
from . import pricing, services


class InventoryPricingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.manager=User.objects.create_user("pricing-manager",is_staff=True)
        cls.keeper=User.objects.create_user("inventory-keeper")
        cls.keeper.groups.add(Group.objects.create(name=INVENTORY))
        cls.operator=User.objects.create_user("production-person")
        cls.operator.groups.add(Group.objects.create(name=PRODUCTION))
        cls.outsider=User.objects.create_user("outside")
        cls.board_cost=CostItem.objects.create(name="Sintra 3mm",category=CostItem.Category.BOARD,unit=CostItem.Unit.SQFT,unit_cost=D("20.0000"))
        cls.tarp_cost=CostItem.objects.create(name="13 oz tarp",unit=CostItem.Unit.SQFT,unit_cost=D("4.0000"))
        cls.eyelet_cost=CostItem.objects.create(name="Eyelets",category=CostItem.Category.FINISHING,unit=CostItem.Unit.PIECE,unit_cost=D("0.50"))
        cls.board=Material.objects.create(name="Sintra 3mm white",kind=Material.Kind.BOARD,cost_item=cls.board_cost)
        cls.sheet=StockItem.objects.create(material=cls.board,code="SIN3",label="Full sheet",width_in=48,length_in=96)
        cls.offcut=StockItem.objects.create(material=cls.board,code="OFF-SIN3",label="Offcut",width_in=12,length_in=36,is_offcut=True)
        cls.tarp=Material.objects.create(name="13 oz tarp",kind=Material.Kind.ROLL,cost_item=cls.tarp_cost)
        cls.roll=StockItem.objects.create(material=cls.tarp,code="TARP54",label="4.5 ft roll",width_in=54,unit=StockItem.Unit.FEET)
        cls.product=Product.objects.create(name="Sticker on Sintra",pricing_type=Product.PricingType.AREA,walk_in_rate=100,tie_up_rate=80,minimum_price=250,buffer_percent=5)
        ProductCostComponent.objects.create(product=cls.product,cost_item=cls.board_cost,basis=ProductCostComponent.Basis.AREA,usage_quantity=1)
        cls.customer=Client.objects.create(name="Client")
        cls.quote=Quotation.objects.create(client=cls.customer,created_by=cls.manager,status=Quotation.Status.ACCEPTED,quotation_date=date(2026,5,7))
        cls.old=QuotationItem.objects.create(quotation=cls.quote,product=cls.product,selling_rate=100,width=2,height=2,unit="FT",quantity=1)
        recalculate_quotation_item(cls.old)
        StockPriceLink.objects.create(item=cls.sheet,cost_item=cls.board_cost,connected_by=cls.manager)
        StockPriceLink.objects.create(item=cls.roll,cost_item=cls.tarp_cost,connected_by=cls.manager)
        services.receipt(cls.sheet,D(10),D(6400),cls.manager,"Opening")
        services.receipt(cls.roll,D(164),D(2952),cls.manager,"Opening")

    def post(self,item,amount="900",length=None,packages=None,vat=True):
        item.refresh_from_db()
        cost=pricing.linked_cost(item)
        return pricing.post_price(item.pk,self.keeper,amount=D(amount),roll_length_ft=D(length) if length else None,
             vat_inclusive=vat,supplier="Supplier",reference="INV-123",expected_purchase=item.current_purchase_id or 0,
             expected_cost=cost.pk if cost else 0,expected_rate=cost.unit_cost if cost else None,
             received_packages=D(packages) if packages else None)

    def test_sheet_updates_new_cost_never_selling_or_historical_values(self):
        old=self.old
        original_snapshot=list(old.cost_breakdown.values())
        original_total=old.cost_total
        original_selling=old.selling_total
        original_moves=list(self.sheet.moves.values())
        original_value=self.sheet.value # refresh because setUp stock movement updated another instance
        self.sheet.refresh_from_db();original_value=self.sheet.value
        self.post(self.sheet)
        self.board_cost.refresh_from_db();self.product.refresh_from_db();old.refresh_from_db();self.sheet.refresh_from_db()
        self.assertEqual(self.board_cost.unit_cost,D("28.1250"))
        self.assertEqual(self.product.walk_in_rate,D("100.00"))
        self.assertEqual(self.product.tie_up_rate,D("80.00"))
        self.assertEqual(self.product.minimum_price,D("250.00"))
        self.assertEqual(old.cost_total,original_total)
        self.assertEqual(old.selling_total,original_selling)
        self.assertEqual(list(old.cost_breakdown.values()),original_snapshot)
        self.assertEqual(self.sheet.value,original_value)
        self.assertEqual(self.sheet.quantity,D(10))
        self.assertEqual(list(self.sheet.moves.values()),original_moves)
        q=Quotation.objects.create(client=self.customer,created_by=self.manager)
        new=QuotationItem.objects.create(quotation=q,product=self.product,selling_rate=self.product.walk_in_rate,width=2,height=2,unit="FT",quantity=1)
        recalculate_quotation_item(new)
        self.assertEqual(new.cost_breakdown.get(name=self.board_cost.name).unit_cost,D("28.1250"))
        self.assertEqual(new.cost_total,D("118.13"))
        self.assertEqual(new.selling_total,original_selling)
        quick=calculate_quick_item(self.product,customer_type="WALK_IN",width=D(2),height=D(2),quantity=D(1))
        self.assertEqual(quick["cost_total"],new.cost_total)
        self.assertEqual(quick["selling_total"],original_selling)
        self.assertEqual(QuoteCostSync.objects.get().old_rate,D(20))

    def test_roll_conversion_and_priced_delivery(self):
        self.post(self.roll,"3800","164","2")
        self.tarp_cost.refresh_from_db();self.roll.refresh_from_db()
        self.assertEqual(self.tarp_cost.unit_cost,D("5.1491")) # 3800 / (4.5 * 164)
        self.assertEqual(self.roll.quantity,D(164))
        self.assertEqual(self.roll.value,D(2952))
        r=ReceiptRequest.objects.get()
        self.assertEqual(r.quantity,D(328))
        self.assertEqual(r.reported_total_cost,D(7600))
        self.assertEqual(r.actor,self.keeper)
        self.assertIsNone(r.posted_move_id)
        services.receipt(self.roll,r.quantity,r.reported_total_cost,self.manager,r.reference,request=r)
        self.roll.refresh_from_db()
        self.assertEqual(self.roll.quantity,D(492))
        self.assertEqual(self.roll.value,D(10552))
        self.assertEqual(self.tarp_cost.unit_cost,D("5.1491"))
        self.assertEqual(PurchasePrice.objects.count(),1)

    def test_price_changes_with_different_roll_length(self):
        self.post(self.roll,"3800","164")
        self.post(self.roll,"3800","100")
        self.tarp_cost.refresh_from_db()
        self.assertEqual(self.tarp_cost.unit_cost,D("8.4444"))
        self.assertEqual(list(self.roll.purchase_prices.values_list("amount",flat=True)),[D("3800"),D("3800")])
        self.assertEqual(QuoteCostSync.objects.count(),2)

    def test_vat_wrong_unit_invalid_prices_offcuts_and_no_duplicate_links(self):
        for amount,length,vat in [("0","164",True),("3800",None,True),("3800","0",True),("3800","164",False)]:
            with self.assertRaises(ValidationError):
                self.post(self.roll,amount,length,vat=vat)
        with self.assertRaises(ValidationError):
            self.post(self.sheet,"900","164")
        with self.assertRaises(ValidationError):
            self.post(self.offcut)
        with self.assertRaises(ValidationError):
            self.post(self.roll,"3800","164","1.5")
        with self.assertRaises(ValidationError):
            pricing.connect(self.roll.pk,self.board_cost.pk,self.manager,expected_purchase=0,expected_cost=self.tarp_cost.pk,expected_quote_rate=D(20))
        with self.assertRaises(ValidationError):
            pricing.compatible(self.roll,self.eyelet_cost)
        self.assertEqual(PurchasePrice.objects.count(),0)
        self.assertEqual(ReceiptRequest.objects.count(),0)
        self.board_cost.refresh_from_db()
        self.assertEqual(self.board_cost.unit_cost,D(20))

    def test_unconnected_price_and_manager_link(self):
        m=Material.objects.create(name="Eyelets 10mm",kind=Material.Kind.SUPPLY)
        supply=StockItem.objects.create(material=m,code="EYE",label="Eyelets",unit=StockItem.Unit.PIECE)
        self.post(supply,"0.75")
        self.eyelet_cost.refresh_from_db()
        self.assertEqual(self.eyelet_cost.unit_cost,D("0.50"))
        supply.refresh_from_db()
        pricing.connect(supply.pk,self.eyelet_cost.pk,self.manager,expected_purchase=supply.current_purchase_id,expected_cost=0,expected_quote_rate=D("0.50"))
        self.eyelet_cost.refresh_from_db()
        self.assertEqual(self.eyelet_cost.unit_cost,D("0.7500"))
        pricing.disconnect(supply.pk,self.eyelet_cost.pk)
        self.post(supply,"0.80")
        self.eyelet_cost.refresh_from_db()
        self.assertEqual(self.eyelet_cost.unit_cost,D("0.7500"))

    def test_price_review_confirm_auth_replay_and_no_sales_exposure(self):
        self.client.force_login(self.keeper)
        path=reverse("ops_purchase_price",args=[self.sheet.pk])
        response=self.client.get(path)
        self.assertContains(response,"Price for 1 sheet")
        data={"amount":"900","vat_basis":"IN","supplier":"A","reference":"INV","action":"review"}
        review=self.client.post(path,data)
        self.assertContains(review,"Confirm and save price")
        self.assertContains(review,"28.1250")
        token=review.context["token"]
        self.assertEqual(PurchasePrice.objects.count(),0)
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(path,{"action":"confirm","token":token}).status_code,403)
        self.client.force_login(self.keeper)
        self.assertRedirects(self.client.post(path,{"action":"confirm","token":token}),reverse("ops_inventory"))
        self.assertEqual(PurchasePrice.objects.count(),1)
        self.assertRedirects(self.client.post(path,{"action":"confirm","token":token}),path)
        self.assertEqual(PurchasePrice.objects.count(),1)
        inventory=self.client.get(reverse("ops_inventory"))
        self.assertContains(inventory,"₱900.00")
        self.assertContains(inventory,"Connected")
        self.assertNotContains(inventory,"Gross profit")
        self.assertNotContains(inventory,"Walk-In")
        self.assertEqual(self.client.get(reverse("ops_price_link",args=[self.sheet.pk])).status_code,403)
        self.assertEqual(self.client.get(reverse("project_trend")).status_code,302)
        self.assertEqual(self.client.get(reverse("quotation_list")).status_code,302)
        self.assertContains(self.client.get(reverse("ops_purchase_history",args=[self.sheet.pk])),"INV")
        self.assertEqual(self.client.get(reverse("ops_export")).status_code,403)

    def test_management_link_review_no_price_no_change(self):
        self.client.force_login(self.manager)
        material=Material.objects.create(name="Eyelets",kind=Material.Kind.SUPPLY,cost_item=self.eyelet_cost)
        sku=StockItem.objects.create(material=material,code="EYE2",label="New")
        path=reverse("ops_price_link",args=[sku.pk])
        res=self.client.post(path,{"cost_item":self.eyelet_cost.pk,"action":"review"})
        self.assertContains(res,"Confirm cost connection")
        self.assertFalse(StockPriceLink.objects.filter(item=sku).exists())
        self.assertRedirects(self.client.post(path,{"token":res.context["token"],"action":"confirm"}),reverse("ops_inventory"))
        self.eyelet_cost.refresh_from_db()
        self.assertEqual(self.eyelet_cost.unit_cost,D("0.50"))
        self.post(sku,"0.90")
        self.eyelet_cost.refresh_from_db()
        self.assertEqual(self.eyelet_cost.unit_cost,D("0.9000"))

    def test_existing_quote_edit_preserves_rates_even_after_purchase_price_change(self):
        original=self.old.cost_total
        self.post(self.sheet)
        self.client.force_login(self.manager)
        path=reverse("quotation_item_edit",args=[self.old.pk])
        data={"product":self.product.pk,"description":"Corrected description", "width":"2","height":"2","unit":"FT","quantity":"1","selling_rate":"100","other_charges":"0","discount":"0","selling_price_override":""}
        self.assertRedirects(self.client.post(path,data),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.cost_total,original)
        self.assertEqual(self.old.cost_breakdown.get(name=self.board_cost.name).unit_cost,D("20"))
        self.assertRedirects(self.client.post(path,dict(data,quantity="2")),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.cost_total,D(168))
        # Explicit cost refresh changes just the selected line's cost.
        self.assertRedirects(self.client.post(path,dict(data,refresh_current_costs="on")),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.cost_total,D("118.13"))
        self.assertEqual(self.old.selling_total,D(400))
        # Refreshing production cost alone may not apply a newer product minimum.
        self.product.minimum_price=D(999)
        self.product.save(update_fields=["minimum_price"])
        self.assertRedirects(self.client.post(path,dict(data,refresh_current_costs="on")),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.selling_total,D(400))
        self.assertEqual(self.old.minimum_price_snapshot,D(250))

    def test_extra_cost_edit_preserves_original_recipe_rate(self):
        self.post(self.sheet)
        self.client.force_login(self.manager)
        path=reverse("extra_cost_create",args=[self.old.pk])
        self.assertRedirects(self.client.post(path,{"cost_item":self.eyelet_cost.pk,"basis":"FIXED","usage_quantity":"4","notes":""}),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.cost_breakdown.get(name=self.board_cost.name).unit_cost,D("20"))
        self.assertEqual(self.old.cost_total,D("86.10"))
        extra=self.old.extra_costs.get()
        self.eyelet_cost.unit_cost=D(1);self.eyelet_cost.save()
        edit=reverse("extra_cost_edit",args=[extra.pk])
        self.assertRedirects(self.client.post(edit,{"cost_item":self.eyelet_cost.pk,"basis":"FIXED","usage_quantity":"5","notes":""}),reverse("quotation_detail",args=[self.quote.pk]))
        self.old.refresh_from_db()
        self.assertEqual(self.old.cost_breakdown.get(name=self.eyelet_cost.name).unit_cost,D("0.5"))
        self.assertEqual(self.old.cost_total,D("86.63"))

    def test_receipt_reports_total_without_granting_post_right(self):
        self.client.force_login(self.keeper)
        self.assertRedirects(self.client.post(reverse("ops_receipt_request"),{"item":self.sheet.pk,"quantity":"2","reference":"DR","reported_total_cost":"1750.50"}),reverse("ops_receipts"))
        r=ReceiptRequest.objects.get()
        self.assertEqual(r.reported_total_cost,D("1750.50"))
        self.assertEqual(self.client.get(reverse("ops_approve_receipt",args=[r.pk])).status_code,403)
        self.client.force_login(self.manager)
        res=self.client.get(reverse("ops_approve_receipt",args=[r.pk]))
        self.assertEqual(res.context["form"].initial["total_cost"],D("1750.50"))

    def test_price_and_stock_can_be_filtered(self):
        self.post(self.sheet)
        self.client.force_login(self.keeper)
        r=self.client.get(reverse("ops_inventory"),{"category":"boards"})
        self.assertContains(r,"Sintra 3mm")
        self.assertNotContains(r,"TARP54")
        r=self.client.get(reverse("ops_inventory"),{"category":"offcuts"})
        self.assertContains(r,"OFF-SIN3")
        self.assertNotContains(r,"SIN3 ·")

    def test_cost_item_form_cannot_override_linked_basis_or_value(self):
        self.client.force_login(self.manager)
        path=reverse("cost_item_edit",args=[self.board_cost.pk])
        response=self.client.get(path)
        for f in ["unit_cost","unit","vat_inclusive","category","active"]:
            self.assertTrue(response.context["form"].fields[f].disabled)

    def test_monthly_chart_accepted_vs_actual_without_double_counting(self):
        # Another quote line and two custom costs must not multiply sums.
        QuotationItem.objects.create(quotation=self.quote,product=self.product,quantity=1,selling_rate=1,selling_total=600,cost_total=300)
        for value in [10,20]:
            QuotationAdditionalCost.objects.create(quotation=self.quote,name="Extra",amount=value,created_by=self.manager)
        draft=Quotation.objects.create(client=self.customer,created_by=self.manager,status=Quotation.Status.DRAFT,quotation_date=date(2026,5,8))
        QuotationItem.objects.create(quotation=draft,product=self.product,quantity=1,selling_rate=1,selling_total=9999,cost_total=8888)
        job=Job.objects.create(quotation=self.quote,client_name="Client",project="Delivered",created_by=self.manager)
        JobAllocation.objects.create(job=job,department=Department.PRINT,sales=400,estimate=100)
        JobAllocation.objects.create(job=job,department=Department.FAB,sales=600,estimate=200)
        services.issue(self.sheet,D(1),job,Department.FAB,self.keeper,"Material")
        expense=services.add_expense(job,Department.PRINT,ActualExpense.Kind.LABOR,"Labor",D("120.15"),self.manager)
        services.reverse_expense(expense,self.manager,"Reversal")
        services.add_expense(job,Department.PRINT,ActualExpense.Kind.LABOR,"Correct labor",D("100.25"),self.manager)
        services.change_status(job,Job.Status.READY,"QC",self.manager,True)
        services.change_status(job,Job.Status.DELIVERED,"Delivered",self.manager,True,True)
        Job.objects.filter(pk=job.pk).update(delivered_date=date(2026,6,1))
        self.client.force_login(self.manager)
        page=self.client.get(reverse("dashboard"))
        self.assertContains(page,"Monthly project cost &amp; sales")
        self.assertNotContains(page,"Project workspace")
        r=self.client.get(reverse("project_trend"),{"year":2026,"mode":"accepted"}).json()
        self.assertEqual(r["months"][4]["sales"],"1000.00")
        self.assertEqual(r["months"][4]["cost"],"414.00")
        self.assertEqual(r["months"][4]["count"],1)
        self.assertEqual(r["months"][5]["sales"],"0.00")
        actual=self.client.get(reverse("project_trend"),{"year":2026,"mode":"delivered"}).json()
        self.assertEqual(actual["months"][5]["sales"],"1000.00")
        self.assertEqual(actual["months"][5]["cost"],"740.25")
        self.assertEqual(actual["months"][5]["count"],1)
        self.assertEqual(actual["months"][4]["sales"],"0.00")
