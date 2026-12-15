from decimal import Decimal as D
from io import BytesIO

from django.contrib.auth.models import Group, User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from .access import INVENTORY
from .models import Material, StockItem, StockMove, CountObservation
from . import inventory_counts, services


class InventoryWorkbookTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user('count-manager', password='test', is_staff=True)
        self.keeper = User.objects.create_user('count-keeper', password='test')
        self.keeper.groups.add(Group.objects.get_or_create(name=INVENTORY)[0])

    def upload(self, rows, tab='Printing Media'):
        wb = inventory_counts.template()
        # Use a fresh count sheet: template may already contain existing catalog items.
        ws = wb[tab]
        if ws.max_row > 6:
            ws.delete_rows(7, ws.max_row-6)
        for n, row in enumerate(rows, 7):
            for col, value in enumerate(row, 2):
                ws.cell(n, col, value)
        stream = BytesIO(); wb.save(stream)
        return SimpleUploadedFile('count.xlsx', stream.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def row(self, *, count=1.25, factor=100, cost=500, code='ROLL-45'):
        return [code,'Vinyl sticker gloss','4.5 ft wide','roll',count,None,None,None,'Counted','ROLL',54,None,'FT',factor,cost,'Production']

    def test_create_then_reconcile_without_duplicate(self):
        rows = inventory_counts.parse(self.upload([self.row()]))
        ready, skipped, state = inventory_counts.plan(rows)
        self.assertEqual((len(ready),len(skipped)),(1,0))
        self.assertEqual(ready[0]['counted'], D('125'))
        inventory_counts.post(rows,state,self.manager)
        item=StockItem.objects.get(code='ROLL-45')
        self.assertEqual(item.quantity,D('125'));self.assertEqual(item.value,D('500'))
        rows = inventory_counts.parse(self.upload([self.row(count=.75,cost=None)]))
        ready, skipped, state = inventory_counts.plan(rows)
        inventory_counts.post(rows,state,self.manager)
        item.refresh_from_db()
        self.assertEqual(item.quantity,D('75'));self.assertEqual(item.value,D('300'))
        self.assertEqual(StockItem.objects.count(),1)
        self.assertEqual(StockMove.objects.filter(item=item,kind=StockMove.Kind.ADJUST).count(),1)
        self.assertTrue(CountObservation.objects.get(item=item).adjusted)

    def test_missing_fields_skip_and_real_zero(self):
        rows=inventory_counts.parse(self.upload([self.row(count=None),self.row(code='MISSING-FACTOR',factor=None),self.row(code='MISSING-COST',cost=None)]))
        ready,skipped,state=inventory_counts.plan(rows)
        self.assertEqual(len(ready),0);self.assertEqual(len(skipped),3)
        rows=inventory_counts.parse(self.upload([self.row(count=0,factor=None,cost=None)]))
        ready,skipped,state=inventory_counts.plan(rows)
        inventory_counts.post(rows,state,self.manager)
        self.assertEqual(StockItem.objects.get(code='ROLL-45').quantity,D('0'))
        self.assertEqual(StockMove.objects.count(),0)

    def test_stale_preview_rejects_post(self):
        rows=inventory_counts.parse(self.upload([self.row()]))
        _,_,state=inventory_counts.plan(rows);inventory_counts.post(rows,state,self.manager)
        item=StockItem.objects.get(code='ROLL-45')
        rows=inventory_counts.parse(self.upload([self.row(count=1,cost=None)]))
        _,_,state=inventory_counts.plan(rows)
        services.receipt(item,D('1'),D('4'),self.manager,'New delivery')
        with self.assertRaises(ValidationError): inventory_counts.post(rows,state,self.manager)
        item.refresh_from_db();self.assertEqual(item.quantity,D('126'))

    def test_upload_permission_and_confirmation(self):
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.get(reverse('ops_count_template')).status_code,200)
        self.assertEqual(self.client.get(reverse('ops_count_upload')).status_code,403)
        self.client.force_login(self.manager)
        url=reverse('ops_count_upload')
        response=self.client.post(url,{'workbook':self.upload([self.row()]),'action':'validate'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(StockItem.objects.count(),0)
        token=response.context['token'];self.assertTrue(token)
        response=self.client.post(url,{'token':token,'action':'confirm'})
        self.assertRedirects(response,reverse('ops_inventory'))
        self.assertEqual(StockItem.objects.get(code='ROLL-45').quantity,D('125'))

    def test_duplicate_code_rejected(self):
        with self.assertRaises(ValidationError):
            inventory_counts.parse(self.upload([self.row(),self.row(code='roll-45')]))
