"""Shared CSV and basic XLSX worksheet parsing for organization imports."""
import csv
import io
import zipfile
import xml.etree.ElementTree as ET
import posixpath
from datetime import date, timedelta

from .workspace_api import InvalidRequest


class TabularRow(dict):
    """Keep the worksheet row number without exposing a synthetic column."""
    def __init__(self, values, source_row):
        super().__init__(values)
        self.source_row = source_row


def tabular_rows(upload, *, strict=False, grouped_projects=False):
    def headers_checked(headers):
        headers = [str(value or '').strip() for value in headers]
        if strict and (any(not value for value in headers) or len(set(headers)) != len(headers)):
            raise InvalidRequest('Column headings must be unique and non-empty. Use the current import template.')
        return headers

    filename = upload.name.lower()
    if filename.endswith('.csv'):
        text = upload.read().decode('utf-8-sig')
        if grouped_projects:
            from .project_grouped_import import grouped_project_rows
            matrix=list(csv.reader(io.StringIO(text)))
            grouped=grouped_project_rows(matrix,list(range(1,len(matrix)+1)))
            if grouped is not None:
                return grouped
        reader = csv.DictReader(io.StringIO(text))
        reader.fieldnames = headers_checked(reader.fieldnames or [])
        records = [TabularRow(row,number) for number,row in enumerate(reader,2)]
        if strict and any(None in row or any(value is None for value in row.values()) for row in records):
            raise InvalidRequest('A CSV row has missing or extra cells. Quote cells containing commas or JSON, or use the Excel template.')
        return records
    if not filename.endswith(('.xlsx', '.xlsm')):
        raise InvalidRequest('Upload a CSV or Excel (.xlsx) file.')

    with zipfile.ZipFile(upload) as archive:
        if strict and sum(item.file_size for item in archive.infolist()) > 100 * 1024 * 1024:
            raise InvalidRequest('The expanded Excel workbook exceeds 100 MB.')
        namespace = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        path = 'xl/worksheets/sheet1.xml'
        date1904 = False
        if 'xl/workbook.xml' in archive.namelist():
            workbook = ET.fromstring(archive.read('xl/workbook.xml'))
            properties = workbook.find('m:workbookPr', namespace)
            date1904 = properties is not None and properties.get('date1904') in ('1', 'true')
            first = workbook.find('m:sheets/m:sheet', namespace)
            if first is not None and 'xl/_rels/workbook.xml.rels' in archive.namelist():
                relationships = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
                relationship = first.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id')
                target = next((item.get('Target') for item in relationships if item.get('Id') == relationship), None)
                if target:
                    path = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join('xl', target))
        sheet = ET.fromstring(archive.read(path))
        shared = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            strings = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            shared = [''.join(item.itertext()) for item in strings.findall('m:si', namespace)]

        rows = []
        row_numbers = []
        for row in sheet.findall('.//m:row', namespace):
            values = []
            for cell in row.findall('m:c', namespace):
                if strict and cell.get('t') == 'e':
                    raise InvalidRequest(f'Excel cell {cell.get("r", "")} contains an error. Correct it before uploading.')
                if strict and cell.find('m:f', namespace) is not None:
                    raise InvalidRequest(f'Excel cell {cell.get("r", "")} contains a formula. Paste its calculated value before uploading.')
                column = ''.join(char for char in cell.get('r', '') if char.isalpha())
                offset = 0
                for char in column:
                    offset = offset * 26 + ord(char.upper()) - 64
                if strict and offset > 16384:
                    raise InvalidRequest('The workbook contains a cell outside Excel column limits.')
                if offset:
                    while len(values) < offset - 1:
                        values.append('')
                value = cell.find('m:v', namespace)
                text = '' if value is None else value.text or ''
                if cell.get('t') == 'inlineStr':
                    inline = cell.find('m:is', namespace)
                    text = ''.join(inline.itertext()) if inline is not None else ''
                elif cell.get('t') == 's' and text.isdigit():
                    text = shared[int(text)]
                values.append(text)
            if strict:
                while values and not str(values[-1]).strip():
                    values.pop()
            rows.append(values)
            row_numbers.append(int(row.get('r',len(rows))))

    if not rows:
        return []
    if grouped_projects:
        from .project_grouped_import import grouped_project_rows
        grouped=grouped_project_rows(rows,row_numbers)
        if grouped is not None:
            return grouped
    headers = headers_checked(rows[0])
    if strict and any(len(row) > len(headers) for row in rows[1:]):
        raise InvalidRequest('A worksheet row has more cells than column headings.')
    if strict and date1904:
        for index, heading in enumerate(headers):
            if heading in ('Expected completion', 'Deadline'):
                for row in rows[1:]:
                    if index < len(row) and row[index].replace('.', '', 1).isdigit() and row[index]:
                        row[index] = (date(1904, 1, 1) + timedelta(days=float(row[index]))).isoformat()
    return [
        TabularRow(dict(zip(headers, row + [''] * len(headers))),number)
        for row,number in zip(rows[1:],row_numbers[1:])
        if any(str(value).strip() for value in row)
    ]
