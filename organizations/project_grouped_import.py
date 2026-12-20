"""Translate project collection sheets into the atomic project import format."""
import json
import re
from decimal import Decimal, InvalidOperation

from .project_spreadsheets import ImportFailure
from .workspace_api import InvalidRequest
from .workspace_imports import TabularRow


def key(value):
    return re.sub(r'[^a-z0-9]', '', str(value or '').casefold())


HEADINGS = {
    'sn':'serial', 'sno':'serial', 'serialno':'serial', 'date':'date',
    'particulars':'role', 'name':'name', 'address':'address',
    'contactperson':'person', 'contactno':'phone', 'contactnumber':'phone',
    'emailaddressifany':'email', 'emailaddress':'email', 'email':'email',
    'projectphase':'phase', 'phase':'phase',
    'expectedareaqty':'expected', 'expectedarea':'expected', 'expected':'expected',
    'expectedquantity':'expected', 'quantityunit':'unit',
    'interestedmaterialsbrand':'interested', 'interestedmaterials':'interested', 'interested':'interested',
    'totalexpectedvalue':'estimate', 'total':'estimate', 'estimatedvalue':'estimate',
    'remarks':'remarks', 'project':'project', 'projectname':'project',
    'customer':'customer', 'customername':'customer', 'customercontactno':'customer_phone',
    'customermobile':'customer_phone', 'status':'status', 'deadline':'deadline',
    'expectedcompletion':'deadline', 'customformdata':'form_text',
    'projectid':'project_id', 'action':'action', 'updatedat':'updated',
    'branch':'branch', 'branchid':'branch_id', 'projecttype':'type',
    'assignedemployee':'employee', 'assignedemployeeid':'employee_id',
}
ROLES = {key(role+' Details'):role for role in ('Company','Consultant','Contractor','Project','Owner','Other')}
PLACEHOLDERS = {'-', '--', '—', '–', 'n/a', 'na'}


def clean(value):
    value = str(value if value is not None else '').strip()
    return '' if value.casefold() in PLACEHOLDERS else value


def phone(value):
    value=clean(value)
    if re.fullmatch(r'\d+(?:\.\d+)?(?:[eE][+-]?\d+)?',value):
        try:
            number=Decimal(value)
            if number==number.to_integral_value() and 0<=number<Decimal('1e16'):
                return format(number,'f').split('.')[0]
        except InvalidOperation:
            pass
    return value


def money(value):
    value=clean(value)
    if not value:
        return ''
    normalized=re.sub(r'^(?:NPR|Rs\.?|रु\.?)\s*','',value,flags=re.IGNORECASE).replace(',','').strip()
    match=re.fullmatch(r'(\d+(?:\.\d+)?)\s*(lakh?s?|lacs?|crores?|cr|k)?',normalized,re.IGNORECASE)
    if not match:
        raise InvalidRequest(f'Total Expected Value "{value}" is not a valid amount. Use a number, Lakh or Crore.')
    suffix=(match[2] or '').casefold()
    multiplier=100000 if suffix.startswith(('la','lac')) else 10000000 if suffix.startswith('cr') else 1000 if suffix=='k' else 1
    return format(Decimal(match[1])*multiplier,'f')


UNITS = r'BHK|storeys?|stories|story|floors?|rooms?|aana|ana|ropani|kattha|dhur|sq\.?\s*ft\.?|sqft|sq\.?\s*m\.?|sqm|m2|ft2'


def expected_items(value):
    result=[]
    for match in re.finditer(rf'(\d+(?:\.\d+)?)\s*({UNITS})(?![A-Za-z])',value,re.IGNORECASE):
        quantity,unit=match.groups()
        normalized=key(unit)
        if normalized=='bhk':
            name,unit='Interior','BHK'
        elif normalized in ('storey','storeys','story','stories','floor','floors'):
            name,unit='Building','Storey'
        elif normalized in ('room','rooms'):
            name,unit='Rooms','room'
        elif normalized in ('ana','aana','ropani','kattha','dhur'):
            name,unit='Plot area','Aana' if normalized in ('ana','aana') else unit
        else:
            name,unit='Area','sq ft' if normalized in ('sqft','ft2') else 'sq m'
        result.append({'name':name,'quantity':quantity,'unit':unit})
    return result


def convert_group(entries, serial):
    def shared(field):
        values=list(dict.fromkeys(clean(row.get(field)) for _,row in entries if clean(row.get(field))))
        if len(values)>1:
            raise InvalidRequest(f'Conflicting values for {field} in one project group. Keep one shared value per project.')
        return values[0] if values else ''

    company=[row for _,row in entries if row['role']=='Company']
    projects=[row for _,row in entries if row['role']=='Project']
    if not company or len(projects)!=1:
        raise InvalidRequest('Each project group needs Company Details and exactly one Project Details row. Consultant/contractor rows may repeat.')
    company=company[0]; project=projects[0]
    name=shared('project') or project.get('name') or company.get('name')
    customer=shared('customer') or project.get('person') or company.get('person')
    mobile=phone(shared('customer_phone') or project.get('phone') or company.get('phone'))
    if not name:
        raise InvalidRequest('Project name is missing. Enter Name in the Project Details or Company Details row.')
    if not customer:
        raise InvalidRequest('Customer name is missing. Enter Contact Person in the Project Details or Company Details row.')
    if not mobile:
        raise InvalidRequest('Customer mobile is missing. Enter Contact No. in the Project Details or Company Details row.')
    contacts=[]
    for _,row in entries:
        if row['role']=='Project':
            continue
        values={'role':row['role'],'name':row.get('name') or row.get('person',''),
                'organization_name':row.get('person',''),'address':row.get('address',''),
                'mobile':phone(row.get('phone')),'email':row.get('email','')}
        if any(value for field,value in values.items() if field!='role'):
            contacts.append(values)
    expected=shared('expected')
    items=expected_items(expected)
    notes=[]
    if serial:
        notes.append(f'Collection S.N.: {serial}')
    if shared('date'):
        notes.append('Collected date: '+shared('date'))
    if expected:
        notes.append('Expected area (source): '+expected)
    remarks=list(dict.fromkeys(row.get('remarks') for _,row in entries if row.get('remarks')))
    if len(remarks)==1:
        notes.append('Remarks: '+remarks[0])
    for number,row in entries:
        if len(remarks)>1 and row.get('remarks'):
            label='Remarks' if row['role']=='Project' else row['role']+' remarks'
            note=f'{label}: {row["remarks"]}'
            if note not in notes:
                notes.append(note)
    if shared('form_text'):
        notes.append('Collected custom form data: '+shared('form_text'))
    row=TabularRow({
        'Action':shared('action') or 'create','Project name':name,
        'Customer name':customer,'Customer mobile':mobile,
        'Site address':project.get('address') or company.get('address',''),
        'Phase':shared('phase'),'Status':shared('status') or 'Planned',
        'Expected items (JSON)':json.dumps(items,ensure_ascii=False),
        'Expected quantity':'' if items else expected,'Quantity unit':'' if items else shared('unit'),
        'Interested items (JSON)':json.dumps([item.strip() for item in re.split(r'[,;\n]',shared('interested')) if item.strip()],ensure_ascii=False),
        'Estimated value':money(shared('estimate')),'Currency':'NPR',
        'Contacts (JSON)':json.dumps(contacts,ensure_ascii=False),'Notes':'\n'.join(notes),
    },entries[0][0])
    for source,heading in [('project_id','Project ID'),('updated','Updated at'),('branch','Branch'),('branch_id','Branch ID'),
                           ('type','Project type'),('employee','Assigned employee'),('employee_id','Assigned employee ID'),('deadline','Expected completion')]:
        if shared(source):
            row[heading]=shared(source)
    row.import_warnings=[f'Rows {entries[0][0]}–{entries[-1][0]} were imported as one project. Collection date and original expected-area text are retained in Notes.']
    return row


def grouped_project_rows(rows, numbers):
    """Return None for ordinary flat templates; never interpret cell text as instructions."""
    header_index=None
    for index,values in enumerate(rows[:20]):
        headings={key(value) for value in values}
        if {'particulars','name'}.issubset(headings) and headings & {'contactno','contactnumber'}:
            header_index=index
            break
    if header_index is None:
        return None
    headings=[]
    for value in rows[header_index]:
        heading=HEADINGS.get(key(value))
        if not heading:
            raise ImportFailure([f'Row {numbers[header_index]}: unsupported grouped column "{value}". Use the collection-sheet headings or an editable template.'])
        if heading in headings:
            raise ImportFailure([f'Row {numbers[header_index]}: duplicate grouped column "{value}".'])
        headings.append(heading)
    records=[]; errors=[]; entries=[]; serial=''

    def finish():
        if entries:
            try:
                records.append(convert_group(entries,serial))
            except InvalidRequest as error:
                errors.append(f'Rows {entries[0][0]}–{entries[-1][0]}: {error.message}')

    for number,values in zip(numbers[header_index+1:],rows[header_index+1:]):
        if not any(clean(value) for value in values):
            continue
        if len(values)>len(headings):
            errors.append(f'Row {number}: there are more cells than grouped column headings.')
            continue
        data={heading:clean(value) for heading,value in zip(headings,values+['']*len(headings))}
        if key(data.get('role'))=='particulars':
            continue
        role=ROLES.get(key(data.get('role')))
        if not role:
            errors.append(f'Row {number}: Particulars must identify Company, Consultant, Contractor, Owner, Other or Project Details.')
            continue
        current=phone(data.get('serial'))
        if entries and ((current and current!=serial) or (role=='Company' and any(row['role']=='Project' for _,row in entries))):
            finish(); entries=[]; serial=''
        if current:
            serial=current
        data['role']=role
        entries.append((number,data))
    finish()
    if errors:
        raise ImportFailure(errors)
    return records
