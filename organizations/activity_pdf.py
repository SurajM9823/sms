"""Private, company-scoped PDF reports for projects, visits and saved activities."""
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
import re
import logging
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import content_disposition_header
from django.utils.text import slugify
from fpdf import FPDF
from fpdf.fonts import FontFace
from PIL import Image, ImageOps
from . import project_api, work_api, report_api
from .map_locations import map_url, google_maps_url
from .workspace_api import endpoint, InvalidRequest

FONTS = Path(__file__).parent / 'assets' / 'fonts'
logging.getLogger('fontTools.subset').setLevel(logging.WARNING)
ACTION_NAMES = {'Assigned':'Work assigned','start':'Work started','submit':'Visit / work submitted',
                'approve':'Work approved','return':'Returned for correction','reassign':'Work reassigned',
                'participants':'Team updated','reschedule':'Work rescheduled','cancel':'Work cancelled'}


def text(value):
    return ''.join(c for c in str(value if value is not None else '') if ord(c) >= 32 or c in '\n\t').strip()


def when(value):
    if isinstance(value, str):
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            return date.fromisoformat(value).strftime('%d %b %Y')
        parsed = parse_datetime(value)
        if parsed:
            value = parsed
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.strftime('%d %b %Y, %I:%M %p') + ' (Nepal time)'
    if isinstance(value, date):
        return value.strftime('%d %b %Y')
    return text(value)


def person(user):
    return user.get_full_name() or user.username if user else 'Not recorded'


class ActivityPDF(FPDF):
    def __init__(self, organization, title, reference):
        super().__init__(format='A4')
        self.organization_name, self.report_title, self.reference = text(organization.name), title, reference
        self.generated = when(timezone.now())
        self.set_margins(16, 16, 16)
        self.set_auto_page_break(True, margin=19)
        for style, suffix in [('', 'Regular'), ('B', 'Bold')]:
            self.add_font('Noto', style=style, fname=str(FONTS / f'NotoSans-{suffix}.ttf'))
            self.add_font('Nepali', style=style, fname=str(FONTS / f'NotoSansDevanagari-{suffix}.ttf'))
        self.set_fallback_fonts(['Nepali'])
        self.set_text_shaping(True)
        self.set_title(title + ' - ' + reference)
        self.set_author(self.organization_name)
        self.alias_nb_pages()
        self.add_page()

    def header(self):
        self.set_font('Noto', 'B', 13)
        self.set_text_color(14, 107, 110)
        self.multi_cell(0, 6, self.organization_name, new_x='LMARGIN', new_y='NEXT')
        self.set_font('Noto', 'B', 15)
        self.set_text_color(15, 23, 42)
        self.multi_cell(0, 8, self.report_title, new_x='LMARGIN', new_y='NEXT')
        self.set_font('Noto', '', 8)
        self.set_text_color(100, 116, 139)
        self.cell(0, 5, self.reference, new_x='LMARGIN', new_y='NEXT')
        self.set_draw_color(203, 213, 225)
        self.line(self.l_margin, self.get_y() + 2, self.w-self.r_margin, self.get_y() + 2)
        self.ln(6)

    def footer(self):
        self.set_y(-14)
        self.set_font('Noto', '', 7)
        self.set_text_color(100, 116, 139)
        self.cell(0, 4, f'Generated {self.generated} | Page {self.page_no()}/{{nb}}', align='C')

    def section(self, title):
        if self.get_y() > self.h - 42:
            self.add_page()
        self.ln(3)
        self.set_font('Noto', 'B', 10)
        self.set_text_color(14, 107, 110)
        self.multi_cell(0, 7, text(title), new_x='LMARGIN', new_y='NEXT')
        self.set_text_color(15, 23, 42)

    def paragraph(self, value):
        self.set_font('Noto', '', 9)
        self.set_text_color(30, 41, 59)
        self.multi_cell(0, 5.2, text(value) or 'Not recorded', new_x='LMARGIN', new_y='NEXT', wrapmode='WORD')
        self.ln(1)

    def facts(self, rows):
        normal, long = [], []
        for label, value in rows:
            if value is None or value == '':
                continue
            (long if len(text(value)) > 450 else normal).append((label, value))
        self.set_font('Noto', '', 8.5)
        self.set_text_color(30, 41, 59)
        if normal:
            with self.table(col_widths=(35, 54, 35, 54), line_height=4.8, padding=1.5,
                            first_row_as_headings=False, borders_layout='HORIZONTAL_LINES',
                            wrapmode='WORD') as table:
                for index in range(0, len(normal), 2):
                    row = table.row()
                    for label, value in normal[index:index + 2]:
                        row.cell(text(label), style=FontFace(emphasis='BOLD', color=(71,85,105), fill_color=(241,245,249)))
                        row.cell(text(value))
                    if len(normal[index:index + 2]) == 1:
                        row.cell('')
                        row.cell('')
        for label, value in long:
            self.section(label)
            self.paragraph(value)

    def location(self, value, latitude=None, longitude=None):
        if value and not google_maps_url(value):
            self.facts([('Site location', value)])
        if latitude is not None and longitude is not None:
            self.facts([('Coordinates', f'{latitude}, {longitude}')])
        link = map_url(value, latitude, longitude)
        if link:
            self.set_font('Noto', '', 9)
            self.set_text_color(14, 107, 110)
            self.multi_cell(0, 6, 'Open location in Google Maps', link=link, new_x='LMARGIN', new_y='NEXT')
            self.set_text_color(30, 41, 59)


def response(pdf, filename):
    result = HttpResponse(bytes(pdf.output()), content_type='application/pdf')
    result['Content-Disposition'] = content_disposition_header(True, filename)
    result['X-Content-Type-Options'] = 'nosniff'
    return result


def customer_context(pdf, customer):
    if not customer:
        return
    pdf.section('Customer')
    pdf.facts([('Name', customer.name), ('Mobile', customer.mobile), ('Company', customer.company),
               ('Email', customer.email), ('Customer type', customer.customer_type)])


def project_context(pdf, project):
    pdf.section('Project information - current')
    pdf.facts([('Project', project.name), ('Project reference', f'#{project.pk}'), ('Branch', project.branch.name),
               ('Project type', project.project_type.name if project.project_type_id else ''),
               ('Current phase', project.stage.name if project.stage_id else ''), ('Current status', project.status),
               ('Assigned employee', str(project.assigned_employee) if project.assigned_employee_id else ''),
               ('Estimated value', f'{project.currency} {project.estimated_value:,.2f}' if project.estimated_value is not None else ''),
               ('Expected quantity', f'{project.expected_quantity} {project.quantity_unit}' if project.expected_quantity is not None else ''),
               ('Interested items', ', '.join(project.interested_materials or [])), ('Expected completion', when(project.expected_completion)), ('Created', when(project.created_at))])
    details = project_api.custom_form_details(project)
    if details:
        pdf.section('Custom form data')
        pdf.paragraph(details)
    pdf.location(project.site_address)
    customer_context(pdf, project.customer)


def attachments(pdf, rows, historical=False):
    records = list(rows)
    if not records:
        return
    pdf.section('Attachments currently on record' if historical else 'Photos and documents')
    for index, attachment in enumerate(records, 1):
        pdf.facts([(f'Attachment {index}', attachment.original_name), ('Caption', attachment.caption)])
        if Path(attachment.original_name).suffix.lower() not in ('.jpg','.jpeg','.png','.webp','.avif'):
            continue
        try:
            with attachment.file.open('rb') as handle, Image.open(handle) as image:
                if image.width * image.height > 40_000_000:
                    continue
                image = ImageOps.exif_transpose(image)
                image.thumbnail((1200, 900))
                encoded = BytesIO()
                if image.mode in ('RGBA', 'LA'):
                    background = Image.new('RGB', image.size, 'white')
                    background.paste(image, mask=image.getchannel('A'))
                    image = background
                image.convert('RGB').save(encoded, format='JPEG', quality=75)
                width = min(pdf.epw, 115)
                height = min(85, width * image.height / image.width)
                width = height * image.width / image.height
            if pdf.get_y() + height + 5 > pdf.h - pdf.b_margin:
                pdf.add_page()
            pdf.image(BytesIO(encoded.getvalue()), x=pdf.l_margin, y=pdf.get_y(), w=width, h=height)
            pdf.ln(height + 4)
        except (OSError, ValueError, Image.DecompressionBombError):
            pdf.paragraph('Image preview unavailable; the attachment name is listed above.')


def saved_work_details(pdf, data):
    pdf.facts([('Recorded status', data.get('status')), ('Visit / work time', when(data.get('occurred_at'))),
               ('Due at this activity', when(data.get('due_at'))),
               ('Team', ', '.join(text(item.get('name')) for item in data.get('employees', []) if isinstance(item, dict)) or data.get('employee')),
               ('Products / categories', ', '.join(text(item.get('name')) for item in data.get('categories', []) if isinstance(item, dict)))])
    pdf.location(data.get('location', ''), data.get('latitude'), data.get('longitude'))
    people = data.get('met_contacts') or []
    if people:
        pdf.section('People met')
        for index, contact in enumerate(people, 1):
            if isinstance(contact, dict):
                pdf.facts([(f'Person {index}', contact.get('name')), ('Phone', contact.get('phone')),
                           ('Role', contact.get('role')), ('Company', contact.get('company'))])
    for title, key in [('Things discussed', 'discussed'), ('Outcome', 'outcome'), ('Next action', 'next_action')]:
        if data.get(key):
            pdf.section(title)
            pdf.paragraph(data[key])
    pdf.facts([('Next follow-up date', data.get('next_date'))])


def event_details(pdf, event):
    pdf.section(ACTION_NAMES.get(event.action, event.action))
    pdf.facts([('Activity reference', f'#{event.pk}'), ('Recorded at', when(event.created_at)), ('Recorded by', person(event.actor))])
    if event.notes:
        pdf.section('Activity notes / reason')
        pdf.paragraph(event.notes)
    snapshot = event.snapshot if isinstance(event.snapshot, dict) else {}
    pdf.section('Details saved with this activity')
    saved_work_details(pdf, snapshot)


def work_document(scope, row, event=None, created=False):
    title = 'Site visit report' if row.work_type in ('Site visit','Measurement','Meeting') else 'Work activity report'
    pdf = ActivityPDF(scope.organization, title, f'Work #{row.pk}' + (f' / activity #{event.pk}' if event else ''))
    pdf.section('Assignment and customer context')
    pdf.facts([('Title', row.title), ('Work type', row.work_type), ('Branch', row.branch.name),
               ('Project', row.project.name if row.project_id else ''), ('Inquiry', f'#{row.inquiry_id}' if row.inquiry_id else ''),
               ('Priority', row.priority), ('Created by', person(row.created_by)), ('Created at', when(row.created_at))])
    customer_context(pdf, row.customer)
    if event:
        event_details(pdf, event)
    elif created:
        pdf.section('Original assignment')
        pdf.paragraph('Assignment creation is recorded above. Current scheduling and team information appears in the full record report.')
    else:
        pdf.section('Current visit / work report')
        saved_work_details(pdf, work_api.serialize(row, scope))
        if row.instructions:
            pdf.section('Instructions')
            pdf.paragraph(row.instructions)
        pdf.section('Activity history')
        for item in row.events.select_related('actor').order_by('created_at','pk'):
            pdf.facts([('Activity', ACTION_NAMES.get(item.action, item.action)), ('Recorded at', when(item.created_at)), ('By', person(item.actor))])
            if item.notes:
                pdf.paragraph(item.notes)
    attachments(pdf, row.attachments.order_by('created_at','pk'), historical=event is not None or created)
    return pdf


@endpoint(['GET'])
def work_pdf(request, pk):
    row = get_object_or_404(work_api.rows(request.scope), pk=pk)
    selector = request.GET.get('activity', '')
    event, created = None, False
    if selector:
        if selector == f'created-{row.pk}':
            created = True
        elif re.fullmatch(r'event-[1-9]\d*', selector):
            event = get_object_or_404(row.events.select_related('actor'), pk=int(selector.split('-')[-1]))
        else:
            raise InvalidRequest('Choose a valid work activity.')
    pdf = work_document(request.scope, row, event, created)
    return response(pdf, f'work-{row.pk}-{slugify(row.title)[:60] or "report"}{"-"+selector if selector else ""}.pdf')


def project_activity(pdf, item):
    pdf.section(item.activity_type)
    pdf.facts([('Activity reference', f'#{item.pk}'), ('Occurred at', when(item.occurred_at)), ('Recorded by', person(item.recorded_by))])
    pdf.paragraph(item.notes)


def phase_activity(pdf, item):
    pdf.section('Project phase changed')
    pdf.facts([('Occurred at', when(item.changed_at)), ('Changed by', person(item.changed_by)),
               ('Previous phase', item.from_stage or 'Start'), ('New phase', item.to_stage)])
    pdf.paragraph(item.reason)


@endpoint(['GET'])
def project_pdf(request, pk):
    project = get_object_or_404(project_api.rows(request.scope), pk=pk)
    selector = request.GET.get('activity', '')
    selected, kind = None, ''
    if selector:
        if selector == f'project-created-{project.pk}':
            kind = 'created'
        elif re.fullmatch(r'(stage|activity|work-created)-[1-9]\d*', selector):
            identifier = int(selector.rsplit('-',1)[1])
            if selector.startswith('stage-'):
                kind, selected = 'phase', get_object_or_404(project.stage_changes.select_related('changed_by'), pk=identifier)
            elif selector.startswith('activity-'):
                kind, selected = 'activity', get_object_or_404(project.activities.select_related('recorded_by'), pk=identifier)
            else:
                selected = get_object_or_404(work_api.rows(request.scope), project=project, pk=identifier)
                return response(work_document(request.scope, selected), f'project-{pk}-work-{identifier}.pdf')
        else:
            raise InvalidRequest('Choose a valid project activity.')
    pdf = ActivityPDF(request.scope.organization, 'Project activity report' if selector else 'Project report', f'Project #{project.pk}')
    project_context(pdf, project)
    if kind == 'phase':
        phase_activity(pdf, selected)
    elif kind == 'activity':
        project_activity(pdf, selected)
    elif kind == 'created':
        pdf.section('Project created')
        pdf.facts([('Created at', when(project.created_at)), ('Created by', person(project.created_by))])
        if project.notes:
            pdf.section('Current project notes')
            pdf.paragraph(project.notes)
    else:
        if project.notes:
            pdf.section('Project notes')
            pdf.paragraph(project.notes)
        contacts = list(project.contacts.order_by('pk'))
        if contacts:
            pdf.section('Project contacts')
            for item in contacts:
                pdf.facts([('Role', item.role), ('Name', item.name), ('Company', item.organization_name), ('Mobile', item.mobile), ('Email', item.email)])
                if item.address:
                    pdf.location(item.address)
                if item.notes:
                    pdf.paragraph(item.notes)
        history = [(item.changed_at, 'phase', item) for item in project.stage_changes.select_related('changed_by')]
        history += [(item.occurred_at, 'activity', item) for item in project.activities.select_related('recorded_by')]
        for _, entry_kind, item in sorted(history, key=lambda entry: (entry[0],entry[2].pk)):
            (phase_activity if entry_kind == 'phase' else project_activity)(pdf, item)
        work = work_api.rows(request.scope).filter(project=project).order_by('due_at','pk')
        for item in work:
            pdf.section(f'{item.work_type}: {item.title}')
            saved_work_details(pdf, work_api.serialize(item, request.scope))
    attachments(pdf, project.attachments.order_by('created_at','pk'), historical=bool(selector))
    return response(pdf, f'project-{pk}-{slugify(project.name)[:60] or "report"}{"-"+selector if selector else ""}.pdf')


@endpoint(['GET'])
def visit_pdf(request, pk):
    activity = get_object_or_404(report_api.bases(request.scope)['site-visits'].select_related('customer','branch','recorded_by'), pk=pk)
    work = work_api.rows(request.scope).filter(activity=activity).first()
    if work:
        return response(work_document(request.scope, work), f'site-visit-{pk}.pdf')
    pdf = ActivityPDF(request.scope.organization, 'Site visit activity report', f'Activity #{pk}')
    customer_context(pdf, activity.customer)
    pdf.section(activity.activity_type)
    pdf.facts([('Branch', activity.branch.name), ('Occurred at', when(activity.occurred_at)), ('Recorded by', person(activity.recorded_by))])
    pdf.paragraph(activity.notes)
    return response(pdf, f'site-visit-{pk}.pdf')
