# PyOutbox (`pyoutbox`)

A Python CLI for sending single or bulk tailored emails, rich HTML/text messages with CC/BCC & attachments, managing multiple email accounts/providers, and creating or sending mailbox drafts over **Standard SMTP & IMAP**.

## Features
- **Multiple Providers & Account Profiles**: Built-in presets for **Gmail**, **Outlook/Office365**, **Yahoo**, **Zoho**, **iCloud**, and custom SMTP/IMAP domains (`pyoutbox account add/list/use/remove`, `--profile <name>`).
- **Single-Mail From Any File or Flags (`send-file`, `quick-send`)**: Send or draft a single email from `.txt`, `.md`, `.html`, `.json`, `.eml`, or inline CLI flags (`--to`, `--cc`, `--bcc`, `--subject`, `--body`/`--html`/`--text`, `--attach`, `--inline`, `--draft`).
- **One-Command CSV Sending & Drafts (`send-csv`, `drafts-csv`)**: Read `mail id`/`email`, `Subject`, `body`, `html_body`, `cc`, `bcc`, `attachment`, and `inline` columns from CSV/JSON and attach a shared file (`--resume path/to/resume.pdf` or `--attach`).
- **Send ANY Server Drafts (`drafts list`, `drafts send`)**: List and send drafts directly from your Gmail/Outlook/Yahoo Drafts folder (even drafts created manually in webmail), and send CLI-tracked drafts via `pyoutbox send-drafts`.
- **Fast & Reliable**: Persistent batch SMTP connections, attachment byte caching, `--fast` mode, live progress bar, SQLite tracking, suppression lists, and a failure-rate circuit breaker.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# Install global bash/PowerShell/CMD launchers into ~/.local/bin
powershell -ExecutionPolicy Bypass -File .\scripts\install-global.ps1
```

### Add Multiple Email Accounts (Recommended)

```powershell
# Auto-detects Gmail, Outlook, Yahoo, Zoho, or iCloud SMTP/IMAP settings
pyoutbox account add personal --email you@gmail.com --from-name "Your Name" --default
pyoutbox account add work --email you@outlook.com --provider outlook --from-name "Your Name"
pyoutbox account list
pyoutbox account use work
```

Or use a `.env` file (`pyoutbox init --write-env`, or `pyoutbox account import-env personal` to import an existing `.env`).

## Common Workflows

### 1. Job Applications / Tailored CSV + Same Resume
```powershell
pyoutbox drafts-csv examples/job_applications.csv --resume path/to/resume.pdf
pyoutbox send-drafts --fast

# Or send directly without creating drafts first:
pyoutbox send-csv examples/job_applications.csv --resume path/to/resume.pdf --fast
```

### 2. Send a Single Email From `.txt`, `.md`, `.html`, `.json`, `.eml`, or CLI Flags
```powershell
# From a single .txt / .md / .json / .eml file (see examples/single_email.txt):
pyoutbox send-file examples/single_email.txt
pyoutbox send-file examples/single_email.txt --draft

# Or pass a plain body-only .txt/.md/.html file with --to and --subject:
pyoutbox quick-send --file body.txt --to hr@company.com --subject "Hello" --attach resume.pdf

# Or inline flags without any file:
pyoutbox quick-send --to hr@company.com --cc lead@company.com `
  --subject "Hello" --body "Please see attached." --attach resume.pdf
```

### 3. List & Send ANY Drafts in Your Mailbox (Even Created in Webmail)
```powershell
pyoutbox drafts list
pyoutbox drafts send --uid 101 --uid 102
pyoutbox drafts send --all --fast
```

### 4. Shared Jinja2 Templates + Opt-In Newsletter List
```powershell
pyoutbox import-list examples/recipients.csv `
  --campaign launch-2026-12 `
  --subject "Monthly Update for {{ name or 'Subscriber' }}" `
  --html examples/campaign.html --text examples/campaign.txt

pyoutbox preview --campaign launch-2026-12
pyoutbox send --campaign launch-2026-12 --batch-size 50 --batch-delay 1
pyoutbox suppress add bounced@example.com --reason bounced
```

## Running Tests

```powershell
pytest
```

## Using as a Python Module (`python -m pyoutbox` or `import pyoutbox`)

Run the CLI as a Python module:

```powershell
python -m pyoutbox --help
python -m pyoutbox send-file examples/single_email.txt --dry-run
```

Or import PyOutbox directly in your own Python scripts:

```python
from pyoutbox import load_config, send_quick_email

cfg = load_config(require_smtp=True, require_sender=True)
send_quick_email(
    config=cfg,
    to_email="hr@company.com",
    subject="Application",
    body="Please find my resume attached.",
    attachments=["resume.pdf"],
)
```
