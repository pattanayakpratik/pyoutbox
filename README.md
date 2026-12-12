# mailauto — Opt-In Bulk Email Sender CLI

A Python CLI for sending legitimate, opt-in bulk emails over **Standard SMTP**, backed by **CSV/JSON** recipient validation and a **SQLite** campaign & suppression database.

## Features
- **Recipient Hygiene**: Imports CSV/JSON lists (supporting `email` or `mail id` columns, plus optional per-row `Subject`, `body`, and `attachment` columns), validates syntax (plus optional `--check-mx`), normalizes & deduplicates addresses, tracks `consent_source` / `opted_in_at`, and filters against the SQLite suppression list.
- **Attachments**: Supports per-row `attachment` / `attachments` columns in CSV/JSON (multiple paths separated by `;` or `|`) as well as campaign-wide `--attach` flags.
- **Template Preview & Compliance**: Renders Jinja2 subject, plain-text, and HTML templates (or per-row CSV `Subject` and `body`), generates plain-text fallbacks, and enforces sender identity + unsubscribe links/`List-Unsubscribe` headers on marketing campaigns (use `--transactional` for service updates).
- **Test Send**: Send a `[TEST]` message to a single recipient before launching a campaign.
- **Rate-Limited & Resumable Batching**: Sends over reused SMTP connections per batch with configurable `--batch-size`, `--batch-delay`, `--email-delay`, retries for transient 4xx errors, `--dry-run`, and automatic circuit-breaker pausing when failure rates exceed `--max-failure-rate`.
- **Suppression Management**: Track unsubscribes, bounces, and complaints in SQLite (`mailauto suppress ...`).

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Copy `.env.example` to `.env` (or run `mailauto init --write-env`) and configure your SMTP credentials and sender identity:

```powershell
mailauto init --write-env
```

## Typical Workflows

### Option A: Direct CSV with `mail id`, `Subject`, `body`, and `attachment`

```powershell
mailauto import-list examples/direct_messages.csv `
  --campaign dec-notices `
  --transactional

mailauto preview --campaign dec-notices
mailauto send --campaign dec-notices --dry-run
mailauto send --campaign dec-notices --batch-size 50 --batch-delay 2
```

You can also attach files across the entire campaign with `--attach`:

```powershell
mailauto import-list examples/recipients.csv `
  --campaign launch-2026-12 `
  --subject "Monthly Update" `
  --html examples/campaign.html `
  --attach examples/sample_attachment.txt
```

### Option B: Shared Jinja2 Templates + Recipient List

1. **Import & validate recipients into a campaign**
   ```powershell
   mailauto import-list examples/recipients.csv `
     --campaign launch-2026-12 `
     --name "December Update" `
     --subject "Monthly Update for {{ name or 'Subscriber' }}" `
     --html examples/campaign.html `
     --text examples/campaign.txt `
     --approved-by "marketing-lead"
   ```

2. **Preview rendered email & recipient count**
   ```powershell
   mailauto preview --campaign launch-2026-12
   ```

3. **Send a test email**
   ```powershell
   mailauto test-send --campaign launch-2026-12 --to you@example.com
   ```

4. **Dry-run or send in batches**
   ```powershell
   mailauto send --campaign launch-2026-12 --dry-run
   mailauto send --campaign launch-2026-12 --batch-size 50 --batch-delay 2
   ```

5. **Check delivery status & manage suppressions**
   ```powershell
   mailauto status --campaign launch-2026-12
   mailauto suppress add bounced@example.com --reason bounced
   mailauto suppress list
   ```

## Running Tests

```powershell
pytest
```
