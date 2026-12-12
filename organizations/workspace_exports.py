"""Exports share the exact same scoped/filtered queryset as list endpoints."""
import csv
from io import BytesIO, StringIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils.http import content_disposition_header


def export_response(request, title, headers, rows):
    mode = request.GET.get('format')
    if mode not in ('csv', 'xlsx', 'print'):
        return None
    rows = list(rows)
    if mode == 'print':
        return HttpResponse(render_to_string('organizations/export.html', {'title': title, 'headers': headers, 'rows': rows}), content_type='text/html')
    if mode == 'csv':
        output = StringIO()
        writer = csv.writer(output)
        def safe(value):
            value = str(value if value is not None else '')
            return "'" + value if value.lstrip().startswith(('=', '+', '-', '@')) else value
        writer.writerow(headers)
        writer.writerows([[safe(value) for value in row] for row in rows])
        response = HttpResponse('\ufeff' + output.getvalue(), content_type='text/csv; charset=utf-8')
    else:
        # Minimal standards-compliant XLSX with inline text, never formula cells.
        output = BytesIO()
        def clean(value):
            return escape(''.join(c for c in str(value if value is not None else '') if ord(c) >= 32 or c in '\n\r\t'))
        sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        for row in [headers, *rows]:
            sheet += '<row>' + ''.join(f'<c t="inlineStr"><is><t xml:space="preserve">{clean(value)}</t></is></c>' for value in row) + '</row>'
        sheet += '</sheetData></worksheet>'
        with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
            archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>')
            archive.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            archive.writestr('xl/workbook.xml', '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Records" sheetId="1" r:id="rId1"/></sheets></workbook>')
            archive.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
            archive.writestr('xl/worksheets/sheet1.xml', sheet)
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename=f'{title.lower().replace(" ", "-").replace(chr(47), "-").replace(chr(92), "-")}.{mode}'
    response['Content-Disposition'] = content_disposition_header(True,filename)
    return response
