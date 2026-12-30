import base64
import json
import logging
import os
import threading
from datetime import datetime, timezone
from urllib.parse import quote

from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/documents.readonly",
]
SHEET_HEADERS = [
    "phone_number",
    "conversation_id",
    "customer_name",
    "first_seen_utc",
    "last_seen_utc",
]
_customer_lock = threading.Lock()


def _google_session():
    encoded = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON_BASE64", "").strip()
    raw_json = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()

    if encoded:
        raw_json = base64.b64decode(encoded).decode("utf-8")

    if not raw_json:
        raise ValueError(
            "Set GOOGLE_SERVICE_ACCOUNT_JSON_BASE64 or GOOGLE_SERVICE_ACCOUNT_JSON"
        )

    try:
        info = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError("Google service-account JSON is invalid") from exc

    credentials = Credentials.from_service_account_info(info, scopes=SCOPES)
    return AuthorizedSession(credentials)


def _sheet_config():
    spreadsheet_id = os.getenv(
        "GOOGLE_SHEET_ID",
        "19oojUg0lrGAqlXuoiL79TXzmAbhHiknNxrhdClaznAQ",
    )
    sheet_gid = int(os.getenv("GOOGLE_SHEET_GID", "0"))
    return spreadsheet_id, sheet_gid


def _sheet_title(session, spreadsheet_id, sheet_gid):
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
    response = session.get(
        url,
        params={"fields": "sheets(properties(sheetId,title,index))"},
        timeout=20,
    )
    response.raise_for_status()

    for sheet in response.json().get("sheets", []):
        properties = sheet.get("properties", {})
        if properties.get("sheetId") == sheet_gid:
            return properties["title"]

    raise ValueError(
        f"Google Sheet tab with gid={sheet_gid} was not found. "
        "Check GOOGLE_SHEET_GID."
    )


def _sheet_range(title, cells):
    safe_title = title.replace("'", "''")
    return f"'{safe_title}'!{cells}"


def _read_sheet_rows(session, spreadsheet_id, title):
    range_name = _sheet_range(title, "A:E")
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/"
        f"{spreadsheet_id}/values/{quote(range_name, safe='!:$')}"
    )
    response = session.get(url, timeout=20)
    response.raise_for_status()
    rows = response.json().get("values", [])

    if not rows:
        _write_sheet_values(
            session,
            spreadsheet_id,
            _sheet_range(title, "A1:E1"),
            [SHEET_HEADERS],
        )
        return [SHEET_HEADERS]

    actual_headers = [str(value).strip().lower() for value in rows[0]]
    if actual_headers[:len(SHEET_HEADERS)] != SHEET_HEADERS:
        raise ValueError(
            "Google Sheet row 1 must contain these columns in A:E: "
            + ", ".join(SHEET_HEADERS)
        )

    return rows


def _write_sheet_values(session, spreadsheet_id, range_name, values):
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/"
        f"{spreadsheet_id}/values/{quote(range_name, safe='!:$')}"
    )
    response = session.put(
        url,
        params={"valueInputOption": "RAW"},
        json={"values": values},
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def _append_sheet_row(session, spreadsheet_id, title, values):
    range_name = _sheet_range(title, "A:E")
    url = (
        f"https://sheets.googleapis.com/v4/spreadsheets/"
        f"{spreadsheet_id}/values/{quote(range_name, safe='!:$')}:append"
    )
    response = session.post(
        url,
        params={
            "valueInputOption": "RAW",
            "insertDataOption": "INSERT_ROWS",
        },
        json={"values": [values]},
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def get_customer_conversation_id(sender, client, customer_name=""):
    spreadsheet_id, sheet_gid = _sheet_config()
    session = _google_session()
    title = _sheet_title(session, spreadsheet_id, sheet_gid)

    with _customer_lock:
        rows = _read_sheet_rows(session, spreadsheet_id, title)
        now = datetime.now(timezone.utc).isoformat()

        for row_number, row in enumerate(rows[1:], start=2):
            phone = str(row[0]).strip() if len(row) > 0 else ""
            if phone != str(sender):
                continue

            conversation_id = str(row[1]).strip() if len(row) > 1 else ""
            first_seen = row[3] if len(row) > 3 else now
            saved_name = row[2] if len(row) > 2 else ""

            if not conversation_id:
                conversation = client.conversations.create()
                conversation_id = conversation.id

            updated_row = [
                str(sender),
                conversation_id,
                customer_name or saved_name,
                first_seen or now,
                now,
            ]
            _write_sheet_values(
                session,
                spreadsheet_id,
                _sheet_range(title, f"A{row_number}:E{row_number}"),
                [updated_row],
            )
            return conversation_id

        conversation = client.conversations.create()
        _append_sheet_row(
            session,
            spreadsheet_id,
            title,
            [
                str(sender),
                conversation.id,
                customer_name,
                now,
                now,
            ],
        )
        logger.info("Created customer row in Google Sheets")
        return conversation.id


def get_business_information():
    document_id = os.getenv(
        "GOOGLE_DOC_ID",
        "1gF2NADkPpLGFwEAYg9Aww94XDkvjxW6NNcPTSRwC4mo",
    )
    session = _google_session()
    url = f"https://docs.googleapis.com/v1/documents/{document_id}"
    response = session.get(url, timeout=20)
    response.raise_for_status()
    document = response.json()

    text_parts = []

    def collect_text(elements):
        for element in elements or []:
            paragraph = element.get("paragraph")
            if paragraph:
                for item in paragraph.get("elements", []):
                    text_run = item.get("textRun")
                    if text_run:
                        text_parts.append(text_run.get("content", ""))

            table = element.get("table")
            if table:
                for row in table.get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        collect_text(cell.get("content", []))

            table_of_contents = element.get("tableOfContents")
            if table_of_contents:
                collect_text(table_of_contents.get("content", []))

    collect_text(document.get("body", {}).get("content", []))
    business_info = "".join(text_parts).strip()

    if not business_info:
        raise ValueError("Google Doc contains no readable business information")

    return business_info[:25000]
