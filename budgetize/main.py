#!/usr/bin/env python3
"""
ActivoBank statement analyser
Gmail → PDF → Claude → SQLite + Prometheus metrics
"""

import anthropic
import base64
import json
import os
import sqlite3
import logging
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from prometheus_client import CollectorRegistry, Gauge, push_to_gateway


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)


SENDER_ADDRESS = os.environ["ACTIVOBANK_SENDER"]       # e.g. extratos@activobank.pt
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
PUSHGATEWAY_URL = os.environ.get("PUSHGATEWAY_URL", "http://prometheus-pushgateway:9091")
DB_PATH = Path(os.environ.get("DB_PATH", "/data/bank.db"))
GMAIL_TOKEN_PATH = Path(os.environ.get("GMAIL_TOKEN_PATH", "/secrets/gmail-token.json"))

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def gmail_service():
    creds = Credentials.from_authorized_user_file(str(GMAIL_TOKEN_PATH), GMAIL_SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("gmail", "v1", credentials=creds)


def find_unprocessed_statements(svc, already_processed: set[str]) -> list[dict]:
    """Return list of {message_id, subject, pdf_data} not yet in DB."""
    query = f"from:{SENDER_ADDRESS} has:attachment filename:pdf"
    results = svc.users().messages().list(userId="me", q=query).execute()
    messages = results.get("messages", [])

    found = []
    for msg_ref in messages:
        msg_id = msg_ref["id"]
        if msg_id in already_processed:
            log.info(f"Skipping already-processed message {msg_id}")
            continue

        msg = svc.users().messages().get(userId="me", id=msg_id, format="full").execute()
        subject = next(
            (h["value"] for h in msg["payload"]["headers"] if h["name"] == "Subject"),
            "No subject"
        )

        # Find PDF attachment
        pdf_data = None
        parts = msg["payload"].get("parts", [])
        for part in parts:
            if part.get("mimeType") == "application/pdf" or (
                part.get("filename", "").lower().endswith(".pdf")
            ):
                att_id = part["body"]["attachmentId"]
                att = svc.users().messages().attachments().get(
                    userId="me", messageId=msg_id, id=att_id
                ).execute()
                # Gmail uses URL-safe base64
                pdf_data = base64.urlsafe_b64decode(att["data"])
                break

        if pdf_data:
            found.append({"message_id": msg_id, "subject": subject, "pdf_data": pdf_data})
            log.info(f"Found statement: {subject} ({msg_id})")

    return found

# ── Claude ────────────────────────────────────────────────────────────────────


SYSTEM_PROMPT = """You are a personal finance analyser for a Portuguese bank account (ActivoBank).
Given a bank statement PDF, extract all transactions and return ONLY valid JSON — no prose, no markdown fences.

Output this exact schema:
{
  "period": { "from": "YYYY-MM-DD", "to": "YYYY-MM-DD" },
  "account": { "number": "...", "currency": "EUR" },
  "opening_balance": 0.00,
  "closing_balance": 0.00,
  "transactions": [
    {
      "date": "YYYY-MM-DD",
      "description": "...",
      "amount": -10.50,
      "category": "...",
      "merchant": "...",
      "channel": "contactless|online|transfer|direct_debit|atm|other"
    }
  ],
  "summary": {
    "total_income": 0.00,
    "total_expenses": 0.00,
    "by_category": { "category_name": 0.00 }
  },
  "flags": [
    {
      "type": "duplicate|unusual|high_frequency",
      "description": "...",
      "transaction_dates": ["YYYY-MM-DD"]
    }
  ]
}

Categories: salary, savings, loan_payment, credit_card_payment, healthcare,
groceries, transport, food_coffee, travel, utilities, subscriptions,
clothing, entertainment, transfers_out, transfers_in, fees, other

Flag rules:
- Same merchant + same amount within 7 days → potential duplicate
- Same merchant 5+ times in a month → high_frequency
- Any single transaction > €500 not salary/savings → unusual
"""


def analyse_pdf(pdf_data: bytes) -> dict:
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    pdf_b64 = base64.standard_b64encode(pdf_data).decode()

    log.info("Sending PDF to Claude...")
    response = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=4096,
        system=SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}
                },
                {"type": "text", "text": "Analyse this statement and return the JSON."}
            ]
        }]
    )

    raw = response.content[0].text.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0]
    return json.loads(raw)

# ── SQLite ────────────────────────────────────────────────────────────────────


def init_db(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS statements (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            gmail_msg_id TEXT UNIQUE,
            account      TEXT NOT NULL,
            period_from  TEXT NOT NULL,
            period_to    TEXT NOT NULL,
            raw_json     TEXT NOT NULL,
            imported_at  TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(account, period_from, period_to)
        );

        CREATE TABLE IF NOT EXISTS transactions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            statement_id INTEGER REFERENCES statements(id),
            date         TEXT NOT NULL,
            description  TEXT NOT NULL,
            amount       REAL NOT NULL,
            category     TEXT,
            merchant     TEXT,
            channel      TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_tx_date     ON transactions(date);
        CREATE INDEX IF NOT EXISTS idx_tx_category ON transactions(category);
        CREATE INDEX IF NOT EXISTS idx_tx_merchant ON transactions(merchant);
    """)
    conn.commit()


def processed_message_ids(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT gmail_msg_id FROM statements WHERE gmail_msg_id IS NOT NULL").fetchall()
    return {r[0] for r in rows}


def save_statement(conn: sqlite3.Connection, data: dict, gmail_msg_id: str) -> int:
    account = data["account"]["number"]
    period_from = data["period"]["from"]
    period_to = data["period"]["to"]

    try:
        cur = conn.execute(
            """INSERT INTO statements (gmail_msg_id, account, period_from, period_to, raw_json)
               VALUES (?,?,?,?,?)""",
            (gmail_msg_id, account, period_from, period_to, json.dumps(data))
        )
        stmt_id = cur.lastrowid
    except sqlite3.IntegrityError:
        log.warning(f"Statement {account} {period_from}→{period_to} already exists.")
        return conn.execute(
            "SELECT id FROM statements WHERE account=? AND period_from=? AND period_to=?",
            (account, period_from, period_to)
        ).fetchone()[0]

    rows = [
        (stmt_id, t["date"], t["description"], t["amount"],
         t["category"], t.get("merchant"), t["channel"])
        for t in data["transactions"]
    ]
    conn.executemany(
        """INSERT INTO transactions
           (statement_id, date, description, amount, category, merchant, channel)
           VALUES (?,?,?,?,?,?,?)""",
        rows
    )
    conn.commit()
    log.info(f"Saved {len(rows)} transactions for statement id={stmt_id}")
    return stmt_id

# ── Prometheus ────────────────────────────────────────────────────────────────


def push_metrics(data: dict):
    """Push monthly spending by category to Prometheus Pushgateway."""
    registry = CollectorRegistry()
    period = data["period"]["from"][:7]  # YYYY-MM

    income = Gauge(
        "bank_monthly_income_eur",
        "Total monthly income in EUR",
        ["period"],
        registry=registry
    )
    expenses = Gauge(
        "bank_monthly_expenses_eur",
        "Total monthly expenses in EUR",
        ["period"],
        registry=registry
    )
    by_category = Gauge(
        "bank_monthly_category_eur",
        "Monthly spending by category in EUR",
        ["period", "category"],
        registry=registry
    )
    flags_total = Gauge(
        "bank_monthly_flags_total",
        "Number of flagged transactions",
        ["period"],
        registry=registry
    )

    s = data["summary"]
    income.labels(period=period).set(s["total_income"])
    expenses.labels(period=period).set(s["total_expenses"])
    for cat, amt in s["by_category"].items():
        by_category.labels(period=period, category=cat).set(amt)
    flags_total.labels(period=period).set(len(data.get("flags", [])))

    push_to_gateway(PUSHGATEWAY_URL, job="bank_analyser", registry=registry)
    log.info(f"Pushed metrics for {period} to {PUSHGATEWAY_URL}")

# ── Main ──────────────────────────────────────────────────────────────────────


def main():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    init_db(conn)

    svc = gmail_service()
    processed = processed_message_ids(conn)
    statements = find_unprocessed_statements(svc, processed)

    if not statements:
        log.info("No new statements found.")
        return

    for stmt in statements:
        log.info(f"Processing: {stmt['subject']}")
        try:
            data = analyse_pdf(stmt["pdf_data"])
            save_statement(conn, data, stmt["message_id"])
            push_metrics(data)
            log.info(f"Done: {data['period']['from']} → {data['period']['to']}")
        except Exception as e:
            log.error(f"Failed to process {stmt['message_id']}: {e}", exc_info=True)


if __name__ == "__main__":
    main()
