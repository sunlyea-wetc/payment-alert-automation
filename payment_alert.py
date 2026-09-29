import datetime
import json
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
GCP_KEY_ENV = os.getenv("GCP_SERVICE_ACCOUNT_KEY")
SPREADSHEET_NAME = "Daily/Weekly/Monthly payment to suppliers"
SERVICE_ACCOUNT_FILE = "service_account.json"
MAX_TELEGRAM_MSG_LEN = 3800


def get_gspread_client():
    if os.path.exists(SERVICE_ACCOUNT_FILE) and os.path.getsize(SERVICE_ACCOUNT_FILE) > 0:
        return gspread.service_account(filename=SERVICE_ACCOUNT_FILE)

    if not GCP_KEY_ENV:
        raise ValueError("Neither service_account.json nor GCP_SERVICE_ACCOUNT_KEY environment variable was found.")

    raw_key = GCP_KEY_ENV.strip()
    try:
        credentials_dict = json.loads(raw_key)
    except json.JSONDecodeError:
        cleaned_key = raw_key.strip("'\"").replace("\\n", "\n")
        credentials_dict = json.loads(cleaned_key)

    return gspread.service_account_from_dict(credentials_dict)


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception_type((gspread.exceptions.APIError, requests.exceptions.RequestException)),
    before_sleep=lambda retry_state: logging.warning(f"Retrying Google Sheets access (Attempt {retry_state.attempt_number})...")
)
def fetch_month_values():
    logging.info("Connecting to Google Sheets...")
    gc = get_gspread_client()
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

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN.strip()}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID.strip(),
        "text": message_text,
    }
    response = requests.post(url, json=payload, timeout=10)
    response.raise_for_status()
    return response.json()


def send_telegram_alert(message_lines):
    chunk = ""
    for line in message_lines:
        if len(chunk) + len(line) + 1 > MAX_TELEGRAM_MSG_LEN:
            post_telegram_chunk(chunk)
            time.sleep(1)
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

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(cleaned_str, fmt).date()
        except ValueError:
            pass

    if "-" in cleaned_str:
        parts = cleaned_str.split("-")
        first_part = parts[0].strip()
        second_part = parts[1].strip()

        first_words = first_part.split()
        second_words = second_part.split()

        if len(first_words) == 1:
            cleaned_str = f"{first_words[0]} {' '.join(second_words[1:])}"
        elif len(first_words) == 2:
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

    if not all_rows:
        logging.info("Sheet contains no data.")
        sys.exit(0)

    # Scan top rows to locate the actual header row
    header_row_index = 0
    header_row = []

    for idx, row in enumerate(all_rows[:10]):
        row_lower = [str(cell).strip().lower() for cell in row]
        if any("supplier" in cell or "service" in cell or "travel date" in cell for cell in row_lower):
            header_row_index = idx
            header_row = row_lower
            break

    if not header_row:
        header_row = [str(cell).strip().lower() for cell in all_rows[0]]

    logging.info(f"Header Row Index: {header_row_index}, Headers: {header_row}")

    # Map column indices dynamically
    col_code = next(
        (i for i, h in enumerate(header_row) if any(k in h for k in ["booking", "code", "ref", "id", "file", "no"])),
        0
    )
    col_supplier = next((i for i, h in enumerate(header_row) if "supplier" in h), 2)
    col_service = next((i for i, h in enumerate(header_row) if "service" in h), 3)
    col_date = next((i for i, h in enumerate(header_row) if "travel date" in h or "date" in h), 4)
    col_amount = next((i for i, h in enumerate(header_row) if "need to pay" in h or "fund" in h or "amount" in h or "pay" in h), 5)
    col_status = next((i for i, h in enumerate(header_row) if "status" in h), 7)

    today = datetime.date.today()
    tomorrow = today + datetime.timedelta(days=1)
    today_str = today.strftime("%Y-%m-%d")
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")

    due_today = []
    due_tomorrow = []

    for row in all_rows[header_row_index + 1:]:
        if len(row) <= max(col_supplier, col_date, col_amount, col_status):
            continue

        status = str(row[col_status]).strip().lower()
        supplier = str(row[col_supplier]).strip()

        if status == "paid" or not supplier or supplier.lower() == "q":
            continue

        # Extract booking code: check mapped col, fallback to col 0, 1, or 2
        booking_code = ""
        if len(row) > col_code and row[col_code].strip():
            booking_code = row[col_code].strip()

        if not booking_code:
            for fallback_idx in [0, 1, 2]:
                if len(row) > fallback_idx and row[fallback_idx].strip() and row[fallback_idx].strip() != supplier:
                    booking_code = row[fallback_idx].strip()
                    break

        service = str(row[col_service]).strip() if len(row) > col_service else ""
        raw_date = str(row[col_date]).strip()
        raw_amount = row[col_amount]

        row_date = parse_travel_date(raw_date)
        if not row_date:
            continue

        amount = parse_amount(raw_amount)
        item_details = (booking_code, supplier, service, amount)

        if row_date == today:
            due_today.append(item_details)
        elif row_date == tomorrow:
            due_tomorrow.append(item_details)

    if due_today or due_tomorrow:
        message_lines = [f"📋 Payment Alert Summary ({today_str})\n"]

        if due_today:
            message_lines.append(f"🚨 DUE TODAY ({today_str})")
            subtotal = sum(amt for _, _, _, amt in due_today)
            for code, supp, srv, amt in due_today:
                code_str = f"[{code}] " if code else ""
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • {code_str}{supp}{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  Subtotal: USD {subtotal:,.2f}\n")

        if due_tomorrow:
            message_lines.append(f"⏰ DUE TOMORROW ({tomorrow_str})")
            subtotal = sum(amt for _, _, _, amt in due_tomorrow)
            for code, supp, srv, amt in due_tomorrow:
                code_str = f"[{code}] " if code else ""
                srv_str = f" ({srv})" if srv else ""
                message_lines.append(f"  • {code_str}{supp}{srv_str}: USD {amt:,.2f}")
            message_lines.append(f"  Subtotal: USD {subtotal:,.2f}\n")

        grand_total = sum(amt for _, _, _, amt in due_today + due_tomorrow)
        message_lines.append(f"💰 Grand Total Due: USD {grand_total:,.2f}")

        try:
            send_telegram_alert(message_lines)
            logging.info("Alert delivered to Telegram successfully.")
        except Exception as e:
            logging.error(f"Failed sending Telegram alert: {e}")
            sys.exit(1)
    else:
        logging.info("No payments due today or tomorrow.")


if __name__ == "__main__":
    main()
