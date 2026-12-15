"""Decimal billing and audited stock changes shared by every sales entry point."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
from django import forms
from django.db import transaction
from django.db.models import F
from .models import InventoryProduct, InventoryStock, StockMovement, SaleItem
from .workspace_api import InvalidRequest, integer

CENT=Decimal('0.01')

def money(value):return value.quantize(CENT,rounding=ROUND_HALF_UP)

def decimal(value,label,places=2,minimum=Decimal('0')):
    try:return forms.DecimalField(max_digits=14,decimal_places=places,min_value=minimum).clean(value)
    except forms.ValidationError as error:raise InvalidRequest(f'Enter a valid {label} with at most {places} decimal places.') from error

def discount(base,kind,value):
    if kind not in ('none','percent','amount'):raise InvalidRequest('Choose no discount, percent or amount.')
    value=decimal(value,'discount')
    if kind=='none' and value:raise InvalidRequest('Choose a discount type before entering a discount.')
    if kind=='percent' and value>100:raise InvalidRequest('Percentage discounts cannot exceed 100%.')
    result=money(base*value/100) if kind=='percent' else value if kind=='amount' else Decimal('0.00')
    if result>base:raise InvalidRequest('Discount cannot exceed the applicable item or bill amount.')
    return value,result

def prepare_bill(scope,data,sale=None):
    raw=data.get('items')
    if not isinstance(raw,list) or not 1<=len(raw)<=100:raise InvalidRequest('Select between 1 and 100 inventory products.')
    result=[];seen=set();allowed=set(sale.items.exclude(product=None).values_list('product_id',flat=True)) if sale else set()
    for item in raw:
        if not isinstance(item,dict):raise InvalidRequest('Provide valid product lines.')
        pk=integer(item.get('product'),'product')
        if pk in seen:raise InvalidRequest('List each product once and combine its quantity.')
        seen.add(pk)
        product=InventoryProduct.objects.filter(organization=scope.organization,pk=pk).select_related('category').first()
        if not product or not product.active and pk not in allowed:raise InvalidRequest('Choose an active inventory product from this organization.')
        quantity=decimal(item.get('quantity'),'quantity',3,Decimal('0.001'))
        price=decimal(item.get('unit_price',product.selling_price),'unit price')
        gross=money(quantity*price)
        kind=item.get('discount_type','none');value,amount=discount(gross,kind,item.get('discount_value','0'))
        result.append({'product':product,'category':product.category,'sku':product.sku,'name':product.name,'unit':product.unit,'quantity':quantity,'unit_price':price,
            'gross_amount':gross,'discount_type':kind,'discount_value':value,'discount_amount':amount,'bill_discount_share':Decimal('0.00'),'line_total':gross-amount})
    subtotal=sum((r['gross_amount'] for r in result),Decimal('0.00'))
    item_discount=sum((r['discount_amount'] for r in result),Decimal('0.00'));net=subtotal-item_discount
    kind=data.get('discount_type','none');value,bill_discount=discount(net,kind,data.get('discount_value','0'))
    # Largest-remainder allocation makes item reports reconcile exactly to bills.
    if net and bill_discount:
        shares=[bill_discount*r['line_total']/net for r in result]
        allocated=[share.quantize(CENT,rounding=ROUND_DOWN) for share in shares]
        remaining=int((bill_discount-sum(allocated))/CENT)
        for index in sorted(range(len(result)),key=lambda i:shares[i]-allocated[i],reverse=True)[:remaining]:allocated[index]+=CENT
        for row,share in zip(result,allocated):row['bill_discount_share']=share;row['line_total']-=share
    total=sum((r['line_total'] for r in result),Decimal('0.00'))
    decimal(subtotal,'bill subtotal');decimal(total,'bill total')
    return result,{'is_inventory':True,'subtotal':subtotal,'item_discount_total':item_discount,'discount_type':kind,'discount_value':value,'bill_discount_amount':bill_discount,'amount':total}

@transaction.atomic
def stock_changes(sale,new_items,user,reason):
    old=defaultdict(Decimal);new=defaultdict(Decimal)
    if sale.is_inventory:
        for item in sale.items.exclude(product=None):old[item.product_id]+=item.quantity
    for item in new_items:new[item['product'].pk]+=item['quantity']
    for pk in sorted(set(old)|set(new)):
        delta=old[pk]-new[pk]
        if not delta:continue
        stock,_=InventoryStock.objects.get_or_create(product_id=pk,branch=sale.branch)
        stock=InventoryStock.objects.select_for_update().get(pk=stock.pk)
        if stock.quantity+delta>=0:decimal(stock.quantity+delta,'resulting stock',3)
        changed=InventoryStock.objects.filter(pk=stock.pk,version=stock.version)
        if delta<0:changed=changed.filter(quantity__gte=-delta)
        if not changed.update(quantity=F('quantity')+delta,version=F('version')+1):
            product=InventoryProduct.objects.get(pk=pk)
            raise InvalidRequest(f'Insufficient or changed stock for {product.name}. Refresh stock and retry.')
        StockMovement.objects.create(product_id=pk,branch=sale.branch,sale=sale,sale_version=sale.version,kind='Sale' if delta<0 else 'Sale reversal',quantity=delta,
            balance_after=stock.quantity+delta,reason=reason[:1000],actor=user)

@transaction.atomic
def save_bill(sale,items,totals,user,reason):
    stock_changes(sale,items,user,reason)
    for key,value in totals.items():setattr(sale,key,value)
    sale.save(update_fields=list(totals))
    sale.items.all().delete()
    SaleItem.objects.bulk_create([SaleItem(sale=sale,**item) for item in items])
    sale.categories.set({item['category'].pk for item in items if item['category']})

def line_data(item):
    if not item.product_id:return {'category_id':item.category_id,'name':item.name,'quantity':str(item.quantity),'unit':item.unit}
    return {'id':item.pk,'product_id':item.product_id,'category_id':item.category_id,'name':item.name,'sku':item.sku,'quantity':str(item.quantity),'unit':item.unit,
        **{key:str(getattr(item,key)) if getattr(item,key) is not None else None for key in ('unit_price','gross_amount','discount_value','discount_amount','bill_discount_share','line_total')},'discount_type':item.discount_type}
