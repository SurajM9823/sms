"""Shared CSV and basic XLSX worksheet parsing for organization imports."""
import csv
import io
import zipfile
import xml.etree.ElementTree as ET

from .workspace_api import InvalidRequest


def tabular_rows(upload):
    filename = upload.name.lower()
    if filename.endswith('.csv'):
        text = upload.read().decode('utf-8-sig')
        return list(csv.DictReader(io.StringIO(text)))
    if not filename.endswith(('.xlsx', '.xlsm')):
        raise InvalidRequest('Upload a CSV or Excel (.xlsx) file.')

    with zipfile.ZipFile(upload) as archive:
        namespace = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        sheet = ET.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        shared = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            strings = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            shared = [''.join(item.itertext()) for item in strings.findall('m:si', namespace)]

        rows = []
        for row in sheet.findall('.//m:row', namespace):
            values = []
            for cell in row.findall('m:c', namespace):
                column = ''.join(char for char in cell.get('r', '') if char.isalpha())
                offset = 0
                for char in column:
                    offset = offset * 26 + ord(char.upper()) - 64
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
            rows.append(values)

    if not rows:
        return []
    headers = [str(value).strip() for value in rows[0]]
    return [
        dict(zip(headers, row + [''] * len(headers)))
        for row in rows[1:]
        if any(str(value).strip() for value in row)
    ]
