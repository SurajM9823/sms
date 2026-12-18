"""Exports share the exact same scoped/filtered queryset as list endpoints."""
import csv
from io import BytesIO, StringIO
from zipfile import ZipFile, ZIP_DEFLATED
from xml.sax.saxutils import escape
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.utils.http import content_disposition_header


def export_response(request, title, headers, rows, *, grouped_report=False):
    mode = request.GET.get('format')
    if mode not in ('csv', 'xlsx', 'print'):
        return None
    rows = list(rows)
    if mode == 'print' and grouped_report:
        html = render_to_string('organizations/export.html', {'title': title, 'headers': headers, 'rows': rows})
        from django.utils.html import escape as html_escape
        table_rows = ''.join('<tr>' + ''.join(f'<td>{html_escape(value)}</td>' for value in row) + '</tr>' for row in rows)
        header = ''.join(f'<th>{html_escape(value)}</th>' for value in headers)
        page = f'''<!doctype html><html><head><meta charset="utf-8"><title>{html_escape(title)}</title><style>
        @page{{size:landscape;margin:10mm}}body{{font:10px Arial,sans-serif}}h1{{font-size:14px;text-align:center;margin:0;padding:7px;border:1px solid #333}}table{{width:100%;border-collapse:collapse;table-layout:fixed}}th,td{{border:1px solid #444;padding:3px;white-space:pre-wrap;overflow-wrap:anywhere}}th{{background:#eee}}tbody tr:nth-child(8n+1),tbody tr:nth-child(8n+2),tbody tr:nth-child(8n+3),tbody tr:nth-child(8n+4){{background:#bbb}}.group{{font-weight:normal}}@media print{{h1,thead{{display:table-header-group}}}}</style></head><body><h1>{html_escape(title)}</h1><table><thead><tr>{header}</tr></thead><tbody>{table_rows}</tbody></table><script>window.onload=()=>window.print()</script></body></html>'''
        return HttpResponse(page, content_type='text/html')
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
        if grouped_report:
            def col_name(number):
                result = ''
                while number:
                    number, remainder = divmod(number - 1, 26)
                    result = chr(65 + remainder) + result
                return result
            def cell(value, row, column, style=0):
                ref = f'{col_name(column)}{row}'
                content = f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{clean(value)}</t></is></c>'
                return content
            title = 'PROJECT DATA COLLECTION'
            sheet_rows = [f'<row r="1" ht="24">{cell(title,1,1,1)}</row>']
            sheet_rows.append('<row r="2" ht="30">' + ''.join(cell(value,2,i+1,2) for i,value in enumerate(headers)) + '</row>')
            for row_num, row in enumerate(rows,3):
                group_num = (row_num-3)//4
                row_index = (row_num-3)%4
                shade = 3 if group_num%2==0 else 0
                merged_columns = {1,2,9,10,11,12,13,14,15,16,18,19}
                cells = ''.join(cell(value,row_num,i+1,shade) for i,value in enumerate(row) if row_index == 0 or i+1 not in merged_columns)
                sheet_rows.append(f'<row r="{row_num}" ht="20">{cells}</row>')
            merges = [f'A1:{col_name(len(headers))}1']
            for start in range(3,3+len(rows),4):
                end=start+3
                for column in (1,2,9,10,11,12,13,14,15,16,18,19):
                    if start+3 < 3+len(rows):
                        merges.append(f'{col_name(column)}{start}:{col_name(column)}{end}')
            sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="2" topLeftCell="A3" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols>' + ''.join(f'<col min="{i}" max="{i}" width="{width}" customWidth="1"/>' for i,width in enumerate([7,12,22,24,28,22,16,25,24,12,12,14,24,18,16,14,34,55,16],1)) + '</cols><sheetData>' + ''.join(sheet_rows) + '</sheetData><mergeCells count="'+str(len(merges))+'">' + ''.join(f'<mergeCell ref="{ref}"/>' for ref in merges) + '</mergeCells><autoFilter ref="A2:S2"/></worksheet>'
        else:
            sheet = '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            for row in [headers, *rows]:
                sheet += '<row>' + ''.join(f'<c t="inlineStr"><is><t xml:space="preserve">{clean(value)}</t></is></c>' for value in row) + '</row>'
            sheet += '</sheetData></worksheet>'
        with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
            archive.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>')
            archive.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
            archive.writestr('xl/workbook.xml', '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Records" sheetId="1" r:id="rId1"/></sheets></workbook>')
            archive.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
            archive.writestr('xl/worksheets/sheet1.xml', sheet)
            if grouped_report:
                archive.writestr('xl/styles.xml', '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="10"/><name val="Arial"/></font><font><b/><sz val="11"/><name val="Arial"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFB7B7B7"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FF404040"/></left><right style="thin"><color rgb="FF404040"/></right><top style="thin"><color rgb="FF404040"/></top><bottom style="thin"><color rgb="FF404040"/></bottom><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="1" fillId="0" borderId="1" applyAlignment="1" xfId="0"><alignment horizontal="center" vertical="center"/></xf><xf numFmtId="0" fontId="1" fillId="0" borderId="1" applyAlignment="1" xfId="0"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="0" fillId="2" borderId="1" xfId="0" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf></cellXfs></styleSheet>')
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    filename=f'{title.lower().replace(" ", "-").replace(chr(47), "-").replace(chr(92), "-")}.{mode}'
    response['Content-Disposition'] = content_disposition_header(True,filename)
    return response
