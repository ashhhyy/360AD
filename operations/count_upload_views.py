from io import BytesIO

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.http import HttpResponse
from django.shortcuts import redirect, render

from .access import allowed, can_inventory, is_manager
from . import inventory_counts

SALT = 'operations.inventory-count-preview.v1'


class CountUploadForm(forms.Form):
    workbook = forms.FileField(label='Inventory count workbook (.xlsx)', widget=forms.ClearableFileInput(attrs={'accept': '.xlsx'}))


@allowed(can_inventory)
def count_template(request):
    wb = inventory_counts.template()
    output = BytesIO()
    wb.save(output)
    response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="360AD-inventory-count.xlsx"'
    return response


@allowed(is_manager)
def count_upload(request):
    form = CountUploadForm(request.POST or None, request.FILES or None)
    ready, skipped, token = [], [], ''
    if request.method == 'POST':
        if request.POST.get('action') == 'confirm':
            form = CountUploadForm()
            try:
                preview = signing.loads(request.POST.get('token', ''), salt=SALT, max_age=20*60)
                if preview['actor'] != request.user.pk:
                    raise signing.BadSignature('Wrong user.')
                posted, ignored = inventory_counts.post(preview['rows'], preview['state'], request.user)
            except signing.BadSignature:
                messages.error(request, 'The preview expired or is invalid. Upload the workbook again.')
            except ValidationError as exc:
                for message in exc.messages:
                    messages.error(request, message)
            except IntegrityError:
                messages.error(request, 'A conflicting stock record changed. Nothing was posted; validate again.')
            else:
                messages.success(request, f'Posted {posted} verified count rows. {ignored} unverified rows were skipped. Stock movements and prices remain separate.')
                return redirect('ops_inventory')
        elif form.is_valid():
            try:
                rows = inventory_counts.parse(form.cleaned_data['workbook'])
                ready, skipped, state = inventory_counts.plan(rows)
                if ready:
                    token = signing.dumps({'actor':request.user.pk, 'rows':rows, 'state':state}, salt=SALT, compress=True)
            except ValidationError as exc:
                form.add_error(None, exc)
    return render(request, 'operations/count_upload.html', {'form':form,'ready':ready,'skipped':skipped,'token':token})
