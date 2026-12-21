import hashlib
import json
import uuid
import csv
from zipfile import BadZipFile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from decimal import Decimal
from django import forms
from django.db import transaction
from django.db.models import Q,F,Sum,Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404,render
from django.utils import timezone
from .models import InventoryProduct,InventoryStock,StockMovement,ProductCategory,Sale,SaleItem,Customer,Employee,Project,Inquiry,CustomerActivity
from .workspace_api import endpoint,body,integer,paginate,filtered_branch,dates,InvalidRequest,valid
from .workspace_exports import export_response
from .workspace_imports import tabular_rows
from .inventory_service import decimal,prepare_bill,save_bill


def product_data(row,scope,branch=None):
    if not hasattr(scope,'_inventory_branch_ids'):scope._inventory_branch_ids=set(scope.branches.values_list('pk',flat=True))
    stocks=[stock for stock in row.stocks.all() if stock.branch_id in scope._inventory_branch_ids]
    if branch:stocks=[stock for stock in stocks if stock.branch_id==branch.pk]
    quantity=sum((stock.quantity for stock in stocks),Decimal('0.000'))
    return {'id':row.pk,'sku':row.sku,'name':row.name,'category':{'id':row.category_id,'name':row.category.name} if row.category_id else None,
        'unit':row.unit,'selling_price':str(row.selling_price),'reorder_level':str(row.reorder_level),'active':row.active,'version':row.version,
        'quantity':str(quantity),'low_stock':quantity<=row.reorder_level,'stocks':[{'branch_id':stock.branch_id,'quantity':str(stock.quantity),'version':stock.version} for stock in stocks]}

def selected_branch(request,required=False):
    value=request.GET.get('branch')
    if value and value!='all':return get_object_or_404(request.scope.branches,pk=integer(value,'branch'))
    if required:raise InvalidRequest('Choose a branch.')
    return None

def product_values(scope,data,instance=None):
    result={}
    for field,maximum in [('name',200),('sku',80),('unit',30)]:
        result[field]=forms.CharField(max_length=maximum).clean(data.get(field,getattr(instance,field,None)))
    result['selling_price']=decimal(data.get('selling_price',getattr(instance,'selling_price',None)),'selling price')
    result['reorder_level']=decimal(data.get('reorder_level',getattr(instance,'reorder_level','0')),'reorder level',3)
    category=data.get('category',instance.category_id if instance else None)
    result['category']=get_object_or_404(ProductCategory,organization=scope.organization,pk=integer(category,'category')) if category else None
    active=data.get('active',instance.active if instance else True)
    if type(active) is not bool:raise InvalidRequest('Use a valid active status.')
    result['active']=active
    if instance and result['unit']!=instance.unit and StockMovement.objects.filter(product=instance).exists():raise InvalidRequest('Unit cannot change after stock movements. Create a separate product for a different unit.')
    return result

@endpoint(['GET','POST'])
def products(request):
    if request.GET.get('format') and request.GET['format'] not in ('csv','xlsx','print'):raise InvalidRequest('Choose CSV, Excel or print.')
    scope=request.scope
    if request.method=='POST':
        scope.require_permission('manage_inventory', organization=True);row=InventoryProduct.objects.create(organization=scope.organization,**product_values(scope,body(request)))
        return JsonResponse(product_data(row,scope),status=201)
    branch=selected_branch(request)
    rows=InventoryProduct.objects.filter(organization=scope.organization).select_related('category').prefetch_related('stocks')
    ids=request.GET.get('ids','')
    if ids:
        values=ids.split(',')
        if len(values)>100:raise InvalidRequest('Select up to 100 products.')
        rows=rows.filter(pk__in=[integer(value,'product') for value in values])
    search=request.GET.get('search','').strip()[:200]
    if search:rows=rows.filter(Q(name__icontains=search)|Q(sku__icontains=search)|Q(category__name__icontains=search))
    if request.GET.get('category'):rows=rows.filter(category_id=integer(request.GET['category'],'category'))
    if request.GET.get('status') in ('Active','Inactive'):rows=rows.filter(active=request.GET['status']=='Active')
    if request.GET.get('low_stock')=='true':
        from django.db.models.functions import Coalesce
        from django.db.models import DecimalField,Value
        rows=rows.annotate(balance=Coalesce(Sum('stocks__quantity',filter=Q(stocks__branch=branch) if branch else Q(stocks__branch__in=scope.branches)),Value(Decimal('0')),output_field=DecimalField())).filter(balance__lte=F('reorder_level'))
    sort=request.GET.get('sort','name')
    if sort not in ('name','-name','sku','-sku','selling_price','-selling_price'):raise InvalidRequest('Choose a supported product sort.')
    rows=rows.order_by(sort,'pk')
    if request.GET.get('format'):
        return export_response(request,'Inventory products',['SKU','Product','Category','Unit','Selling price NPR','Stock','Reorder level','Status'],
            ((row.sku,row.name,row.category.name if row.category else '',row.unit,row.selling_price,product_data(row,scope,branch)['quantity'],row.reorder_level,'Active' if row.active else 'Inactive') for row in rows))
    response=paginate(request,rows,lambda row:product_data(row,scope,branch));data=json.loads(response.content);data['can_manage_products']=scope.has_permission('manage_inventory', organization=True);data['can_adjust_stock']=scope.has_permission('manage_inventory')
    return JsonResponse(data)

@endpoint(['GET','POST'])
@transaction.atomic
def product_detail(request,pk):
    row=get_object_or_404(InventoryProduct.objects.select_for_update().select_related('category'),organization=request.scope.organization,pk=pk)
    if request.method=='POST':
        request.scope.require_permission('manage_inventory', organization=True);data=body(request);version=integer(data.get('version'),'product version',minimum=0)
        values=product_values(request.scope,data,row)
        if not InventoryProduct.objects.filter(pk=row.pk,version=version).update(**values,version=F('version')+1,updated_at=timezone.now()):raise InvalidRequest('Product changed. Refresh and retry.')
        row.refresh_from_db()
    return JsonResponse(product_data(row,request.scope,selected_branch(request)))

@endpoint(['POST'])
@transaction.atomic
def adjust(request):
    scope=request.scope;scope.require_permission('manage_inventory');data=body(request)
    branch=get_object_or_404(scope.branches.filter(status='Active'),pk=integer(data.get('branch'),'branch'))
    product=get_object_or_404(InventoryProduct,organization=scope.organization,pk=integer(data.get('product'),'product'))
    reference=forms.UUIDField().clean(data.get('request_id'));fingerprint=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()
    previous=StockMovement.objects.filter(branch=branch,request_id=reference).first()
    if previous:
        if previous.fingerprint!=fingerprint or previous.actor_id!=request.user.pk:raise InvalidRequest('This adjustment reference was already used with different details.')
        return JsonResponse({'id':previous.pk,'quantity':str(previous.balance_after),'replayed':True})
    reason=forms.CharField(max_length=1000).clean(data.get('reason'))
    stock,_=InventoryStock.objects.get_or_create(product=product,branch=branch)
    stock=InventoryStock.objects.select_for_update().get(pk=stock.pk)
    version=integer(data.get('version'),'stock version',minimum=0)
    if stock.version!=version:raise InvalidRequest('Stock changed. Refresh before adjusting it.')
    quantity=decimal(data.get('quantity'),'stock quantity',3)
    mode=data.get('mode')
    if mode not in ('add','remove','set'):raise InvalidRequest('Choose receive, remove or stock count.')
    delta=quantity if mode=='add' else -quantity if mode=='remove' else quantity-stock.quantity
    if not delta:raise InvalidRequest('The adjustment does not change stock.')
    if stock.quantity+delta<0:raise InvalidRequest('Stock cannot become negative.')
    decimal(stock.quantity+delta,'resulting stock',3)
    if not InventoryStock.objects.filter(pk=stock.pk,version=version).update(quantity=F('quantity')+delta,version=F('version')+1):raise InvalidRequest('Stock changed. Refresh and retry.')
    movement=StockMovement.objects.create(product=product,branch=branch,kind={'add':'Received','remove':'Removed','set':'Stock count'}[mode],quantity=delta,balance_after=stock.quantity+delta,reason=reason,actor=request.user,request_id=reference,fingerprint=fingerprint)
    return JsonResponse({'id':movement.pk,'quantity':str(movement.balance_after)},status=201)

@endpoint(['GET'])
def movements(request):
    if request.GET.get('format') and request.GET['format'] not in ('csv','xlsx','print'):raise InvalidRequest('Choose CSV, Excel or print.')
    rows=StockMovement.objects.filter(product__organization=request.scope.organization,branch__in=request.scope.branches).select_related('product','branch','actor','sale')
    rows=dates(request,filtered_branch(request,rows,'branch_id'),'created_at__date')
    if request.GET.get('product'):rows=rows.filter(product_id=integer(request.GET['product'],'product'))
    if request.GET.get('kind'):rows=rows.filter(kind=request.GET['kind'])
    def record(row):return {'id':row.pk,'product':row.product.name,'sku':row.product.sku,'branch':row.branch.name,'kind':row.kind,'quantity':str(row.quantity),'balance':str(row.balance_after),'reason':row.reason,'actor':row.actor.get_full_name() or row.actor.username if row.actor else 'Former user','sale':row.sale.reference if row.sale else '', 'date':row.created_at.isoformat()}
    columns=[('date','Date'),('sku','SKU'),('product','Product'),('branch','Branch'),('kind','Movement'),('quantity','Change'),('balance','Balance after'),('sale','Bill'),('reason','Reason'),('actor','By')]
    if request.GET.get('format'):return export_response(request,'Stock movements',[label for key,label in columns],([record(row)[key] for key,label in columns] for row in rows))
    return paginate(request,rows,record)

def report_rows(request):
    from .sales_api import rows as sales_rows
    bills=dates(request,filtered_branch(request,sales_rows(request.scope),'branch_id'),'date').filter(is_voided=False)
    for key,field in [('customer','customer_id'),('inquiry','inquiry_id')]:
        if request.GET.get(key):bills=bills.filter(**{field:integer(request.GET[key],key)})
    if request.GET.get('department'):
        department=request.GET['department'].strip();bills=bills.filter(Q(employees__department=department)|Q(employees__isnull=True,employee__department=department)).distinct()
    if request.GET.get('employee'):bills=bills.filter(Q(employees__pk=integer(request.GET['employee'],'employee'))|Q(employee_id=integer(request.GET['employee'],'employee'))).distinct()
    lines=SaleItem.objects.filter(sale__in=bills,product__isnull=False).select_related('sale__customer','sale__branch','sale__recorded_by','product__category','category')
    if request.GET.get('category')=='uncategorized':lines=lines.filter(product__category__isnull=True)
    elif request.GET.get('category'):lines=lines.filter(product__category_id=integer(request.GET['category'],'category'))
    if request.GET.get('product'):lines=lines.filter(product_id=integer(request.GET['product'],'product'))
    search=request.GET.get('search','').strip()[:200]
    if search:lines=lines.filter(Q(name__icontains=search)|Q(sku__icontains=search)|Q(product__name__icontains=search)|Q(product__sku__icontains=search)|Q(sale__customer__name__icontains=search)|Q(sale__customer__mobile__icontains=search)|Q(sale__reference__icontains=search))
    return lines,bills

@endpoint(['GET'])
def item_report(request):
    if request.GET.get('format') and request.GET['format'] not in ('csv','xlsx','print'):raise InvalidRequest('Choose CSV, Excel or print.')
    lines,bills=report_rows(request)
    detail=request.GET.get('view')=='buyers'
    columns=[('sku','SKU'),('name','Product'),('category','Category'),('unit','Unit'),('quantity','Quantity'),('gross','Gross NPR'),('discount','Discount NPR'),('total','Net NPR')]
    if detail:
        columns += [('unit_price','Unit price NPR'),('item_discount','Item discount NPR'),('bill_discount','Allocated bill discount NPR'),('customer','Customer'),('mobile','Mobile'),('date','Date'),('reference','Bill'),('branch','Branch'),('billed_by','Billed by')]
        rows=lines.order_by('-sale__date','sale_id','pk')
        def record(row):return {'id':row.pk,'product_id':row.product_id,'sku':row.sku,'name':row.name,'category':row.product.category.name if row.product.category else '', 'unit':row.unit,'quantity':str(row.quantity),'gross':str(row.gross_amount),'discount':str(row.discount_amount+row.bill_discount_share),'unit_price':str(row.unit_price),'item_discount':str(row.discount_amount),'bill_discount':str(row.bill_discount_share),'total':str(row.line_total),'customer':row.sale.customer.name,'customer_id':row.sale.customer_id,'mobile':row.sale.customer.mobile,'date':str(row.sale.date),'reference':row.sale.reference,'sale_id':row.sale_id,'branch':row.sale.branch.name,'billed_by':row.sale.recorded_by.get_full_name() or row.sale.recorded_by.username if row.sale.recorded_by else 'Former user'}
    else:
        rows=lines.order_by().values('product_id','product__name','product__sku','product__unit','product__category__name').annotate(quantity=Sum('quantity'),gross=Sum('gross_amount'),discount=Sum(F('discount_amount')+F('bill_discount_share')),total=Sum('line_total'),bill_count=Count('sale_id',distinct=True)).order_by('product__name','product_id')
        sort=request.GET.get('sort','name')
        ordering={'name':'product__name','-name':'-product__name','-quantity':'-quantity','quantity':'quantity','-total':'-total','total':'total'}
        if sort not in ordering:raise InvalidRequest('Choose a supported item report sort.')
        rows=rows.order_by(ordering[sort],'product_id')
        def record(row):return {'id':row['product_id'],'product_id':row['product_id'],'sku':row['product__sku'],'name':row['product__name'],'category':row['product__category__name'] or '', 'unit':row['product__unit'],'quantity':format(row['quantity'],'.3f'),'gross':format(row['gross'],'.2f'),'discount':format(row['discount'],'.2f'),'total':format(row['total'],'.2f'),'bills':row['bill_count']}
    if not detail:columns.append(('bills','Bills'))
    if request.GET.get('format'):return export_response(request,'Item sales buyers' if detail else 'Item sales',[label for key,label in columns],([record(row)[key] for key,label in columns] for row in rows))
    response=paginate(request,rows,record);payload=json.loads(response.content)
    total=lines.aggregate(value=Sum('line_total'))['value'] or Decimal('0.00')
    payload.update(total=format(total,'.2f'),legacy_bills=bills.filter(is_inventory=False).count(),columns=[{'key':key,'label':label} for key,label in columns],basis='Sale date; active inventory bills. Item net includes allocated bill discount. Historical unpriced sales are excluded.')
    return JsonResponse(payload)

@endpoint(['GET'])
def bill(request,pk):
    from .sales_api import rows
    sale=get_object_or_404(rows(request.scope),pk=pk)
    return render(request,'organizations/sale_bill.html',{'sale':sale,'organization':request.scope.organization,'items':sale.items.all()})

def import_bills(request):
    from .sales_api import SaleForm,inquiry_conversion
    scope=request.scope;scope.require_permission('manage_inventory')
    upload=request.FILES.get('file')
    if not upload or upload.size>10*1024*1024:raise InvalidRequest('Choose a CSV or Excel file of 10 MB or less.')
    branch=get_object_or_404(scope.branches.filter(status='Active'),pk=integer(request.POST.get('branch'),'branch'))
    try:records=tabular_rows(upload)
    except (ValueError,KeyError,UnicodeError,BadZipFile,IndexError,csv.Error,ET.ParseError) as error:raise InvalidRequest('Invalid import file.') from error
    if not records or len(records)>10000:raise InvalidRequest('Import between 1 and 10000 item rows.')
    groups=OrderedDict();errors=[]
    for number,record in enumerate(records,2):
        reference=str(record.get('Reference') or '').strip();sku=str(record.get('SKU') or '').strip()
        product=InventoryProduct.objects.filter(organization=scope.organization,sku__iexact=sku,active=True).first()
        customer=Customer.objects.filter(organization=scope.organization,mobile=str(record.get('Customer mobile') or '').strip(),status='Active').first()
        if not reference or not product or not customer:errors.append(f'Row {number}: supply an existing customer mobile, product SKU and bill reference.');continue
        fields={'customer':customer.pk,'branch':branch.pk,'date':str(record.get('Date') or '').strip(),'reference':reference,'notes':str(record.get('Notes') or ''),
            'discount_type':str(record.get('Bill discount type') or 'none').strip(),'discount_value':str(record.get('Bill discount value') or '0').strip()}
        usernames=[value.strip() for value in str(record.get('Employee usernames') or '').split(';') if value.strip()]
        employees=[]
        for username in usernames:
            employee=scope.employees.filter(user__branch=branch,user__username__iexact=username,user__is_active=True).first()
            if not employee:errors.append(f'Row {number}: employee {username} is not active in this branch.')
            else:employees.append(employee.pk)
        fields['employees']=employees
        fields['inquiry']=str(record.get('Inquiry ID') or '').strip()
        project_name=str(record.get('Project name') or '').strip()
        if project_name:
            matches=list(Project.objects.filter(organization=scope.organization,customer=customer,name__iexact=project_name)[:2])
            if len(matches)!=1:errors.append(f'Row {number}: project was not found uniquely for the customer.')
            else:fields['project']=matches[0].pk
        key=reference.casefold()
        if key in groups and groups[key]['fields']!=fields:errors.append(f'Row {number}: bill details must match all rows with the same reference.');continue
        group=groups.setdefault(key,{'fields':fields,'items':[]})
        group['items'].append({'product':product.pk,'quantity':str(record.get('Quantity') or ''),'unit_price':str(record.get('Unit price') or product.selling_price),'discount_type':str(record.get('Item discount type') or 'none').strip(),'discount_value':str(record.get('Item discount value') or '0')})
    if errors:return JsonResponse({'error':'Import validation failed. No sales were created.','row_errors':errors[:500]},status=400)
    created=[]
    # The existing import endpoint wraps this entire operation in one transaction.
    for group in groups.values():
        data={**group['fields'],'items':group['items'],'request_id':str(uuid.uuid4())}
        items,totals=prepare_bill(scope,data)
        data.update(amount=str(totals['amount']),_inventory=True,categories=list({item['category'].pk for item in items if item['category']}))
        form=valid(SaleForm(data,scope=scope));inquiry=inquiry_conversion(form.cleaned_data.get('inquiry'),form.cleaned_data['customer'],branch,request.user,form.cleaned_data['reference'],hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest());sale=form.save(commit=False);sale.is_inventory=True;sale.recorded_by=request.user;sale.request_id=uuid.UUID(data['request_id']);sale.request_fingerprint=hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest();sale.save();form.save_m2m()
        save_bill(sale,items,totals,request.user,'Sales import')
        CustomerActivity.objects.create(customer=sale.customer,inquiry=inquiry,branch=branch,recorded_by=request.user,is_initial=False,activity_type='Purchase recorded',occurred_at=timezone.now(),notes=f'Imported bill {sale.reference} · NPR {sale.amount}')
        created.append(sale.pk)
    return JsonResponse({'created':len(created),'ids':created},status=201)
