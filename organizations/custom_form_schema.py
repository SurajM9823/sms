"""Explicit field schema and typed answer validation; no executable expressions."""
import re
from decimal import Decimal, InvalidOperation
from django import forms
from .workspace_api import InvalidRequest

TARGETS = ['general', 'customer', 'inquiry', 'project', 'work', 'sale']
TYPES = ['text','textarea','email','phone','url','address','number','integer','currency','percentage','date','time','datetime',
    'dropdown','single_select','radio','multiselect','checkboxes','boolean','checkbox','rating','range','color','month','file','image','heading','paragraph']
OPTIONS = {'dropdown','single_select','radio','multiselect','checkboxes'}
MULTIPLE = {'multiselect','checkboxes','file','image'}
NUMBERS = {'number','integer','currency','percentage','rating','range'}
LAYOUT = {'heading','paragraph'}
UNSORTABLE = MULTIPLE | LAYOUT


def clean_schema(data, publish=False):
    if not isinstance(data,dict): raise InvalidRequest('Provide a form definition.')
    name = forms.CharField(max_length=150).clean(data.get('name'))
    if any(ord(char)<32 for char in name): raise InvalidRequest('Use a single-line form name.')
    target = forms.ChoiceField(choices=[(key,key) for key in TARGETS]).clean(data.get('target','general'))
    columns = forms.IntegerField(min_value=1,max_value=5).clean(data.get('columns',4))
    fields = data.get('fields',[])
    if not isinstance(fields,list) or len(fields)>100: raise InvalidRequest('Use up to 100 fields per form.')
    result, keys, input_labels = [], set(), set()
    for item in fields:
        if not isinstance(item,dict): raise InvalidRequest('Invalid field definition.')
        key = item.get('key','')
        reserved={'id','form','form_id','version','branch','target','target_id','target_type','created_by','created_at','updated_at','revision','values','files','can_edit','schema','history','branch_id','sort_value'}
        if not isinstance(key,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{0,49}',key) or key in keys or key in reserved:
            raise InvalidRequest('Field keys must be unique letters, numbers and underscores.')
        keys.add(key)
        kind = forms.ChoiceField(choices=[(key,key) for key in TYPES]).clean(item.get('type'))
        field = {'key':key,'type':kind,'label':forms.CharField(max_length=200).clean(item.get('label')),
            'span':forms.IntegerField(min_value=1,max_value=columns).clean(item.get('span',1)),
            'help':forms.CharField(required=False,max_length=500).clean(item.get('help',''))}
        if kind not in LAYOUT:
            if field['label'].casefold() in input_labels: raise InvalidRequest('Use a unique label for each input field.')
            input_labels.add(field['label'].casefold())
        for flag in ['required','report_column','filterable','sortable','new_row']:
            value = item.get(flag,False)
            if type(value) is not bool: raise InvalidRequest(f'{field["label"]}: invalid {flag}.')
            field[flag] = value
        if kind in LAYOUT:
            field.update(required=False,report_column=False,filterable=False,sortable=False)
        if kind in UNSORTABLE and field['sortable']: raise InvalidRequest(f'{field["label"]} cannot be sorted.')
        if kind in OPTIONS:
            options = item.get('options',[])
            if not isinstance(options,list) or not 1<=len(options)<=200: raise InvalidRequest(f'{field["label"]}: add 1 to 200 options.')
            seen=set();labels=set();field['options']=[]
            for option in options:
                if not isinstance(option,dict): raise InvalidRequest('Invalid option.')
                value=forms.CharField(max_length=200).clean(option.get('value'))
                label=forms.CharField(max_length=200).clean(option.get('label'))
                if value in seen or label.casefold() in labels: raise InvalidRequest(f'{field["label"]}: duplicate option.')
                seen.add(value);labels.add(label.casefold());field['options'].append({'value':value,'label':label})
        for limit in ['min','max','step']:
            if item.get(limit) not in (None,''):
                try:
                    value=Decimal(str(item[limit]))
                    if not value.is_finite() or abs(value)>Decimal('9999999999999999'): raise ValueError
                    if limit=='step' and value<=0: raise ValueError
                except (InvalidOperation,ValueError): raise InvalidRequest(f'{field["label"]}: invalid {limit}.')
                field[limit]=str(value)
        if 'min' in field and 'max' in field and Decimal(field['min'])>Decimal(field['max']): raise InvalidRequest(f'{field["label"]}: minimum exceeds maximum.')
        field['max_length']=forms.IntegerField(min_value=1,max_value=10000).clean(item.get('max_length',10000 if kind in ('textarea','address') else 500))
        field['max_files']=forms.IntegerField(min_value=1,max_value=10).clean(item.get('max_files',1))
        if 'default' in item and kind not in LAYOUT|{'file','image'}:
            field['default']=clean_value({**field,'required':False},item['default'])
        result.append(field)
    if publish and not any(field['type'] not in LAYOUT for field in result): raise InvalidRequest('Add at least one input field before publishing.')
    return {'name':name,'target':target,'columns':columns,'fields':result}


def clean_value(field,value):
    kind,label=field['type'],field['label']
    if isinstance(value,str): value=value.strip()
    missing = value is None or value=='' or value==[]
    if field['required'] and (missing or kind=='checkbox' and value is not True): raise InvalidRequest(f'{label} is required.',{label:['This field is required.']})
    if missing: return None
    try:
        if kind in NUMBERS:
            if isinstance(value,bool): raise ValueError
            value=forms.DecimalField(max_digits=24,decimal_places=8).clean(value)
            minimum=Decimal(field.get('min','1' if kind=='rating' else '0' if kind in ('percentage','range') else '-9999999999999999'))
            maximum=Decimal(field.get('max','5' if kind=='rating' else '100' if kind in ('percentage','range') else '9999999999999999'))
            if not minimum<=value<=maximum or kind in ('integer','rating') and value!=value.to_integral_value(): raise ValueError
            if kind=='currency' and value!=value.quantize(Decimal('0.01')): raise ValueError
            if field.get('step') and (value-(Decimal(field.get('min','0'))))%Decimal(field['step'])!=0: raise ValueError
            return format(value.quantize(Decimal('0.01')) if kind=='currency' else value,'f')
        if kind in ('boolean','checkbox'):
            if type(value) is not bool: raise ValueError
            return value
        if kind in OPTIONS:
            allowed={option['value'] for option in field['options']}
            if kind in MULTIPLE:
                if not isinstance(value,list) or len(value)>200 or any(not isinstance(v,str) or v not in allowed for v in value) or len(set(value))!=len(value): raise ValueError
                return value
            if not isinstance(value,str) or value not in allowed: raise ValueError
            return value
        if kind in ('file','image'):
            if not isinstance(value,list) or len(value)>field['max_files'] or any(type(v) is not int or v<1 for v in value) or len(set(value))!=len(value): raise ValueError
            return value
        if not isinstance(value,str): raise ValueError
        if kind=='date': return forms.DateField().clean(value).isoformat()
        if kind=='time': return forms.TimeField().clean(value).isoformat()
        if kind=='datetime': return forms.DateTimeField().clean(value).isoformat()
        if kind=='month' and (not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])',value) or int(value[:4])<1): raise ValueError
        if kind=='color' and not re.fullmatch(r'#[0-9a-fA-F]{6}',value): raise ValueError
        if kind=='email': value=forms.EmailField().clean(value)
        if kind=='url':
            value=forms.URLField().clean(value)
            if not value.startswith(('http://','https://')): raise ValueError
        if kind=='phone' and (not re.fullmatch(r'[+\d][\d ()\-]{5,29}',value) or not 7<=sum(char.isdigit() for char in value)<=15): raise ValueError
        return forms.CharField(max_length=field['max_length']).clean(value)
    except Exception as error:
        if isinstance(error,InvalidRequest): raise
        raise InvalidRequest(f'{label}: enter a valid {kind.replace("_"," ")} value.',{label:['Invalid value.']})


def clean_answers(schema,data):
    if not isinstance(data,dict): raise InvalidRequest('Provide form answers.')
    fields={field['key']:field for field in schema['fields'] if field['type'] not in LAYOUT}
    if set(data)-fields.keys(): raise InvalidRequest('Unknown answer fields. Reload the form.')
    return {key:clean_value(field,data.get(key,field.get('default'))) for key,field in fields.items()}
