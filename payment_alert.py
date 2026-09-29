import datetime
import logging
import os
import re
import sys
import time
import gspread
import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
SPREADSHEET_NAME = "Daily/Weekly/Monthly payment to suppliers"
SERVICE_ACCOUNT_FILE = "service_account.json"
MAX_TELEGRAM_MSG_LEN = 3800  # Safe threshold below Telegram's 4096 character limit


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((gspread.exceptions.APIError, requests.exceptions.RequestException)),
    before_sleep=lambda retry_state: logging.warning(f"Retrying Google Sheets access (Attempt {retry_state.attempt_number})...")
)
def fetch_month_values():
    logging.info("Connecting to Google Sheets...")
    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        raise FileNotFoundError(f"Key file '{SERVICE_ACCOUNT_FILE}' missing.")

    gc = gspread.service_account(filename=SERVICE_ACCOUNT_FILE)
    sh = gc.open(SPREADSHEET_NAME)

    today = datetime.date.today()
    target_tab_name = today.strftime("%B %Y")  # e.g., "September 2026"

    try:
        sheet = sh.worksheet(target_tab_name)
        logging.info(f"Successfully opened worksheet tab: '{target_tab_name}'")
    except gspread.exceptions.WorksheetNotFound:
        logging.warning(f"Tab '{target_tab_name}' not found. Defaulting to first tab.")
        sheet = sh.sheet1

    return sheet.get_all_values()


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type(requests.exceptions.RequestException),
    before_sleep=lambda retry_state: logging.warning(f"Retrying Telegram message delivery (Attempt {retry_state.attempt_number})...")
)
def post_telegram_chunk(message_text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise ValueError("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID environment variable is missing.")

    clean_token = TELEGRAM_BOT_TOKEN.strip()
    clean_chat_id = TELEGRAM_CHAT_ID.strip()

    url = f"https://api.telegram.org/bot{clean_token}/sendMessage"
    payload = {
        "chat_id": clean_chat_id,
        "text": message_text,
    }
    response = requests.post(url, json=payload, timeout=10)

    if not response.ok:
        logging.error(f"Telegram API response ({response.status_code}): {response.text}")

    response.raise_for_status()
    return response.json()


def send_telegram_alert(message_lines):
    """Splits long messages into safe chunks under Telegram's character limit."""
    chunk = ""
    for line in message_lines:
        if len(chunk) + len(line) + 1 > MAX_TELEGRAM_MSG_LEN:
            post_telegram_chunk(chunk)
            time.sleep(1)  # Avoid Telegram rate limits
            chunk = line + "\n"
        else:
            chunk += line + "\n"

    if chunk.strip():
        post_telegram_chunk(chunk)


def parse_travel_date(date_val):
    if not date_val:
        return None

    cleaned_str = str(date_val).strip()
    if cleaned_str.lower() in ("q", "", "none"):
        return None

    # Parse ISO format (e.g. 2026-09-05 00:00:00 or 2026-09-05)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(cleaned_str, fmt).date()
        except ValueError:
            pass

    # Handle ranges with hyphens e.g., "02 - 04 September 2026" or "28 Sep - 01 Oct 2026"
    if "-" in cleaned_str:
        parts = cleaned_str.split("-")
        first_part = parts[0].strip()
        second_part = parts[1].strip()

        first_words = first_part.split()
        second_words = second_part.split()

        if len(first_words) == 1:  # e.g., "02"
            cleaned_str = f"{first_words[0]} {' '.join(second_words[1:])}"
        elif len(first_words) == 2:  # e.g., "28 Sep"
            year = second_words[-1]
            cleaned_str = f"{first_part} {year}"

    for fmt in ("%d %B %Y", "%d %b %Y", "%d-%b-%Y", "%d-%B-%Y"):
        try:
            return datetime.datetime.strptime(cleaned_str, fmt).date()
        except ValueError:
            continue

    return None


def parse_amount(amount_str):
    if not amount_str:
        return 0.0

    cleaned = re.sub(r"[^\d.]", "", str(amount_str))
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def main():
    try:
        all_rows = fetch_month_values()
    except Exception as e:
        logging.error(f"Error reading Google Sheets: {e}")
        sys.exit(1)

    if len(all_rows) < 2:
        logging.info("Sheet contains no data rows.")
        sys.exit(0)

    # Detect header indexes dynamically from Row 1
    header_row = [str(cell).strip().lower() for cell in all_rows[0]]

    col_supplier = next((i for i, h in enumerate(header_row) if "supplier" in h), 2)
    col_service = next((i for i, h in enumerate(header_row) if "service" in h), 3)
    col_date = next((i for i, h in enumerate(header_row) if "travel date" in h or "date" in h), 4)
    col_amount = next((i for i, h in enumerate(header_row) if "need to pay" in h or "fund" in h), 5)
    col_status = next((i for i, h in enumerate(header_row) if "status" in h), 7)

    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)
    today_str = today.strftime("%Y-%m-%d")
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")

    due_tomorrow = []
    due_today = []
    overdue_unpaid = []

    # Process all rows starting from row 2
    for row in all_rows[1:]:
        if len(row) <= max(col_supplier, col_date, col_amount, col_status):
            continue

        status = str(row[col_status]).strip().lower()
        supplier = str(row[col_supplier]).strip()

        # Skip paid rows or invalid rows
        if status == "paid" or not supplier or supplier.lower() == "q":
            continue

        service = str(row[col_service]).strip() if len(row) > col_service else ""
        raw_date = str(row[col_date]).strip()
        raw_amount = row[col_amount]

        row_date = parse_travel_date(raw_date)
        if not row_date:
            continue

        amount = parse_amount(raw_amount)
        item_details = (supplier, service, amount, row_date.strftime("%d %b"))

        if row_date == tomorrow:
            due_tomorrow.append(item_details)
        elif row_date == today:
            due_today.append(item_details)
        elif row_date < today:
            overdue_unpaid.append(item_details)

    # Build Telegram Notification
    if due_tomorrow or due_today or overdue_unpaid:
        message_lines = [f"📋 Payment Alert Summary ({today_str})\n"]

        if due_tomorrow:
            message_lines.append(f"⏰ DUE TOMORROW ({tomorrow_str})")
            subtotal = sum(amt for _, _, amt, _ in due_tomorrow)
            for supp, srv, amt, _ in due_tomorrow:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • {supp}{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  Subtotal: USD {subtotal:,.2f}\n")

        if due_today:
            message_lines.append(f"🚨 DUE TODAY ({today_str})")
            subtotal = sum(amt for _, _, amt, _ in due_today)
            for supp, srv, amt, _ in due_today:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • {supp}{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  Subtotal: USD {subtotal:,.2f}\n")

        if overdue_unpaid:
            message_lines.append(f"⚠️ OVERDUE / PENDING")
            subtotal = sum(amt for _, _, amt, _ in overdue_unpaid)
            for supp, srv, amt, dt in overdue_unpaid:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • {supp}{srv_str} [{dt}]: USD {amt:,.2f}")
            message_lines.append(f"  Subtotal: USD {subtotal:,.2f}\n")

        grand_total = sum(amt for _, _, amt, _ in due_tomorrow + due_today + overdue_unpaid)
        message_lines.append(f"💰 Grand Total Outstanding: USD {grand_total:,.2f}")

        try:
            send_telegram_alert(message_lines)
            logging.info("Alert delivered to Telegram successfully.")
        except Exception as e:
            logging.error(f"Failed sending Telegram alert: {e}")
            sys.exit(1)
    else:
        logging.info("No pending or upcoming payments found today.")


if __name__ == "__main__":
    main()
