"""Shared CSV / Excel export for the dashboard report APIs."""
import csv
from datetime import datetime
from io import BytesIO, StringIO

import openpyxl
from django.http import HttpResponse
from django.utils import timezone
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter


def _field(key):
    return lambda row: row.get(key)


def _education(row):
    return " / ".join(str(v) for v in (row.get("degree_name"), row.get("other_degree")) if v)


# Same order as the dashboard list
LIST_COLUMNS = [
    ("Profile ID", _field("ProfileId")),
    ("Name", _field("Profile_name")),
    ("Age", _field("age")),
    ("DOR", _field("DateOfJoin")),
    ("Family Status", _field("family_status_name")),
    ("Education Details", _education),
    ("Annual Income", _field("income")),
    ("City", _field("Profile_city")),
    ("State", _field("state")),
    ("Mode", _field("plan_name")),
    ("Owner", _field("owner_name")),
    ("Mode Last Login", _field("Last_login_date")),
    ("Profile Status", _field("profile_status")),
    ("Call Status", _field("call_status")),
    ("Last Call Date", _field("last_call_date")),
    ("Next Call Date", _field("next_call_date")),
    ("Last Call Comments", _field("last_call_comments")),
]

def _clean(value):
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.date()
    if value is None:
        return ""
    if isinstance(value, str):
        return ILLEGAL_CHARACTERS_RE.sub("", value)
    return value


def export_dashboard(rows, export_type, filename, sheet_name, extra_columns=(), columns=None):
    """
    export_type   : "csv" or "excel"
    extra_columns : [(label, row_key), ...] columns only one dashboard has
    columns       : [(label, row_key), ...] replaces the default list
    """
    if columns:  # this dashboard has its own list: [(label, row_key), ...]
        columns = [(label, _field(key)) for label, key in columns]
    else:
        columns = LIST_COLUMNS + [(label, _field(key)) for label, key in extra_columns]

    table = [[label for label, _ in columns]]
    for row in rows:
        table.append([_clean(get(row)) for _, get in columns])

    if export_type == "csv":
        output = StringIO()
        csv.writer(output).writerows(table)
        content, content_type, ext = output.getvalue(), "text/csv", "csv"
    else:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet_name
        for line in table:
            ws.append(line)
        for i, label in enumerate(table[0], 1):
            ws.column_dimensions[get_column_letter(i)].width = min(len(label) + 12, 35)
        output = BytesIO()
        wb.save(output)
        content = output.getvalue()
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"

    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}.{ext}"'
    return response