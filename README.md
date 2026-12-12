# mailauto — Python Bulk Email Sender CLI

A Python CLI for sending tailored emails from a CSV file (such as job applications with a shared resume) or opt-in bulk campaigns over **Standard SMTP**, backed by **SQLite** tracking and suppression management.

## Features
- **One-Command CSV Sending (`send-csv`)**: Read `mail id`, `Subject`, and `body` directly from a CSV file and attach the same resume/file across all emails (`--resume path/to/resume.pdf` or `--attach path/to/file.pdf`), or mix in per-row `attachment` paths.
- **Recipient Hygiene**: Validates email syntax (plus optional `--check-mx`), normalizes & deduplicates addresses, checks attachment files exist before sending, and filters against the SQLite suppression list.
- **Template Preview & Compliance**: Supports both direct per-row CSV messages (`send-csv`) and shared Jinja2 HTML/text templates (`import-list` / `preview` / `send`) with `List-Unsubscribe` enforcement for marketing campaigns.
- **Rate-Limited & Resumable Batching**: Sends over reused SMTP connections with configurable `--batch-size`, `--batch-delay`, `--email-delay`, transient 4xx retries, `--dry-run`, and a failure-rate circuit breaker.

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
mailauto init --write-env

# Optional: install global launchers into ~/.local/bin (Git Bash, PowerShell, CMD)
powershell -ExecutionPolicy Bypass -File .\scripts\install-global.ps1
```

Edit `.env` with your SMTP server details (e.g. Gmail App Password, Outlook, or custom SMTP) and sender identity. When running `mailauto` from another folder, it checks `./.env` first, then `~/.mailauto/.env`, then this repository's `.env`.

## Workflow 1: Job Applications / Tailored CSV + Same Resume (`send-csv`)

Prepare a CSV like [examples/job_applications.csv](examples/job_applications.csv) with `mail id`, `Subject`, and `body` columns:

1. **Dry-run & preview first** (no emails sent):
   ```powershell
   mailauto send-csv examples/job_applications.csv --resume path/to/resume.pdf --dry-run
   ```

2. **Create Gmail/IMAP Drafts instead of sending immediately** (`drafts-csv` or `--draft`):
   ```powershell
   mailauto drafts-csv examples/job_applications.csv --resume path/to/resume.pdf
   ```
   Later, send those drafts directly from the terminal (and clean them from Gmail Drafts):
   ```powershell
   mailauto send-drafts
   ```

3. **Or send directly with rate limiting** (prompts for confirmation unless `--yes` is passed):
   ```powershell
   mailauto send-csv examples/job_applications.csv --resume path/to/resume.pdf
   ```

4. **Check sent/drafted/failed logs**:
   ```powershell
   mailauto status
   ```

## Workflow 2: Shared Jinja2 Templates + Opt-In Newsletter List

1. **Import & validate recipients**:
   ```powershell
   mailauto import-list examples/recipients.csv `
     --campaign launch-2026-12 `
     --name "December Update" `
     --subject "Monthly Update for {{ name or 'Subscriber' }}" `
     --html examples/campaign.html `
     --text examples/campaign.txt `
     --approved-by "marketing-lead"
   ```
2. **Preview & test-send**:
   ```powershell
   mailauto preview --campaign launch-2026-12
   mailauto test-send --campaign launch-2026-12 --to you@example.com
   ```
3. **Send in batches & manage suppressions**:
   ```powershell
   mailauto send --campaign launch-2026-12 --dry-run
   mailauto send --campaign launch-2026-12 --batch-size 50 --batch-delay 2
   mailauto suppress add bounced@example.com --reason bounced
   ```

## Running Tests

```powershell
pytest
```
