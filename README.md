# mailauto — Universal Python Email CLI

A Python CLI for sending tailored emails, rich HTML/text messages with CC/BCC & attachments, managing multiple email accounts/providers, and creating or sending mailbox drafts over **Standard SMTP & IMAP**.

## Features
- **Multiple Providers & Account Profiles**: Built-in presets for **Gmail**, **Outlook/Office365**, **Yahoo**, **Zoho**, **iCloud**, and custom SMTP/IMAP domains (`mailauto account add/list/use/remove`, `--profile <name>`).
- **One-Command CSV Sending & Drafts (`send-csv`, `drafts-csv`)**: Read `mail id`/`email`, `Subject`, `body`, `html_body`, `cc`, `bcc`, `attachment`, and `inline` columns from CSV/JSON and attach a shared file (`--resume path/to/resume.pdf` or `--attach`).
- **Ad-Hoc CLI Sending (`quick-send`)**: Send or draft a single email directly from the terminal without creating a CSV (`--to`, `--cc`, `--bcc`, `--subject`, `--body`/`--html`/`--text`, `--attach`, `--inline`, `--draft`).
- **Send ANY Server Drafts (`drafts list`, `drafts send`)**: List and send drafts directly from your Gmail/Outlook/Yahoo Drafts folder (even drafts created manually in webmail), and send CLI-tracked drafts via `mailauto send-drafts`.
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
mailauto account add personal --email you@gmail.com --from-name "Your Name" --default
mailauto account add work --email you@outlook.com --provider outlook --from-name "Your Name"
mailauto account list
mailauto account use work
```

Or use a `.env` file (`mailauto init --write-env`).

## Common Workflows

### 1. Job Applications / Tailored CSV + Same Resume
```powershell
mailauto drafts-csv examples/job_applications.csv --resume path/to/resume.pdf
mailauto send-drafts --fast

# Or send directly without creating drafts first:
mailauto send-csv examples/job_applications.csv --resume path/to/resume.pdf --fast
```

### 2. Quick Single Email Without a CSV
```powershell
mailauto quick-send --to hr@company.com --cc lead@company.com `
  --subject "Hello" --body "Please see attached." --attach resume.pdf

# Or save as a draft with an HTML file & inline image:
mailauto quick-send --to user@example.com --subject "Update" `
  --html newsletter.html --inline logo.png --draft --profile work
```

### 3. List & Send ANY Drafts in Your Mailbox (Even Created in Webmail)
```powershell
mailauto drafts list
mailauto drafts send --uid 101 --uid 102
mailauto drafts send --all --fast
```

### 4. Shared Jinja2 Templates + Opt-In Newsletter List
```powershell
mailauto import-list examples/recipients.csv `
  --campaign launch-2026-12 `
  --subject "Monthly Update for {{ name or 'Subscriber' }}" `
  --html examples/campaign.html --text examples/campaign.txt

mailauto preview --campaign launch-2026-12
mailauto send --campaign launch-2026-12 --batch-size 50 --batch-delay 1
mailauto suppress add bounced@example.com --reason bounced
```

## Running Tests

```powershell
pytest
```
