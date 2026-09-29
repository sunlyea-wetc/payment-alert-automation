import datetime
import logging
import os
import re
import sys
import gspread
import requests
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

# Configuration from Environment Variables
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
SPREADSHEET_NAME = "Daily/Weekly/Monthly payment to suppliers"
SERVICE_ACCOUNT_FILE = "service_account.json"


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((gspread.exceptions.APIError, requests.exceptions.RequestException)),
    before_sleep=lambda retry_state: logging.warning(f"Retrying Google Sheets access (Attempt {retry_state.attempt_number})...")
)
def fetch_month_records():
    logging.info("Connecting to Google Sheets...")
    if not os.path.exists(SERVICE_ACCOUNT_FILE):
        raise FileNotFoundError(f"Key file '{SERVICE_ACCOUNT_FILE}' missing.")

    gc = gspread.service_account(filename=SERVICE_ACCOUNT_FILE)
    sh = gc.open(SPREADSHEET_NAME)

    # Determine tab name based on current date (e.g., "September 2026")
    today = datetime.date.today()
    target_tab_name = today.strftime("%B %Y")  # Full month name + year

    try:
        sheet = sh.worksheet(target_tab_name)
        logging.info(f"Successfully opened worksheet tab: '{target_tab_name}'")
    except gspread.exceptions.WorksheetNotFound:
        logging.warning(f"Tab '{target_tab_name}' not found. Falling back to the first active sheet.")
        sheet = sh.sheet1

    return sheet.get_all_records()


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type(requests.exceptions.RequestException),
    before_sleep=lambda retry_state: logging.warning(f"Retrying Telegram message delivery (Attempt {retry_state.attempt_number})...")
)
def send_telegram_alert(message_text):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_text,
        "parse_mode": "Markdown",
    }
    response = requests.post(url, json=payload, timeout=10)
    response.raise_for_status()
    return response.json()


def parse_travel_date(date_str):
    """
    Parses dates like '5 September 2026' or '02 - 04 September 2026'.
    Returns the target payment due date (using the start date of a range).
    """
    if not date_str:
        return None

    cleaned_str = date_str.strip()

    # Handle range format e.g. "02 - 04 September 2026"
    if "-" in cleaned_str:
        parts = cleaned_str.split("-")
        start_day = parts[0].strip()
        end_part = parts[1].strip()  # e.g., "04 September 2026"
        cleaned_str = f"{start_day} {' '.join(end_part.split()[1:])}"

    # Parse date string (e.g., "2 September 2026" or "02 September 2026")
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.datetime.strptime(cleaned_str, fmt).date()
        except ValueError:
            continue

    return None


def parse_amount(amount_str):
    """
    Cleans strings like 'USD 110.00' or '$1,200.00' to float 110.0.
    """
    if not amount_str:
        return 0.0

    # Extract digits and decimal point
    cleaned = re.sub(r"[^\d.]", "", str(amount_str))
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def main():
    try:
        records = fetch_month_records()
    except Exception as e:
        logging.error(f"Error reading Google Sheets: {e}")
        sys.exit(1)

    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)
    today_str = today.strftime("%Y-%m-%d")
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")

    due_tomorrow = []
    due_today = []
    overdue_unpaid = []

    for idx, row in enumerate(records, start=2):
        status = str(row.get("Payment Status", "")).strip().lower()

        # Ignore rows that are marked as Paid or empty rows
        if status == "paid" or not row.get("Suppliers"):
            continue

        supplier = str(row.get("Suppliers", "Unknown")).strip()
        service = str(row.get("Kind of Services", "")).strip()
        raw_date = str(row.get("Travel Date", "")).strip()
        raw_amount = row.get("$$$ need to pay (Same with Fund)", "0")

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

    # Construct Telegram Alert
    if due_tomorrow or due_today or overdue_unpaid:
        message_lines = [f"📋 *Payment Alert Summary ({today_str})*\n"]

        if due_tomorrow:
            message_lines.append(f"⏰ *DUE TOMORROW ({tomorrow_str})*")
            subtotal = sum(amt for _, _, amt, _ in due_tomorrow)
            for supp, srv, amt, dt in due_tomorrow:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • *{supp}*{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  *Subtotal*: USD {subtotal:,.2f}\n")

        if due_today:
            message_lines.append(f"🚨 *DUE TODAY ({today_str})*")
            subtotal = sum(amt for _, _, amt, _ in due_today)
            for supp, srv, amt, dt in due_today:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • *{supp}*{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  *Subtotal*: USD {subtotal:,.2f}\n")

        if overdue_unpaid:
            message_lines.append(f"⚠️ *OVERDUE / PENDING*")
            subtotal = sum(amt for _, _, amt, _ in overdue_unpaid)
            for supp, srv, amt, dt in overdue_unpaid:
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • *{supp}*{srv_str} [{dt}]: USD {amt:,.2f}")
            message_lines.append(f"  *Subtotal*: USD {subtotal:,.2f}\n")

        grand_total = sum(amt for _, _, amt, _ in due_tomorrow + due_today + overdue_unpaid)
        message_lines.append(f"💰 *Grand Total Outstanding*: USD {grand_total:,.2f}")

        try:
            send_telegram_alert("\n".join(message_lines))
            logging.info("Alert delivered to Telegram successfully.")
        except Exception as e:
            logging.error(f"Failed sending Telegram alert: {e}")
            sys.exit(1)
    else:
        logging.info("No pending or upcoming payments found today.")


if __name__ == "__main__":
    main()
