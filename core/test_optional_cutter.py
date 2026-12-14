from decimal import Decimal as D
from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from .models import Client, CostItem, Product, Quotation, QuotationItem, QuotationItemExtraCost, ProductCostComponent
from .services import recalculate_quotation_item, capture_saved_costs, calculate_quick_item


class CutterPlotterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_360ad", verbosity=0)
        cls.admin = User.objects.create_user("cutter-admin", is_staff=True)
        cls.quote = Quotation.objects.create(client=Client.objects.get(name="Walk-In Customer"), created_by=cls.admin)
        cls.tarp = Product.objects.get(name="Tarpaulin")
        cls.cutter = CostItem.objects.get(name="Cutter Plotter – Area")
        cls.shirt = Product.objects.get(name="Tshirt 1 side A4 DTF Print")

    def form_data(self, **kwargs):
        data = {"product": self.tarp.pk, "width":"1.5", "height":"3", "unit":"FT", "quantity":"1",
                "selling_rate":"25", "other_charges":"0", "discount":"0", "selling_price_override":"",
                "description":"", "plotter_choice_present":"1"}
        data.update(kwargs)
        return data

    def add_item(self, checked=False):
        self.client.force_login(self.admin)
        data = self.form_data()
        if checked:
            data["include_cutter_plotter"]="on"
        self.assertRedirects(self.client.post(reverse("quotation_item_create",args=[self.quote.pk]), data),
                             reverse("quotation_detail",args=[self.quote.pk]))
        return self.quote.items.latest("pk")

    def test_unchecked_new_item_and_quick_estimate_omit_cutter(self):
        self.client.force_login(self.admin)
        add_form=self.client.get(reverse("quotation_item_create",args=[self.quote.pk]))
        self.assertContains(add_form,"Include cutter plotter cost")
        self.assertFalse(add_form.context["form"]["include_cutter_plotter"].value())
        item=self.add_item()
        self.assertFalse(item.include_cutter_plotter)
        self.assertFalse(item.cost_breakdown.filter(is_cutter_plotter=True).exists())
        self.assertFalse(item.cost_breakdown.filter(name=self.cutter.name).exists())
        self.assertEqual(item.cost_total,D("33.55"))
        self.assertEqual(item.selling_total,D("112.50"))
        quick=calculate_quick_item(self.tarp,customer_type="WALK_IN",width=D("1.5"),height=D(3))
        self.assertEqual(quick["cost_total"],item.cost_total)
        self.assertEqual(quick["selling_total"],item.selling_total)

    def test_checked_item_matches_full_cost_and_buffer(self):
        item=self.add_item(checked=True)
        self.assertTrue(item.include_cutter_plotter)
        self.assertEqual(item.cost_breakdown.get(is_cutter_plotter=True).total_cost,D("4.50"))
        self.assertEqual(item.cost_total,D("38.27"))
        self.assertEqual(item.selling_total,D("112.50"))
        self.assertEqual(item.cost_breakdown.get(basis="Percentage of itemized costs").total_cost,D("1.82"))

    def test_api_checkbox_boolean(self):
        self.client.force_login(self.admin)
        path=reverse("quick_calculator_preview")
        payload={"product_id":self.tarp.pk,"customer_type":"WALK_IN","width":"1.5","height":"3","unit":"FT","quantity":"1"}
        without=self.client.post(path,payload,content_type="application/json").json()
        self.assertEqual(D(str(without["cost_total"])),D("33.55"))
        self.assertFalse(any(row["name"]==self.cutter.name for row in without["breakdown"]))
        with_=self.client.post(path,dict(payload,include_cutter_plotter=True),content_type="application/json").json()
        self.assertEqual(D(str(with_["cost_total"])),D("38.27"))
        self.assertEqual(with_["selling_total"],without["selling_total"])
        self.assertEqual(self.client.post(path,dict(payload,include_cutter_plotter="false"),content_type="application/json").status_code,400)

    def test_existing_checked_quote_stays_checked_and_uses_saved_rate(self):
        item=self.add_item(checked=True)
        self.cutter.unit_cost=D("9"); self.cutter.save()
        path=reverse("quotation_item_edit",args=[item.pk])
        form=self.client.get(path).context["form"]
        self.assertTrue(form["include_cutter_plotter"].value())
        self.assertRedirects(self.client.post(path,self.form_data(description="Edit description", include_cutter_plotter="on")),reverse("quotation_detail",args=[self.quote.pk]))
        item.refresh_from_db()
        self.assertEqual(item.cost_total,D("38.27"))
        self.assertEqual(item.cost_breakdown.get(is_cutter_plotter=True).unit_cost,D("1"))
        # An old form opened before the checkbox was introduced must not remove it.
        stale=self.form_data(description="Stale edit")
        stale.pop("plotter_choice_present")
        self.assertRedirects(self.client.post(path,stale),reverse("quotation_detail",args=[self.quote.pk]))
        item.refresh_from_db()
        self.assertTrue(item.include_cutter_plotter)
        self.assertEqual(item.cost_total,D("38.27"))

    def test_toggling_existing_item_keeps_other_saved_material_rates(self):
        item=self.add_item()
        original_media=item.cost_breakdown.get(name="Banner 10oz Tarpaulin").unit_cost
        media=CostItem.objects.get(name="Banner 10oz Tarpaulin")
        media.unit_cost=D("100");media.save()
        self.cutter.unit_cost=D("2");self.cutter.save()
        path=reverse("quotation_item_edit",args=[item.pk])
        self.assertRedirects(self.client.post(path,self.form_data(include_cutter_plotter="on")),reverse("quotation_detail",args=[self.quote.pk]))
        item.refresh_from_db()
        self.assertEqual(item.cost_breakdown.get(name=media.name).unit_cost,original_media)
        self.assertEqual(item.cost_breakdown.get(is_cutter_plotter=True).unit_cost,D("2"))
        self.assertEqual(item.cost_total,D("43.00"))
        self.assertRedirects(self.client.post(path,self.form_data()),reverse("quotation_detail",args=[self.quote.pk]))
        item.refresh_from_db()
        self.assertFalse(item.include_cutter_plotter)
        self.assertFalse(item.cost_breakdown.filter(is_cutter_plotter=True).exists())
        self.assertEqual(item.cost_total,D("33.55"))
        self.assertEqual(item.selling_total,D("112.50"))

    def test_missing_cutter_recipe_is_not_silently_charged(self):
        self.client.force_login(self.admin)
        response=self.client.post(reverse("quotation_item_create",args=[self.quote.pk]),
            self.form_data(product=self.shirt.pk,include_cutter_plotter="on"))
        self.assertEqual(response.status_code,200)
        self.assertIn("include_cutter_plotter",response.context["form"].errors)
        self.assertFalse(self.quote.items.exists())
        response=self.client.post(reverse("quick_calculator_preview"),data={
            "product_id":self.shirt.pk,"quantity":"1","include_cutter_plotter":True},content_type="application/json")
        self.assertEqual(response.status_code,400)
        self.assertIn("no configured cutter plotter",response.json()["error"])

    def test_explicit_extra_not_removed_when_recipe_unchecked(self):
        item=self.add_item()
        saved=capture_saved_costs(item)
        extra=QuotationItemExtraCost.objects.create(quotation_item=item,cost_item=self.cutter,basis=ProductCostComponent.Basis.FIXED,usage_quantity=2)
        recalculate_quotation_item(item,saved=saved)
        item.refresh_from_db()
        self.assertFalse(item.include_cutter_plotter)
        row=item.cost_breakdown.get(name=self.cutter.name)
        self.assertTrue(row.basis.startswith("Job-specific:"))
        self.assertEqual(row.total_cost,D("2.00"))
        self.assertEqual(item.cost_total,D("35.65"))

    def test_migration_preserves_existing_costs_and_infers_checkbox(self):
        included=self.add_item(checked=True)
        excluded=self.add_item()
        included_cost=included.cost_total
        snapshot=included.cost_breakdown.get(is_cutter_plotter=True)
        snapshot_amount=snapshot.total_cost
        # Simulate the newly-added Boolean fields at their initial migration defaults.
        CostItem.objects.filter(pk=self.cutter.pk).update(is_cutter_plotter=False)
        included.cost_breakdown.update(is_cutter_plotter=False)
        QuotationItem.objects.filter(pk=included.pk).update(include_cutter_plotter=False)
        migration=import_module("core.migrations.0009_costitem_is_cutter_plotter_and_more")
        migration.preserve_saved_cutter_selection(apps, SimpleNamespace(connection=connection))
        included.refresh_from_db(); excluded.refresh_from_db(); snapshot.refresh_from_db(); self.cutter.refresh_from_db()
        self.assertTrue(self.cutter.is_cutter_plotter)
        self.assertTrue(included.include_cutter_plotter)
        self.assertFalse(excluded.include_cutter_plotter)
        self.assertTrue(snapshot.is_cutter_plotter)
        self.assertEqual(included.cost_total,included_cost)
        self.assertEqual(snapshot.total_cost,snapshot_amount)
