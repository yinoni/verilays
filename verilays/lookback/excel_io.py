"""Excel (.xlsx) actions and records. Optional: needs openpyxl (`pip install verilays[excel]`)."""
from .csv_io import FileError, read_actions, read_records


def _sheet_as_csv_text(path):
    try:
        from openpyxl import load_workbook
    except ImportError as e:
        raise FileError('reading Excel needs the excel extra: pip install "verilays[excel]"') from e
    wb = load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return ""
    import csv
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(["" if cell is None else cell for cell in row])
    return buf.getvalue()


def read_excel_actions(path, **columns):
    return read_actions(_sheet_as_csv_text(path), **columns)


def read_excel_records(path):
    return read_records(_sheet_as_csv_text(path))
