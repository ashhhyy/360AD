"""Monthly non-overlapping sales/cost sources for the management dashboard."""
import calendar
from datetime import date
from decimal import Decimal

from django.db.models import Count, Sum
from django.db.models.functions import ExtractMonth
from django.utils import timezone

from .models import Quotation, QuotationItem, QuotationAdditionalCost
from .services import money
from operations.models import Job, JobAllocation, StockMove, ActualExpense

ZERO=Decimal("0")


def available_years():
    now=timezone.localdate().year
    years={now,now-1}
    years.update(d.year for d in Quotation.objects.filter(status=Quotation.Status.ACCEPTED).dates("quotation_date","year"))
    years.update(d.year for d in Job.objects.filter(status=Job.Status.DELIVERED,delivered_date__isnull=False).dates("delivered_date","year"))
    return sorted(years,reverse=True)


def selection(params):
    now=timezone.localdate()
    try:
        year=int(params.get("year",now.year))
        if year<1900 or year>now.year+1:
            raise ValueError
    except (TypeError,ValueError):
        year=now.year
    mode=params.get("mode","accepted")
    if mode not in {"accepted","delivered"}:
        mode="accepted"
    return year,mode


def monthly_project_trend(year,mode):
    """Use quotation date and saved snapshots for accepted quotations, or delivery
    date and actual job costs for delivered jobs. Never sum the two sources.
    Separate aggregate queries avoid multiplying totals through one-to-many joins.
    """
    start,end=date(year,1,1),date(year+1,1,1)
    now=timezone.localdate()
    months={m:{"month":calendar.month_abbr[m],"sales":ZERO,"cost":ZERO,"count":0}
            for m in range(1,13)}
    if mode=="accepted":
        quotes=Quotation.objects.filter(status=Quotation.Status.ACCEPTED,quotation_date__gte=start,quotation_date__lt=end)
        for row in quotes.annotate(month=ExtractMonth("quotation_date")).values("month").annotate(count=Count("pk")).order_by():
            months[row["month"]]["count"]=row["count"]
        for row in QuotationItem.objects.filter(quotation__in=quotes).annotate(month=ExtractMonth("quotation__quotation_date")).values("month").annotate(sales=Sum("selling_total"),cost=Sum("cost_total")).order_by():
            months[row["month"]]["sales"]=row["sales"] or ZERO
            months[row["month"]]["cost"]=row["cost"] or ZERO
        for row in QuotationAdditionalCost.objects.filter(quotation__in=quotes).annotate(month=ExtractMonth("quotation__quotation_date")).values("month").annotate(cost=Sum("amount")).order_by():
            months[row["month"]]["cost"]+=row["cost"] or ZERO
    else:
        jobs=Job.objects.filter(status=Job.Status.DELIVERED,delivered_date__gte=start,delivered_date__lt=end)
        job_month={pk:d.month for pk,d in jobs.values_list("pk","delivered_date")}
        for m in job_month.values():
            months[m]["count"]+=1
        for row in JobAllocation.objects.filter(job__in=jobs).values("job_id").annotate(sales=Sum("sales")).order_by():
            months[job_month[row["job_id"]]]["sales"]+=row["sales"] or ZERO
        # Match Operations report: round each job/department's net material + expense
        # cost to cents, then sum, rather than recomputing live supplier rates.
        actual={}
        for row in StockMove.objects.filter(job__in=jobs).values("job_id","department").annotate(value=Sum("value")).order_by():
            key=(row["job_id"],row["department"])
            actual[key]=-(row["value"] or ZERO)
        for row in ActualExpense.objects.filter(job__in=jobs).values("job_id","department").annotate(value=Sum("amount")).order_by():
            key=(row["job_id"],row["department"])
            actual[key]=actual.get(key,ZERO)+(row["value"] or ZERO)
        for (job_id,_),total in actual.items():
            months[job_month[job_id]]["cost"]+=money(total)
    rows=[]
    for m,row in months.items():
        future=(year,m)>(now.year,now.month)
        # Future months with an intentional accepted/delivered date still display
        # the recorded data; otherwise leave future points unplotted.
        has_record=bool(row["count"] or row["sales"] or row["cost"])
        rows.append({"month":row["month"],"sales":str(money(row["sales"])),"cost":str(money(row["cost"])),
                     "count":row["count"],"future":future and not has_record})
    total_sales=money(sum((r["sales"] for r in months.values()),ZERO))
    total_cost=money(sum((r["cost"] for r in months.values()),ZERO))
    return {"year":year,"mode":mode,"months":rows,"total_sales":str(total_sales),"total_cost":str(total_cost),
            "profit":str(money(total_sales-total_cost)),"count":sum(r["count"] for r in months.values()),
            "updated":timezone.localtime().strftime("%b %d, %Y %I:%M %p")}
