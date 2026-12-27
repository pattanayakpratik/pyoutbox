# PyOutbox

**PyOutbox** (`pyoutbox`) is a fast, multi-provider Python CLI and library for sending single or bulk tailored emails, reading and replying to existing mail, managing multiple accounts, and inspecting, sending, or deleting server-side drafts over standard **SMTP** and **IMAP**.

## Installation

```bash
pip install pyoutbox
```

Optional DNS/MX domain verification and browser OAuth2 support:

```bash
pip install "pyoutbox[mx]"
pip install "pyoutbox[oauth]"
```

## Key Features

- **Multi-Provider Account Profiles**: Built-in presets and domain auto-detection for **Gmail**, **Outlook / Office 365**, **Yahoo**, **Zoho**, **iCloud**, and custom SMTP/IMAP domains.
- **Inbox Reading & Threaded Replies (IMAP)**: Browse folders, search unread or filtered messages, read full bodies safely (`BODY.PEEK[]`), download attachments, toggle read/unread status, and send or draft threaded replies (`pyoutbox inbox`).
- **Tailored Bulk CSV & JSON Campaigns**: Read `email` / `mail id`, `Subject`, `body`, `html_body`, `cc`, `bcc`, `attachment`, and `inline` columns with automatic deduplication, validation, and shared attachments (`--attach`).
- **Single-Email Sending From Any Format**: Send or save drafts from `.txt`, `.md`, `.html`, `.json`, `.eml`, or inline CLI flags (`--to`, `--cc`, `--bcc`, `--subject`, `--body`).
- **Server Drafts Workflow (IMAP)**: Create drafts (`drafts-csv`), list **any** existing drafts in your mailbox (`drafts list`), inspect headers/body/attachments (`drafts show`), send from the terminal (`drafts send`, `send-drafts`), and delete unwanted drafts (`drafts delete`).
- **Outreach Automation & Diagnostics**: Cross-campaign duplicate guard (`--skip-previously-sent`), follow-up draft generator (`pyoutbox follow-up`), randomized send pacing (`--jitter MIN-MAX`), account health checks (`pyoutbox doctor`), and IMAP bounce syncing (`suppress sync-bounces`).
- **Fast & Reliable**: Persistent batch SMTP connections, cached attachment reads, `--fast` mode, live progress bar, SQLite delivery tracking, suppression lists, and a failure-rate circuit breaker.

## Quick Start

### 1. Configure an Email Account

Save one or more named profiles (passwords are prompted securely and stored locally in `~/.pyoutbox/accounts.json`):

```bash
pyoutbox account add personal --email you@gmail.com --from-name "Your Name" --default
pyoutbox account add work --email you@outlook.com --from-name "Your Name"
pyoutbox account list
pyoutbox account use work
```

Or initialize a local `.env` file:

```bash
pyoutbox init --write-env
```

### 2. Send or Draft Tailored Emails From CSV

Given a CSV with `mail id`, `Subject`, and `body` columns (plus optional `cc`, `bcc`, `html_body`, `attachment`):

```bash
# Preview and validate without sending
pyoutbox send-csv contacts.csv --attach proposal.pdf --dry-run

# Create IMAP/Gmail drafts with a shared attachment
pyoutbox drafts-csv contacts.csv --attach proposal.pdf

# Send the saved drafts later from the terminal (and clean up server drafts)
pyoutbox send-drafts --fast

# Or send directly in batches
pyoutbox send-csv contacts.csv --attach proposal.pdf --fast
```

### 3. Send a Single Email (`.txt`, `.md`, `.html`, `.json`, `.eml`, or CLI Flags)

```bash
# Send directly from a formatted .txt, .md, .json, or .eml file
pyoutbox send-file message.txt
pyoutbox send-file message.md --draft

# Send with inline CLI flags
pyoutbox quick-send --to partner@company.com --cc lead@company.com --subject "Project Update" --body "Please find the latest deck attached." --attach deck.pdf
```

Example `message.txt`:

```text
To: partner@company.com
Cc: team@company.com
Subject: Quarterly Project Update
Attachment: deck.pdf

Hi Team,

Please find the latest deck attached for your review.
```

### 4. Read & Reply to Existing Emails (`inbox`)

Browse folders, search unread or recent messages, inspect bodies safely without marking read (`BODY.PEEK[]`), download attachments, and send threaded replies:

```bash
pyoutbox inbox folders
pyoutbox inbox list --unread --limit 20
pyoutbox inbox list --from partner@company.com --subject "Proposal"
pyoutbox inbox read 104 --save-attachments ./downloads
pyoutbox inbox mark 104 --unread
pyoutbox inbox reply 104 --body "Received with thanks — let's schedule a call." --draft
pyoutbox inbox reply 104 --body "Sounds good!" --all
```

### 5. List, Inspect, Send & Delete Existing Mailbox Drafts

Works with any drafts in your mail server's Drafts folder (including drafts written in Gmail or Outlook webmail):

```bash
pyoutbox drafts list
pyoutbox drafts show 101
pyoutbox drafts show 101 --save-attachments ./downloads
pyoutbox drafts send --uid 101 --uid 102
pyoutbox drafts send --all --fast
pyoutbox drafts delete --uid 101 --dry-run
pyoutbox drafts delete --uid 101 --yes
pyoutbox drafts delete --all
```

### 6. Reusable Jinja2 Campaigns, Follow-Ups & Suppression Lists

```bash
pyoutbox import-list subscribers.csv --campaign dec-update --skip-previously-sent --subject "Update for {{ name or 'Subscriber' }}" --html template.html --text template.txt
pyoutbox preview --campaign dec-update
pyoutbox send --campaign dec-update --batch-size 50 --jitter 0.5-2.0
pyoutbox follow-up --campaign dec-update --after-days 7 --body "Following up on my earlier note, {{ name or 'there' }}."
pyoutbox status --campaign dec-update
pyoutbox suppress add bounced@example.com --reason bounced
pyoutbox suppress sync-bounces --limit 100
```

### 7. Diagnostics & Optional Browser OAuth2

```bash
# Verify config, SMTP TLS/auth, and IMAP INBOX/Drafts access (never prints secrets)
pyoutbox doctor
pyoutbox account test --profile work

# Optional: Gmail browser-link OAuth2 login (auto-refreshes tokens silently)
pyoutbox account login-google --client-secrets client_secret.json --email you@gmail.com --name gmail-oauth
```

## Using as a Python Module

Run the CLI via Python:

```bash
python -m pyoutbox --help
```

Or import PyOutbox in your own scripts:

```python
from pyoutbox import load_config, send_quick_email

cfg = load_config(require_smtp=True, require_sender=True)
send_quick_email(
    config=cfg,
    to_email="partner@company.com",
    subject="Project Update",
    body="Please find the latest deck attached.",
    attachments=["deck.pdf"],
)
```

## Supported Provider Presets

| Provider | SMTP Host | Port / Security | IMAP Host |
| --- | --- | --- | --- |
| `gmail` | `smtp.gmail.com` | `587` (`starttls`) | `imap.gmail.com` |
| `outlook` | `smtp.office365.com` | `587` (`starttls`) | `outlook.office365.com` |
| `yahoo` | `smtp.mail.yahoo.com` | `465` (`ssl`) | `imap.mail.yahoo.com` |
| `zoho` | `smtp.zoho.com` | `587` (`starttls`) | `imap.zoho.com` |
| `icloud` | `smtp.mail.me.com` | `587` (`starttls`) | `imap.mail.me.com` |
| `custom` | User-defined | User-defined | User-defined |

## Development & Testing

```bash
git clone https://github.com/pattanayakpratik/pyoutbox.git
cd pyoutbox
python -m venv .venv
pip install -e ".[dev]"
ruff check src tests
mypy src
pytest
```
