# Changelog

All notable changes to **PyOutbox** (`pyoutbox`) are documented in this file.

## [0.2.0] — 2026-12-21

### Added
- **Account Diagnostics (`pyoutbox doctor` & `pyoutbox account test`)**: verifies config resolution, SMTP TLS/auth, and IMAP `INBOX`/Drafts access without printing passwords or tokens.
- **Automatic Bounce Sync (`pyoutbox suppress sync-bounces`)**: scans IMAP folders safely with `BODY.PEEK[]` for RFC 3464 DSN and `550` bounce notices, recording bounced addresses in SQLite suppressions (`--dry-run` supported).
- **Optional OAuth2 / XOAUTH2 (`pip install "pyoutbox[oauth]"`)**:
  - `pyoutbox account login-google` interactive browser-link login with persistent `oauth_*` credential storage (`0o600` permissions) and silent stdlib token refresh on `load_config()`.
  - `XOAUTH2` authentication paths in `SmtpTransport` and `ImapDraftTransport`.
- **Engineering Tooling & Docs**: added `ruff` and `mypy` configuration and CI lint job, updated GitHub Actions to Node.js 24 native major versions, added `CHANGELOG.md`, and documented all outreach, diagnostic, and OAuth2 commands in `README.md`.

## [0.1.4] — 2026-12-20

### Added
- **Cross-Campaign Duplicate Guard (`--skip-previously-sent`)**: `MailDatabase.get_previously_sent_emails()` (splitting multi-recipient cells) wired into `import-list`, `send-csv`, and `drafts-csv` with transparent exclusion counts.
- **Follow-Up Generator (`pyoutbox follow-up`)**: `followup_of` schema migration, `get_followup_candidates()`, and `create_followup_campaign()` defaulting to IMAP drafts with `Re:` deduplication.
- **Randomized Send Jitter (`--jitter MIN-MAX`)**: supported on `send`, `send-csv`, `drafts-csv`, `send-drafts`, `drafts send`, and `follow-up`, validated before confirmation prompts.

### Fixed
- Clean CLI error handling for negative `--after-days` and missing `--text`/`--html` files in `follow-up`, plus aligned `max_failure_rate` (`0.25`).
- Order-insensitive post-suppression deduplication for multi-recipient rows in `recipients.py`.
- Best-effort `0o600` file permissions and malformed-entry guarding in `accounts.py`.
- Reject non-finite `PYOUTBOX_SMTP_TIMEOUT` values (`nan`, `inf`) in `config.py`.
- Close opened SMTP/IMAP sockets on handshake or authentication failures.
- Match exact normalized `To` addresses (with explicit `email.utils` import) in `delete_matching_drafts()`.

## [0.1.3] — 2026-12-19

### Added
- **Server Draft Inspection & Deletion**: `ImapDraftTransport.read_draft()`, `pyoutbox drafts show <uid> [--save-attachments]`, and `pyoutbox drafts delete --uid/--all [--dry-run] [--yes]`.
- **Version-Gated PyPI Auto-Publish**: `check-release` job in `.github/workflows/publish.yml` publishes on merges to `dev` only when `pyproject.toml` introduces an unpublished version.
- Generalized `README.md` overview, features, and examples for GitHub and PyPI.

## [0.1.2] — 2026-12-14

### Added
- **Two-Way IMAP Inbox & Threaded Replies (`pyoutbox inbox`)**:
  - `folders`, `list` (with `--unread`, `--from`, `--subject`, `--query`, and non-ASCII fallback), `read` (`BODY.PEEK[]` safe read + `--save-attachments` path-traversal sanitization), `mark` (`--unread`), and `reply` (`In-Reply-To`/`References`, `--all`, `--no-quote`, `--draft`, `--dry-run`).

## [0.1.1] — 2026-12-13

### Added
- Initial PyPI release packaging, public Python API exports, GitHub Actions CI, and Trusted Publishing workflow.
