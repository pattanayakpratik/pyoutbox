"""Typer CLI for the responsible opt-in bulk email sender."""

from __future__ import annotations

import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.progress import BarColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
from rich.table import Table

from pyoutbox import __version__
from pyoutbox.accounts import (
    AccountStoreError,
    build_account_profile,
    list_accounts,
    remove_account,
    set_default_account,
    upsert_account,
)
from pyoutbox.config import ConfigError, load_config, resolve_env_file
from pyoutbox.db import MailDatabase
from pyoutbox.diagnostics import run_doctor, sync_bounces_from_imap
from pyoutbox.imap_client import ImapDraftTransport
from pyoutbox.models import (
    AppConfig,
    ImportReport,
    Recipient,
    SecurityMode,
    SendSummary,
    SuppressionReason,
)
from pyoutbox.oauth import OAuthTokenError, run_google_oauth_flow
from pyoutbox.recipients import (
    RecipientImportError,
    export_recipients,
    load_recipients,
    normalize_email,
    parse_recipient_emails,
)
from pyoutbox.sender import (
    CampaignSendError,
    create_followup_campaign,
    parse_jitter,
    reply_to_message,
    run_campaign_send,
    send_quick_email,
    send_server_drafts,
    send_test_email,
)
from pyoutbox.single_mail import SingleMailParseError, load_single_mail_file
from pyoutbox.templates import (
    CampaignTemplateError,
    load_template_text,
    render_campaign_message,
)

app = typer.Typer(
    name="pyoutbox",
    help="PyOutbox — CLI for single & bulk emails, multi-provider accounts, and server drafts.",
    no_args_is_help=True,
)
suppress_app = typer.Typer(
    name="suppress",
    help="Manage unsubscribed, bounced, and complained email addresses.",
    no_args_is_help=True,
)
account_app = typer.Typer(
    name="account",
    help="Manage multiple email accounts/providers (Gmail, Outlook, Yahoo, Zoho, custom).",
    no_args_is_help=True,
)
drafts_app = typer.Typer(
    name="drafts",
    help="List and send ANY drafts stored in your mail server's Drafts folder.",
    no_args_is_help=True,
)
inbox_app = typer.Typer(
    name="inbox",
    help="Read, search, download attachments, and reply to existing mailbox emails.",
    no_args_is_help=True,
)
app.add_typer(suppress_app, name="suppress")
app.add_typer(account_app, name="account")
app.add_typer(drafts_app, name="drafts")
app.add_typer(inbox_app, name="inbox")

console = Console()
err_console = Console(stderr=True)


def _load_app_config(
    *,
    env_file: Path | None = None,
    db_path: Path | None = None,
    profile: str | None = None,
    require_smtp: bool = False,
    require_imap: bool = False,
    require_sender: bool = False,
) -> AppConfig:
    try:
        return load_config(
            env_file=env_file,
            db_path_override=db_path,
            profile=profile,
            require_smtp=require_smtp,
            require_imap=require_imap,
            require_sender=require_sender,
        )
    except ConfigError as exc:
        err_console.print(f"[red]Configuration error:[/red] {exc}")
        raise typer.Exit(code=1) from exc


def _open_db(config: AppConfig) -> MailDatabase:
    db = MailDatabase(config.db_path)
    db.init_schema()
    return db


def _print_import_summary(report: ImportReport) -> None:
    table = Table(title="Recipient Import Summary")
    table.add_column("Metric", style="bold")
    table.add_column("Count", justify="right")
    table.add_row("Total rows", str(report.total_rows))
    table.add_row("Valid & eligible", f"[green]{len(report.valid)}[/green]")
    table.add_row("Invalid", f"[red]{len(report.invalid_rows)}[/red]")
    table.add_row("Duplicates removed", str(report.duplicate_count))
    table.add_row("Suppressed skipped", str(report.suppressed_count))
    console.print(table)

    if report.invalid_rows:
        err_table = Table(title="Invalid Rows (first 10)")
        err_table.add_column("Row")
        err_table.add_column("Email")
        err_table.add_column("Reason")
        for item in report.invalid_rows[:10]:
            err_table.add_row(item["row"], item["email"], item["reason"])
        console.print(err_table)


def _print_send_summary(summary: SendSummary, max_failure_rate: float) -> None:
    title = (
        f"Draft Creation Summary ({summary.campaign_id})"
        if summary.draft_mode
        else f"Campaign Send Summary ({summary.campaign_id})"
    )
    table = Table(title=title)
    table.add_column("Metric", style="bold")
    table.add_column("Value", justify="right")
    table.add_row("Dry run", str(summary.dry_run))
    table.add_row("Mode", "IMAP Drafts" if summary.draft_mode else "SMTP Send")
    table.add_row("Pending at start", str(summary.total_pending))
    table.add_row("Attempted", str(summary.attempted))
    table.add_row(
        "Saved as drafts" if summary.draft_mode else "Sent",
        f"[green]{summary.sent}[/green]",
    )
    table.add_row("Failed", f"[red]{summary.failed}[/red]")
    table.add_row("Suppressed skipped", str(summary.suppressed_skipped))
    table.add_row("Paused by circuit breaker", str(summary.paused_by_circuit_breaker))
    console.print(table)

    if summary.paused_by_circuit_breaker:
        err_console.print(
            "[yellow]Campaign paused automatically because the failure rate exceeded "
            f"{max_failure_rate:.0%}. Inspect failures with 'pyoutbox status --campaign {summary.campaign_id}'.[/yellow]"
        )
        raise typer.Exit(code=2)


def _run_with_progress(
    *, total: int, label: str, dry_run: bool, **kwargs: object
) -> SendSummary:
    if dry_run or total <= 0:
        return run_campaign_send(dry_run=dry_run, **kwargs)  # type: ignore[arg-type]

    with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("{task.fields[current]}"),
        console=console,
        transient=True,
    ) as progress:
        task_id = progress.add_task(label, total=total, current="")

        def _on_progress(record: object, status_text: str) -> None:
            email_addr = getattr(record, "email", "")
            progress.update(task_id, advance=1, current=f"{email_addr} ({status_text})")

        return run_campaign_send(
            dry_run=False,
            on_progress=_on_progress,
            **kwargs,  # type: ignore[arg-type]
        )


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"pyoutbox {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show CLI version and exit.",
    ),
) -> None:
    """Opt-in bulk email sender CLI."""


@app.command()
def init(
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
    write_env: bool = typer.Option(
        False, "--write-env", help="Create a starter .env file if missing."
    ),
) -> None:
    """Initialize the local SQLite database and optional .env template."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)

    if write_env:
        target_env = env_file or Path(".env")
        if target_env.exists():
            console.print(f"[yellow].env already exists:[/yellow] {target_env}")
        else:
            example = Path(".env.example")
            if example.exists():
                target_env.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            else:
                target_env.write_text(
                    "PYOUTBOX_SMTP_HOST=smtp.example.com\n"
                    "PYOUTBOX_SMTP_PORT=587\n"
                    "PYOUTBOX_SMTP_USERNAME=\n"
                    "PYOUTBOX_SMTP_PASSWORD=\n"
                    "PYOUTBOX_SMTP_SECURITY=starttls\n"
                    "PYOUTBOX_FROM_NAME=Your Organization\n"
                    "PYOUTBOX_FROM_EMAIL=newsletter@example.com\n"
                    "PYOUTBOX_UNSUBSCRIBE_URL=https://example.com/unsubscribe?email={{email}}\n",
                    encoding="utf-8",
                )
            console.print(f"[green]Created starter env file:[/green] {target_env}")

    console.print(f"[green]Database initialized:[/green] {db.db_path}")


@app.command("import-list")
def import_list(
    file: Path = typer.Argument(..., help="Path to CSV or JSON recipient file."),
    campaign: Optional[str] = typer.Option(
        None, "--campaign", "-c", help="Campaign ID to create or append recipients to."
    ),
    name: Optional[str] = typer.Option(None, "--name", help="Human-readable campaign name."),
    subject: Optional[str] = typer.Option(None, "--subject", help="Jinja2 subject template."),
    html: Optional[Path] = typer.Option(None, "--html", help="Path to HTML template."),
    text: Optional[Path] = typer.Option(None, "--text", help="Path to plain-text template."),
    transactional: bool = typer.Option(
        False,
        "--transactional",
        help="Mark as transactional/service update (does not require unsubscribe footer).",
    ),
    approved_by: Optional[str] = typer.Option(
        None, "--approved-by", help="Reviewer/approver name for audit records."
    ),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "-a", help="Campaign-wide attachment file path (repeatable)."
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    out: Optional[Path] = typer.Option(
        None, "--out", help="Optional path to export cleaned/deduplicated recipients (.csv/.json)."
    ),
    require_consent: bool = typer.Option(
        False,
        "--require-consent",
        help="Reject rows missing consent_source or opted_in_at.",
    ),
    check_mx: bool = typer.Option(
        False, "--check-mx", help="Verify domain MX records (requires dnspython)."
    ),
    skip_previously_sent: bool = typer.Option(
        False,
        "--skip-previously-sent",
        help="Skip addresses already sent in previous campaigns.",
    ),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Validate, deduplicate, and filter an opt-in recipient list."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)
    suppressed = set(db.get_suppressed_map().keys())
    if skip_previously_sent:
        prev_sent = db.get_previously_sent_emails(exclude_campaign_id=campaign)
        newly_excluded = prev_sent - suppressed
        if newly_excluded:
            console.print(
                f"[cyan]Cross-campaign guard:[/cyan] excluding {len(newly_excluded)} "
                "previously-sent address(es)."
            )
        suppressed |= prev_sent

    try:
        report = load_recipients(
            file,
            suppressed_emails=suppressed,
            require_consent=require_consent,
            check_mx=check_mx,
        )
    except RecipientImportError as exc:
        err_console.print(f"[red]Import failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_import_summary(report)

    if out is not None:
        exported = export_recipients(report.valid, out)
        console.print(f"[green]Exported {exported} valid recipients to[/green] {out}")

    if campaign is not None:
        existing = db.get_campaign(campaign)
        if existing is None:
            has_row_subjects = bool(report.valid) and all(r.subject for r in report.valid)
            has_row_bodies = bool(report.valid) and all(r.body for r in report.valid)

            if not subject and not has_row_subjects:
                err_console.print(
                    "[red]Creating a new campaign requires --subject or a 'subject' column in every row.[/red]"
                )
                raise typer.Exit(code=1)
            if html is None and text is None and not has_row_bodies:
                err_console.print(
                    "[red]Creating a new campaign requires --html/--text templates or a 'body' column in every row.[/red]"
                )
                raise typer.Exit(code=1)
            if html is not None and not html.exists():
                err_console.print(f"[red]HTML template not found:[/red] {html}")
                raise typer.Exit(code=1)
            if text is not None and not text.exists():
                err_console.print(f"[red]Text template not found:[/red] {text}")
                raise typer.Exit(code=1)
            for att_path in (*(attach or []), *(inline or [])):
                if not att_path.is_file():
                    err_console.print(f"[red]Attachment file not found:[/red] {att_path}")
                    raise typer.Exit(code=1)

            db.create_campaign(
                campaign_id=campaign,
                name=name or campaign,
                subject_template=subject or "",
                html_template_path=str(html) if html else None,
                text_template_path=str(text) if text else None,
                transactional=transactional,
                approved_by=approved_by,
                attachments=tuple(str(p) for p in (attach or [])),
                inline_images=tuple(str(p) for p in (inline or [])),
            )
            console.print(f"[green]Created campaign:[/green] {campaign}")

        inserted = db.add_recipients(campaign, report.valid)
        console.print(
            f"[green]Queued {inserted} new recipients into campaign '{campaign}'[/green]"
        )


@app.command()
def preview(
    campaign: Optional[str] = typer.Option(None, "--campaign", "-c", help="Existing campaign ID."),
    recipients_file: Optional[Path] = typer.Option(
        None, "--recipients", "-r", help="CSV/JSON recipient list for sample and counts."
    ),
    subject: Optional[str] = typer.Option(None, "--subject", help="Jinja2 subject template."),
    html: Optional[Path] = typer.Option(None, "--html", help="Path to HTML template."),
    text: Optional[Path] = typer.Option(None, "--text", help="Path to plain-text template."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "-a", help="Attachment file path (repeatable)."
    ),
    transactional: bool = typer.Option(False, "--transactional", help="Transactional mode."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Preview rendered email content, compliance checks, and recipient count."""
    config = _load_app_config(
        env_file=env_file, db_path=db_path, profile=profile, require_sender=True
    )
    db = _open_db(config)

    sample_recipient = Recipient(
        email="alex@example.com",
        name="Alex Rivera",
        consent_source="website_signup",
        opted_in_at="2026-01-15T10:00:00Z",
    )

    sample_attachments: list[str] = [str(p) for p in (attach or [])]

    if campaign is not None:
        camp = db.get_campaign(campaign)
        if camp is None:
            err_console.print(f"[red]Campaign not found:[/red] {campaign}")
            raise typer.Exit(code=1)
        subject_tpl = subject or camp.subject_template
        html_path = html or (Path(camp.html_template_path) if camp.html_template_path else None)
        text_path = text or (Path(camp.text_template_path) if camp.text_template_path else None)
        is_transactional = transactional or camp.transactional
        stats = db.get_campaign_stats(campaign)
        eligible_count = stats["pending"]
        sample_attachments = list(dict.fromkeys([*camp.attachments, *sample_attachments]))
        deliveries = db.get_deliveries_to_send(campaign)
        if deliveries:
            first = deliveries[0]
            sample_recipient = Recipient(
                email=first.email,
                name=first.name,
                consent_source=first.consent_source,
                opted_in_at=first.opted_in_at,
                subject=first.subject,
                body=first.body,
                attachments=first.attachments,
                attributes=first.attributes,
            )
            sample_attachments = list(
                dict.fromkeys([*sample_attachments, *first.attachments])
            )
    else:
        subject_tpl = subject or ""
        html_path = html
        text_path = text
        is_transactional = transactional
        eligible_count = 1
        if recipients_file is not None:
            suppressed = set(db.get_suppressed_map().keys())
            report = load_recipients(recipients_file, suppressed_emails=suppressed)
            eligible_count = len(report.valid)
            if report.valid:
                sample_recipient = report.valid[0]
                sample_attachments = list(
                    dict.fromkeys([*sample_attachments, *sample_recipient.attachments])
                )
        if not subject_tpl and not sample_recipient.subject:
            err_console.print("[red]Provide --campaign, --subject, or a CSV with a 'subject' column.[/red]")
            raise typer.Exit(code=1)

    try:
        html_tpl = load_template_text(html_path, "HTML")
        text_tpl = load_template_text(text_path, "text")
        rendered = render_campaign_message(
            subject_template=subject_tpl,
            html_template=html_tpl,
            text_template=text_tpl,
            recipient=sample_recipient,
            sender=config.sender,
            transactional=is_transactional,
        )
    except CampaignTemplateError as exc:
        err_console.print(f"[red]Preview / compliance check failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    header_info = (
        f"[bold]From:[/bold] {config.sender.from_name} <{config.sender.from_email}>\n"
        f"[bold]To (sample):[/bold] {sample_recipient.name or ''} <{sample_recipient.email}>\n"
        f"[bold]Subject:[/bold] {rendered.subject}\n"
        f"[bold]Eligible recipients:[/bold] {eligible_count}\n"
        f"[bold]Attachments (sample):[/bold] {', '.join(sample_attachments) if sample_attachments else 'None'}\n"
        f"[bold]Unsubscribe URL:[/bold] {rendered.unsubscribe_url or 'N/A'}\n"
        f"[bold]Unsubscribe Email:[/bold] {rendered.unsubscribe_email or 'N/A'}"
    )
    console.print(Panel(header_info, title="Email Preview", border_style="cyan"))
    console.print(Panel(rendered.text_body, title="Plain-Text Body"))
    if rendered.html_body:
        snippet = rendered.html_body[:800] + (
            "\n... [truncated]" if len(rendered.html_body) > 800 else ""
        )
        console.print(Panel(snippet, title="HTML Body (snippet)"))


@app.command("test-send")
def test_send(
    to: str = typer.Option(..., "--to", help="Destination email address for the test send."),
    campaign: Optional[str] = typer.Option(None, "--campaign", "-c", help="Existing campaign ID."),
    subject: Optional[str] = typer.Option(None, "--subject", help="Jinja2 subject template."),
    html: Optional[Path] = typer.Option(None, "--html", help="Path to HTML template."),
    text: Optional[Path] = typer.Option(None, "--text", help="Path to plain-text template."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "-a", help="Attachment file path (repeatable)."
    ),
    transactional: bool = typer.Option(False, "--transactional", help="Transactional mode."),
    no_prefix: bool = typer.Option(False, "--no-prefix", help="Omit [TEST] subject prefix."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send a single test message via SMTP before running a bulk send."""
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=True,
        require_sender=True,
    )

    sample_subject: str | None = None
    sample_body: str | None = None
    resolved_attachments: list[str] = [str(p) for p in (attach or [])]

    if campaign is not None:
        db = _open_db(config)
        camp = db.get_campaign(campaign)
        if camp is None:
            err_console.print(f"[red]Campaign not found:[/red] {campaign}")
            raise typer.Exit(code=1)
        subject_tpl = subject or camp.subject_template
        html_path = html or (Path(camp.html_template_path) if camp.html_template_path else None)
        text_path = text or (Path(camp.text_template_path) if camp.text_template_path else None)
        is_transactional = transactional or camp.transactional
        resolved_attachments = list(dict.fromkeys([*camp.attachments, *resolved_attachments]))
        deliveries = db.get_deliveries_to_send(campaign)
        if deliveries:
            first = deliveries[0]
            sample_subject = first.subject
            sample_body = first.body
            resolved_attachments = list(
                dict.fromkeys([*resolved_attachments, *first.attachments])
            )
    else:
        if not subject:
            err_console.print("[red]Provide either --campaign or --subject.[/red]")
            raise typer.Exit(code=1)
        subject_tpl = subject
        html_path = html
        text_path = text
        is_transactional = transactional

    try:
        send_test_email(
            config=config,
            to_email=to,
            subject_template=subject_tpl,
            html_template_path=html_path,
            text_template_path=text_path,
            transactional=is_transactional,
            sample_subject=sample_subject,
            sample_body=sample_body,
            attachments=resolved_attachments,
            prefix_subject=not no_prefix,
        )
    except (CampaignSendError, CampaignTemplateError, Exception) as exc:
        err_console.print(f"[red]Test send failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Test email sent successfully to[/green] {to}")


@app.command()
def send(
    campaign: str = typer.Option(..., "--campaign", "-c", help="Campaign ID to send."),
    batch_size: int = typer.Option(50, "--batch-size", help="Messages per SMTP batch."),
    batch_delay: float = typer.Option(1.0, "--batch-delay", help="Seconds to pause between batches."),
    email_delay: float = typer.Option(0.0, "--email-delay", help="Seconds to pause between emails."),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delays between emails and batches."),
    max_retries: int = typer.Option(2, "--max-retries", help="Retries on transient SMTP errors."),
    max_failure_rate: float = typer.Option(
        0.05, "--max-failure-rate", help="Pause campaign if failure ratio exceeds this threshold."
    ),
    min_sample: int = typer.Option(
        10, "--min-sample", help="Minimum attempted sends before circuit breaker evaluates."
    ),
    retry_failed: bool = typer.Option(
        False, "--retry-failed", help="Include previously failed deliveries."
    ),
    include_drafted: bool = typer.Option(
        False, "--include-drafted", help="Also send rows currently marked as drafted."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render & validate without connecting to SMTP/IMAP or updating DB."
    ),
    draft: bool = typer.Option(
        False, "--draft", "--drafts", help="Save emails to IMAP Drafts instead of sending."
    ),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "-a", help="Additional attachment file path (repeatable)."
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send or save drafts for a campaign in rate-limited batches."""
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=not dry_run and not draft,
        require_imap=not dry_run and draft,
        require_sender=True,
    )
    db = _open_db(config)
    camp = db.get_campaign(campaign)
    if camp is None:
        err_console.print(f"[red]Campaign not found:[/red] {campaign}")
        raise typer.Exit(code=1)

    pending = db.get_deliveries_to_send(
        campaign, include_failed=retry_failed, include_drafted=include_drafted
    )
    if not pending:
        console.print(f"[yellow]No pending recipients to process for campaign '{campaign}'.[/yellow]")
        raise typer.Exit(code=0)

    try:
        jitter_range = None if fast else parse_jitter(jitter)
    except ValueError as exc:
        err_console.print(f"[red]Invalid jitter:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not dry_run and not yes:
        verb = "Save drafts for" if draft else "Send"
        confirmed = typer.confirm(
            f"{verb} campaign '{campaign}' ({camp.name}) for {len(pending)} recipients "
            f"from {config.sender.from_email}?"
        )
        if not confirmed:
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    try:
        summary = _run_with_progress(
            total=len(pending),
            label="Saving drafts" if draft else "Sending",
            db=db,
            config=config,
            campaign_id=campaign,
            batch_size=batch_size,
            batch_delay_seconds=0.0 if fast else batch_delay,
            per_email_delay_seconds=0.0 if fast else email_delay,
            jitter=jitter_range,
            max_retries=max_retries,
            max_failure_rate=max_failure_rate,
            min_sample_for_breaker=min_sample,
            include_failed=retry_failed,
            include_drafted=include_drafted,
            cleanup_server_drafts=include_drafted,
            dry_run=dry_run,
            draft_mode=draft,
            extra_attachments=attach or (),
            extra_inline_images=inline or (),
        )
    except (CampaignSendError, CampaignTemplateError, ValueError) as exc:
        err_console.print(f"[red]Operation failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_send_summary(summary, max_failure_rate)


def _execute_csv_workflow(
    *,
    file: Path,
    attach: Optional[list[Path]],
    inline: Optional[list[Path]],
    campaign: Optional[str],
    batch_size: int,
    batch_delay: float,
    email_delay: float,
    jitter: Optional[str] = None,
    skip_previously_sent: bool = False,
    max_retries: int,
    max_failure_rate: float,
    min_sample: int,
    dry_run: bool,
    draft_mode: bool,
    yes: bool,
    profile: Optional[str],
    db_path: Optional[Path],
    env_file: Optional[Path],
) -> None:
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=not dry_run and not draft_mode,
        require_imap=not dry_run and draft_mode,
        require_sender=True,
    )
    db = _open_db(config)

    for att_path in (*(attach or []), *(inline or [])):
        if not att_path.is_file():
            err_console.print(f"[red]Attachment file not found:[/red] {att_path}")
            raise typer.Exit(code=1)

    try:
        jitter_range = parse_jitter(jitter)
    except ValueError as exc:
        err_console.print(f"[red]Invalid jitter:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    suppressed = set(db.get_suppressed_map().keys())
    if skip_previously_sent:
        prev_sent = db.get_previously_sent_emails(exclude_campaign_id=campaign)
        newly_excluded = prev_sent - suppressed
        if newly_excluded:
            console.print(
                f"[cyan]Cross-campaign guard:[/cyan] excluding {len(newly_excluded)} "
                "previously-sent address(es)."
            )
        suppressed |= prev_sent
    try:
        report = load_recipients(file, suppressed_emails=suppressed)
    except RecipientImportError as exc:
        err_console.print(f"[red]Failed to load CSV/JSON:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_import_summary(report)
    if not report.valid:
        err_console.print("[red]No valid, non-suppressed recipients found.[/red]")
        raise typer.Exit(code=1)

    missing_fields = [
        r.email for r in report.valid if not r.subject or not (r.body or r.html_body)
    ]
    if missing_fields:
        err_console.print(
            "[red]Every row must have both Subject and body/html_body populated. "
            f"Missing on: {', '.join(missing_fields[:5])}[/red]"
        )
        raise typer.Exit(code=1)

    sample = report.valid[0]
    sample_attachments = list(
        dict.fromkeys([*(str(p) for p in (attach or [])), *sample.attachments])
    )
    preview_text = (
        f"[bold]From:[/bold] {config.sender.from_name} <{config.sender.from_email}>\n"
        f"[bold]First To:[/bold] {sample.email}\n"
        f"[bold]First Subject:[/bold] {sample.subject}\n"
        f"[bold]Attachments:[/bold] {', '.join(sample_attachments) if sample_attachments else 'None'}\n"
        f"[bold]First Body:[/bold]\n{sample.body}"
    )
    console.print(Panel(preview_text, title=f"Sample Preview (1 of {len(report.valid)})", border_style="cyan"))

    if dry_run:
        for item in report.valid:
            try:
                render_campaign_message(
                    subject_template="",
                    html_template=None,
                    text_template=None,
                    recipient=item,
                    sender=config.sender,
                    transactional=True,
                )
            except CampaignTemplateError as exc:
                err_console.print(f"[red]Dry-run render failed for {item.email}:[/red] {exc}")
                raise typer.Exit(code=1) from exc
        _print_send_summary(
            SendSummary(
                campaign_id=campaign or "dry-run",
                total_pending=len(report.valid),
                attempted=len(report.valid),
                sent=len(report.valid),
                failed=0,
                suppressed_skipped=report.suppressed_count,
                paused_by_circuit_breaker=False,
                dry_run=True,
                draft_mode=draft_mode,
            ),
            max_failure_rate,
        )
        return

    if not yes:
        action_label = "Save drafts for" if draft_mode else "Send"
        confirmed = typer.confirm(
            f"{action_label} {len(report.valid)} tailored emails from {config.sender.from_email}?"
        )
        if not confirmed:
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    campaign_id = campaign or f"csv-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    if db.get_campaign(campaign_id) is None:
        db.create_campaign(
            campaign_id=campaign_id,
            name=file.stem,
            subject_template="",
            transactional=True,
            attachments=tuple(str(p) for p in (attach or [])),
            inline_images=tuple(str(p) for p in (inline or [])),
        )
    db.add_recipients(campaign_id, report.valid)

    try:
        summary = _run_with_progress(
            total=len(report.valid),
            label="Saving drafts" if draft_mode else "Sending",
            db=db,
            config=config,
            campaign_id=campaign_id,
            batch_size=batch_size,
            batch_delay_seconds=batch_delay,
            per_email_delay_seconds=email_delay,
            jitter=jitter_range,
            max_retries=max_retries,
            max_failure_rate=max_failure_rate,
            min_sample_for_breaker=min_sample,
            dry_run=False,
            draft_mode=draft_mode,
            extra_attachments=attach or (),
            extra_inline_images=inline or (),
        )
    except (CampaignSendError, CampaignTemplateError, ValueError) as exc:
        err_console.print(f"[red]Operation failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_send_summary(summary, max_failure_rate)


@app.command("send-drafts")
def send_drafts(
    campaign: Optional[str] = typer.Option(
        None,
        "--campaign",
        "-c",
        help="Campaign ID with drafted messages (defaults to latest drafted campaign).",
    ),
    batch_size: int = typer.Option(25, "--batch-size", help="Messages per SMTP batch."),
    batch_delay: float = typer.Option(
        1.0, "--batch-delay", help="Seconds to pause between batches."
    ),
    email_delay: float = typer.Option(
        0.25, "--email-delay", help="Seconds to pause between each email."
    ),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delays between emails and batches."),
    max_retries: int = typer.Option(2, "--max-retries", help="Retries on transient SMTP errors."),
    max_failure_rate: float = typer.Option(
        0.25, "--max-failure-rate", help="Pause if failure ratio exceeds this threshold."
    ),
    min_sample: int = typer.Option(
        5, "--min-sample", help="Minimum sends before circuit breaker evaluates."
    ),
    keep_server_drafts: bool = typer.Option(
        False,
        "--keep-server-drafts",
        help="Keep copies in the server Drafts folder after sending via SMTP.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview drafted messages without sending."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send previously drafted emails via SMTP and remove sent copies from Drafts."""
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=not dry_run,
        require_sender=True,
    )
    db = _open_db(config)

    if campaign is not None:
        camp = db.get_campaign(campaign)
        if camp is None:
            err_console.print(f"[red]Campaign not found:[/red] {campaign}")
            raise typer.Exit(code=1)
    else:
        camp = db.get_latest_drafted_campaign()
        if camp is None:
            console.print("[yellow]No campaigns with drafted messages found.[/yellow]")
            raise typer.Exit(code=0)

    drafted = db.get_deliveries_to_send(camp.id, drafted_only=True)
    if not drafted:
        console.print(f"[yellow]No drafted messages left to send for '{camp.id}'.[/yellow]")
        raise typer.Exit(code=0)

    console.print(
        f"[cyan]Selected drafted campaign:[/cyan] {camp.id} ({camp.name}) — {len(drafted)} drafts"
    )
    try:
        jitter_range = None if fast else parse_jitter(jitter)
    except ValueError as exc:
        err_console.print(f"[red]Invalid jitter:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not dry_run and not yes:
        confirmed = typer.confirm(
            f"Send {len(drafted)} drafted emails for '{camp.id}' from {config.sender.from_email}?"
        )
        if not confirmed:
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    try:
        summary = _run_with_progress(
            total=len(drafted),
            label="Sending drafts",
            db=db,
            config=config,
            campaign_id=camp.id,
            batch_size=batch_size,
            batch_delay_seconds=0.0 if fast else batch_delay,
            per_email_delay_seconds=0.0 if fast else email_delay,
            jitter=jitter_range,
            max_retries=max_retries,
            max_failure_rate=max_failure_rate,
            min_sample_for_breaker=min_sample,
            drafted_only=True,
            cleanup_server_drafts=not keep_server_drafts,
            dry_run=dry_run,
        )
    except (CampaignSendError, CampaignTemplateError, ValueError) as exc:
        err_console.print(f"[red]Send failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    _print_send_summary(summary, max_failure_rate)


@app.command("send-csv")
def send_csv(
    file: Path = typer.Argument(
        ..., help="CSV or JSON file containing mail id, Subject, and body columns."
    ),
    attach: Optional[list[Path]] = typer.Option(
        None,
        "--attach",
        "--resume",
        "-a",
        help="Shared attachment (e.g. resume.pdf) to include with every email.",
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    campaign: Optional[str] = typer.Option(
        None, "--campaign", "-c", help="Optional campaign ID (auto-generated if omitted)."
    ),
    batch_size: int = typer.Option(25, "--batch-size", help="Messages per batch."),
    batch_delay: float = typer.Option(
        1.0, "--batch-delay", help="Seconds to pause between batches."
    ),
    email_delay: float = typer.Option(
        0.25, "--email-delay", help="Seconds to pause between each email."
    ),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delays between emails and batches."),
    skip_previously_sent: bool = typer.Option(
        False,
        "--skip-previously-sent",
        help="Skip addresses already sent in previous campaigns.",
    ),
    max_retries: int = typer.Option(2, "--max-retries", help="Retries on transient errors."),
    max_failure_rate: float = typer.Option(
        0.25, "--max-failure-rate", help="Pause if failure ratio exceeds this threshold."
    ),
    min_sample: int = typer.Option(
        5, "--min-sample", help="Minimum items before circuit breaker evaluates."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate, preview, and test rendering without sending."
    ),
    draft: bool = typer.Option(
        False, "--draft", "--drafts", help="Save to IMAP Drafts instead of sending."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send tailored per-row emails (or save as IMAP drafts with --draft) from a CSV."""
    _execute_csv_workflow(
        file=file,
        attach=attach,
        inline=inline,
        campaign=campaign,
        batch_size=batch_size,
        batch_delay=0.0 if fast else batch_delay,
        email_delay=0.0 if fast else email_delay,
        jitter=None if fast else jitter,
        skip_previously_sent=skip_previously_sent,
        max_retries=max_retries,
        max_failure_rate=max_failure_rate,
        min_sample=min_sample,
        dry_run=dry_run,
        draft_mode=draft,
        yes=yes,
        profile=profile,
        db_path=db_path,
        env_file=env_file,
    )


@app.command("drafts-csv")
def drafts_csv(
    file: Path = typer.Argument(
        ..., help="CSV or JSON file containing mail id, Subject, and body columns."
    ),
    attach: Optional[list[Path]] = typer.Option(
        None,
        "--attach",
        "--resume",
        "-a",
        help="Shared attachment (e.g. resume.pdf) to include in every draft.",
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    campaign: Optional[str] = typer.Option(
        None, "--campaign", "-c", help="Optional campaign ID (auto-generated if omitted)."
    ),
    batch_size: int = typer.Option(50, "--batch-size", help="Drafts per IMAP connection batch."),
    batch_delay: float = typer.Option(
        0.0, "--batch-delay", help="Seconds to pause between batches."
    ),
    email_delay: float = typer.Option(
        0.0, "--email-delay", help="Seconds to pause between each draft."
    ),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delays between drafts and batches."),
    skip_previously_sent: bool = typer.Option(
        False,
        "--skip-previously-sent",
        help="Skip addresses already sent in previous campaigns.",
    ),
    max_retries: int = typer.Option(2, "--max-retries", help="Retries on transient errors."),
    max_failure_rate: float = typer.Option(
        0.25, "--max-failure-rate", help="Pause if failure ratio exceeds this threshold."
    ),
    min_sample: int = typer.Option(
        5, "--min-sample", help="Minimum items before circuit breaker evaluates."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Validate, preview, and test rendering without creating drafts."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Create IMAP/Gmail Drafts (with attachments) from a CSV instead of sending."""
    _execute_csv_workflow(
        file=file,
        attach=attach,
        inline=inline,
        campaign=campaign,
        batch_size=batch_size,
        batch_delay=0.0 if fast else batch_delay,
        email_delay=0.0 if fast else email_delay,
        jitter=None if fast else jitter,
        skip_previously_sent=skip_previously_sent,
        max_retries=max_retries,
        max_failure_rate=max_failure_rate,
        min_sample=min_sample,
        dry_run=dry_run,
        draft_mode=True,
        yes=yes,
        profile=profile,
        db_path=db_path,
        env_file=env_file,
    )


@app.command("follow-up")
def follow_up(
    campaign: str = typer.Option(
        ..., "--campaign", "-c", help="Original campaign ID to follow up on."
    ),
    after_days: float = typer.Option(
        7.0, "--after-days", help="Only follow up on deliveries sent at least N days ago."
    ),
    body: Optional[str] = typer.Option(
        None, "--body", "-b", help="Follow-up message text (or '-' for stdin)."
    ),
    text: Optional[Path] = typer.Option(None, "--text", help="Read follow-up plain text from file."),
    html: Optional[Path] = typer.Option(None, "--html", help="Read follow-up HTML from file."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "-a", help="Attachment file path (repeatable)."
    ),
    send_now: bool = typer.Option(
        False, "--send", help="Send follow-ups immediately via SMTP instead of saving drafts."
    ),
    batch_size: int = typer.Option(25, "--batch-size", help="Messages per batch."),
    batch_delay: float = typer.Option(
        0.0, "--batch-delay", help="Seconds to pause between batches."
    ),
    email_delay: float = typer.Option(
        0.0, "--email-delay", help="Seconds to pause between each message."
    ),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delays between emails and batches."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview eligible follow-up recipients without saving or sending."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Create follow-up drafts (or send with --send) for past sent deliveries of a campaign."""
    draft_mode = not send_now
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=not dry_run and not draft_mode,
        require_imap=not dry_run and draft_mode,
        require_sender=True,
    )
    db = _open_db(config)

    fu_body = body
    try:
        if fu_body == "-":
            fu_body = sys.stdin.read()
        elif text is not None:
            fu_body = load_template_text(text, "text")
        fu_html = load_template_text(html, "HTML") if html is not None else None
    except CampaignTemplateError as exc:
        err_console.print(f"[red]Follow-up template error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if not fu_body and not fu_html:
        err_console.print("[red]Provide --body, --text, or --html for the follow-up message.[/red]")
        raise typer.Exit(code=1)

    for att_path in attach or []:
        if not att_path.is_file():
            err_console.print(f"[red]Attachment file not found:[/red] {att_path}")
            raise typer.Exit(code=1)

    try:
        jitter_range = None if fast else parse_jitter(jitter)
    except ValueError as exc:
        err_console.print(f"[red]Invalid jitter:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if db.get_campaign(campaign) is None:
        err_console.print(f"[red]Campaign not found:[/red] {campaign}")
        raise typer.Exit(code=1)

    try:
        candidates = db.get_followup_candidates(campaign, after_days=after_days)
    except ValueError as exc:
        err_console.print(f"[red]Invalid follow-up filter:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    if not candidates:
        console.print(
            f"[yellow]No eligible follow-up recipients found for '{campaign}' "
            f"(older than {after_days:g} day(s)).[/yellow]"
        )
        return

    console.print(
        f"[cyan]Eligible follow-up recipients for '{campaign}':[/cyan] {len(candidates)} "
        f"(sent >= {after_days:g} day(s) ago)"
    )
    if not dry_run and not yes:
        verb = "Save follow-up drafts for" if draft_mode else "Send follow-ups to"
        if not typer.confirm(f"{verb} {len(candidates)} recipients from {config.sender.from_email}?"):
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    followup_max_failure_rate = 0.25
    try:
        fu_id, _, summary = create_followup_campaign(
            db=db,
            config=config,
            source_campaign_id=campaign,
            body=fu_body or "",
            html_body=fu_html,
            after_days=after_days,
            draft_mode=draft_mode,
            dry_run=dry_run,
            batch_size=batch_size,
            batch_delay_seconds=0.0 if fast else batch_delay,
            per_email_delay_seconds=0.0 if fast else email_delay,
            jitter=jitter_range,
            max_failure_rate=followup_max_failure_rate,
            extra_attachments=attach or (),
        )
    except (CampaignSendError, CampaignTemplateError, ValueError) as exc:
        err_console.print(f"[red]Follow-up failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if summary is None:
        console.print("[yellow]No eligible follow-up recipients found.[/yellow]")
        return

    if dry_run:
        console.print(
            f"[cyan]Dry-run:[/cyan] {len(candidates)} follow-up "
            f"{'draft(s)' if draft_mode else 'email(s)'} ready (campaign ID: {fu_id})."
        )
        return

    _print_send_summary(summary, followup_max_failure_rate)


@app.command()
def status(
    campaign: Optional[str] = typer.Option(
        None, "--campaign", "-c", help="Campaign ID (omit to list all campaigns)."
    ),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """View campaign status and delivery metrics."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)

    if campaign is None:
        campaigns = db.list_campaigns()
        if not campaigns:
            console.print("[yellow]No campaigns found.[/yellow]")
            return
        table = Table(title="Campaigns")
        table.add_column("ID", style="cyan")
        table.add_column("Name")
        table.add_column("Status")
        table.add_column("Sent", justify="right")
        table.add_column("Drafted", justify="right")
        table.add_column("Pending", justify="right")
        table.add_column("Failed", justify="right")
        table.add_column("Created")
        for camp in campaigns:
            stats = db.get_campaign_stats(camp.id)
            table.add_row(
                camp.id,
                camp.name,
                camp.status,
                str(stats["sent"]),
                str(stats["drafted"]),
                str(stats["pending"]),
                str(stats["failed"]),
                camp.created_at,
            )
        console.print(table)
        return

    selected_camp = db.get_campaign(campaign)
    if selected_camp is None:
        err_console.print(f"[red]Campaign not found:[/red] {campaign}")
        raise typer.Exit(code=1)

    stats = db.get_campaign_stats(campaign)
    table = Table(title=f"Campaign Status: {selected_camp.id} ({selected_camp.status})")
    table.add_column("Metric", style="bold")
    table.add_column("Count", justify="right")
    table.add_row("Total queued", str(stats["total"]))
    table.add_row("Pending", str(stats["pending"]))
    table.add_row("Sent", f"[green]{stats['sent']}[/green]")
    table.add_row("Drafted", f"[cyan]{stats['drafted']}[/cyan]")
    table.add_row("Failed", f"[red]{stats['failed']}[/red]")
    table.add_row("Suppressed", str(stats["suppressed"]))
    console.print(table)

    failures = db.get_recent_failures(campaign)
    if failures:
        fail_table = Table(title="Recent Failures")
        fail_table.add_column("Email")
        fail_table.add_column("Attempts", justify="right")
        fail_table.add_column("Error")
        for rec in failures:
            fail_table.add_row(rec.email, str(rec.attempts), rec.last_error or "")
        console.print(fail_table)


@suppress_app.command("sync-bounces")
def suppress_sync_bounces(
    folder: str = typer.Option("INBOX", "--folder", "-f", help="IMAP folder to scan for bounces."),
    limit: int = typer.Option(100, "--limit", "-n", help="Maximum recent messages to scan."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report detected bounce addresses without saving to DB."
    ),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Scan INBOX (or another folder) via IMAP for DSN/bounce notices and suppress them."""
    config = _load_app_config(
        env_file=env_file, db_path=db_path, profile=profile, require_imap=True
    )
    db = _open_db(config)
    try:
        scanned, bounced = sync_bounces_from_imap(
            db, config, folder=folder, limit=limit, dry_run=dry_run
        )
    except Exception as exc:
        err_console.print(f"[red]Bounce sync failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not bounced:
        console.print(f"[green]Scanned {scanned} message(s) in {folder}: no bounces detected.[/green]")
        return

    action = "Would suppress" if dry_run else "Suppressed"
    console.print(
        f"[cyan]Scanned {scanned} message(s) in {folder}.[/cyan] "
        f"{action} {len(bounced)} bounced address(es):"
    )
    for addr in bounced:
        console.print(f"  - {addr}")


@suppress_app.command("add")
def suppress_add(
    email: str = typer.Argument(..., help="Email address to suppress."),
    reason: SuppressionReason = typer.Option(
        "unsubscribed", "--reason", "-r", help="Reason: unsubscribed, bounced, complained, manual."
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Source note or ticket ID."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Add an email address to the suppression list."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)
    db.add_suppression(email, reason, source=source)
    console.print(f"[green]Suppressed {normalize_email(email)} ({reason})[/green]")


@suppress_app.command("remove")
def suppress_remove(
    email: str = typer.Argument(..., help="Email address to remove from suppressions."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Remove an email address from the suppression list."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)
    if db.remove_suppression(email):
        console.print(f"[green]Removed {normalize_email(email)} from suppression list.[/green]")
    else:
        console.print(f"[yellow]{normalize_email(email)} was not on the suppression list.[/yellow]")


@suppress_app.command("list")
def suppress_list(
    reason: Optional[SuppressionReason] = typer.Option(
        None, "--reason", "-r", help="Filter by reason."
    ),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """List suppressed email addresses."""
    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)
    entries = db.list_suppressions(reason=reason)
    if not entries:
        console.print("[yellow]Suppression list is empty.[/yellow]")
        return

    table = Table(title="Suppression List")
    table.add_column("Email")
    table.add_column("Reason")
    table.add_column("Source")
    table.add_column("Created")
    for entry in entries:
        table.add_row(entry.email, entry.reason, entry.source or "", entry.created_at)
    console.print(table)


@suppress_app.command("import-file")
def suppress_import_file(
    file: Path = typer.Argument(..., help="CSV, JSON, or newline-delimited TXT file of emails."),
    reason: SuppressionReason = typer.Option(
        "bounced", "--reason", "-r", help="Default reason when not present in file."
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Source label for imported rows."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Bulk import bounces, complaints, or unsubscribes into the suppression list."""
    if not file.exists():
        err_console.print(f"[red]File not found:[/red] {file}")
        raise typer.Exit(code=1)

    config = _load_app_config(env_file=env_file, db_path=db_path)
    db = _open_db(config)
    valid_reasons = {"unsubscribed", "bounced", "complained", "manual"}
    entries: list[tuple[str, SuppressionReason, str | None]] = []

    suffix = file.suffix.lower()
    if suffix == ".csv":
        with file.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                addr = norm.get("email", "")
                row_reason = norm.get("reason", "").lower()
                resolved: SuppressionReason = (
                    row_reason if row_reason in valid_reasons else reason  # type: ignore[assignment]
                )
                if addr:
                    entries.append((addr, resolved, norm.get("source") or source or file.name))
    elif suffix == ".json":
        payload = json.loads(file.read_text(encoding="utf-8"))
        for item in payload:
            if isinstance(item, str):
                entries.append((item, reason, source or file.name))
            elif isinstance(item, dict) and item.get("email"):
                row_reason = str(item.get("reason", "")).lower()
                resolved = (
                    row_reason if row_reason in valid_reasons else reason  # type: ignore[assignment]
                )
                entries.append(
                    (str(item["email"]), resolved, item.get("source") or source or file.name)
                )
    else:
        for line in file.read_text(encoding="utf-8").splitlines():
            addr = line.strip()
            if addr and not addr.startswith("#"):
                entries.append((addr, reason, source or file.name))

    count = db.add_suppressions_bulk(entries)
    console.print(f"[green]Imported {count} suppression records.[/green]")


def _execute_single_mail(
    *,
    file: Optional[Path],
    to: Optional[list[str]],
    subject: Optional[str],
    body: Optional[str],
    text: Optional[Path],
    html: Optional[Path],
    cc: Optional[list[str]],
    bcc: Optional[list[str]],
    attach: Optional[list[Path]],
    inline: Optional[list[Path]],
    draft: bool,
    dry_run: bool,
    yes: bool,
    profile: Optional[str],
    db_path: Optional[Path],
    env_file: Optional[Path],
) -> None:
    config = _load_app_config(
        env_file=env_file,
        db_path=db_path,
        profile=profile,
        require_smtp=not dry_run and not draft,
        require_imap=not dry_run and draft,
        require_sender=True,
    )

    parsed_file = None
    if file is not None:
        try:
            parsed_file = load_single_mail_file(file)
        except SingleMailParseError as exc:
            err_console.print(f"[red]Failed to parse email file:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    if to:
        to_parsed = parse_recipient_emails(",".join(to))
        if not to_parsed:
            err_console.print("[red]Invalid --to email address(es).[/red]")
            raise typer.Exit(code=1)
        to_header = ", ".join(to_parsed)
    elif parsed_file and parsed_file.to:
        to_header = parsed_file.to
    else:
        err_console.print("[red]Recipient address is required (pass --to or include 'To:' in the file).[/red]")
        raise typer.Exit(code=1)

    cc_header: str | None = parsed_file.cc if parsed_file else None
    if cc:
        cc_parsed = parse_recipient_emails(",".join(cc))
        if not cc_parsed:
            err_console.print("[red]Invalid --cc email address(es).[/red]")
            raise typer.Exit(code=1)
        cc_header = ", ".join(cc_parsed)

    bcc_header: str | None = parsed_file.bcc if parsed_file else None
    if bcc:
        bcc_parsed = parse_recipient_emails(",".join(bcc))
        if not bcc_parsed:
            err_console.print("[red]Invalid --bcc email address(es).[/red]")
            raise typer.Exit(code=1)
        bcc_header = ", ".join(bcc_parsed)

    resolved_subject = subject or (parsed_file.subject if parsed_file else None)
    if not resolved_subject:
        err_console.print("[red]Subject is required (pass --subject or include 'Subject:' in the file).[/red]")
        raise typer.Exit(code=1)

    text_content = body
    if text_content == "-":
        text_content = sys.stdin.read()
    elif text is not None:
        text_content = load_template_text(text, "text")
    elif text_content is None and parsed_file is not None:
        text_content = parsed_file.body

    html_content = (
        load_template_text(html, "HTML")
        if html is not None
        else (parsed_file.html_body if parsed_file else None)
    )

    pre_built_msg = parsed_file.raw_eml_message if parsed_file else None
    if pre_built_msg is None and not text_content and not html_content:
        err_console.print("[red]Provide --body, --text, --html, or a non-empty --file.[/red]")
        raise typer.Exit(code=1)

    merged_attachments = list(
        dict.fromkeys([*(parsed_file.attachments if parsed_file else ()), *(str(p) for p in (attach or []))])
    )
    merged_inline = list(
        dict.fromkeys([*(parsed_file.inline_images if parsed_file else ()), *(str(p) for p in (inline or []))])
    )

    for att_str in (*merged_attachments, *merged_inline):
        if not Path(att_str).is_file():
            err_console.print(f"[red]File not found:[/red] {att_str}")
            raise typer.Exit(code=1)

    if not dry_run and not yes:
        verb = "Save draft" if draft else "Send email"
        confirmed = typer.confirm(
            f"{verb} from {config.sender.from_email} to {to_header} ({resolved_subject})?"
        )
        if not confirmed:
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    try:
        msg = send_quick_email(
            config=config,
            to_email=to_header,
            subject=resolved_subject,
            body=text_content,
            html_body=html_content,
            cc=cc_header,
            bcc=bcc_header,
            attachments=merged_attachments,
            inline_images=merged_inline,
            pre_built_message=pre_built_msg,
            draft_mode=draft,
            dry_run=dry_run,
        )
    except Exception as exc:
        err_console.print(f"[red]Send failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if dry_run:
        console.print(
            Panel(
                f"[bold]From:[/bold] {msg['From']}\n"
                f"[bold]To:[/bold] {msg['To']}\n"
                f"[bold]Cc:[/bold] {msg.get('Cc') or 'None'}\n"
                f"[bold]Bcc:[/bold] {msg.get('Bcc') or 'None'}\n"
                f"[bold]Subject:[/bold] {msg['Subject']}\n"
                f"[bold]Attachments:[/bold] {len(list(msg.iter_attachments()))}",
                title="Single-Mail Dry Run",
                border_style="cyan",
            )
        )
    elif draft:
        console.print(f"[green]Saved draft for[/green] {to_header}")
    else:
        console.print(f"[green]Sent email to[/green] {to_header}")


@app.command("quick-send")
def quick_send(
    to: Optional[list[str]] = typer.Option(None, "--to", "-t", help="Recipient email(s) (repeatable or comma-separated)."),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Email subject."),
    file: Optional[Path] = typer.Option(
        None, "--file", "-f", help="Single-mail file (.txt, .md, .html, .json, or .eml)."
    ),
    body: Optional[str] = typer.Option(
        None, "--body", "-b", help="Plain-text body (or '-' to read from stdin)."
    ),
    text: Optional[Path] = typer.Option(None, "--text", help="Path to plain-text body file."),
    html: Optional[Path] = typer.Option(None, "--html", help="Path to HTML body file."),
    cc: Optional[list[str]] = typer.Option(None, "--cc", help="CC recipient email(s)."),
    bcc: Optional[list[str]] = typer.Option(None, "--bcc", help="BCC recipient email(s)."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "--resume", "-a", help="Attachment file path (repeatable)."
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    draft: bool = typer.Option(False, "--draft", "--drafts", help="Save to IMAP Drafts instead of sending."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate & preview without sending."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send (or save as draft) a single email from CLI flags or a .txt/.md/.html/.json/.eml file."""
    _execute_single_mail(
        file=file,
        to=to,
        subject=subject,
        body=body,
        text=text,
        html=html,
        cc=cc,
        bcc=bcc,
        attach=attach,
        inline=inline,
        draft=draft,
        dry_run=dry_run,
        yes=yes,
        profile=profile,
        db_path=db_path,
        env_file=env_file,
    )


@app.command("send-file")
def send_file(
    file: Path = typer.Argument(..., help="Email file (.txt, .md, .html, .json, or .eml)."),
    to: Optional[list[str]] = typer.Option(None, "--to", "-t", help="Override recipient email(s)."),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Override email subject."),
    cc: Optional[list[str]] = typer.Option(None, "--cc", help="Override CC recipient email(s)."),
    bcc: Optional[list[str]] = typer.Option(None, "--bcc", help="Override BCC recipient email(s)."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "--resume", "-a", help="Additional attachment file path (repeatable)."
    ),
    inline: Optional[list[Path]] = typer.Option(
        None, "--inline", help="Inline image file path for HTML cid:<filename> (repeatable)."
    ),
    draft: bool = typer.Option(False, "--draft", "--drafts", help="Save to IMAP Drafts instead of sending."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate & preview without sending."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send (or save as draft) a single email directly from a .txt, .md, .html, .json, or .eml file."""
    _execute_single_mail(
        file=file,
        to=to,
        subject=subject,
        body=None,
        text=None,
        html=None,
        cc=cc,
        bcc=bcc,
        attach=attach,
        inline=inline,
        draft=draft,
        dry_run=dry_run,
        yes=yes,
        profile=profile,
        db_path=db_path,
        env_file=env_file,
    )


@account_app.command("add")
def account_add(
    name: str = typer.Argument(..., help="Short profile name (e.g. gmail, outlook, work)."),
    email: str = typer.Option(..., "--email", "-e", help="Sender email address."),
    password: str = typer.Option(
        ..., "--password", "-w", prompt=True, hide_input=True, help="SMTP/IMAP password or app password."
    ),
    provider: Optional[str] = typer.Option(
        None,
        "--provider",
        help="Provider preset: gmail, outlook, yahoo, zoho, icloud, or custom (auto-detected if omitted).",
    ),
    from_name: Optional[str] = typer.Option(None, "--from-name", help="Display name."),
    username: Optional[str] = typer.Option(None, "--username", help="Login username if different from email."),
    smtp_host: Optional[str] = typer.Option(None, "--smtp-host", help="Custom SMTP host."),
    smtp_port: Optional[int] = typer.Option(None, "--smtp-port", help="Custom SMTP port."),
    smtp_security: Optional[SecurityMode] = typer.Option(
        None, "--smtp-security", help="starttls, ssl, or none."
    ),
    imap_host: Optional[str] = typer.Option(None, "--imap-host", help="Custom IMAP host."),
    imap_port: Optional[int] = typer.Option(None, "--imap-port", help="Custom IMAP port."),
    drafts_mailbox: Optional[str] = typer.Option(
        None, "--drafts-mailbox", help="Override Drafts folder name."
    ),
    reply_to: Optional[str] = typer.Option(None, "--reply-to", help="Reply-To address."),
    default: bool = typer.Option(False, "--default", help="Set as active default account."),
) -> None:
    """Save an email account profile (Gmail, Outlook, Yahoo, Zoho, iCloud, or custom)."""
    try:
        profile_obj = build_account_profile(
            name=name,
            email=email,
            password=password,
            provider=provider,
            from_name=from_name,
            username=username,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            smtp_security=smtp_security,
            imap_host=imap_host,
            imap_port=imap_port,
            drafts_mailbox=drafts_mailbox,
            reply_to=reply_to,
        )
        upsert_account(profile_obj, set_default=default)
    except (AccountStoreError, ValueError) as exc:
        err_console.print(f"[red]Failed to add account:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]Saved profile '{profile_obj.name}'[/green] "
        f"({profile_obj.email}, provider={profile_obj.provider}, smtp={profile_obj.smtp_host}:{profile_obj.smtp_port})"
    )


@account_app.command("import-env")
def account_import_env(
    name: str = typer.Argument("default", help="Profile name to save the .env account under."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
    default: bool = typer.Option(True, "--default/--no-default", help="Set as active default profile."),
) -> None:
    """Import your existing .env email configuration into a named account profile."""
    resolved_env = resolve_env_file(env_file)
    if not resolved_env.is_file():
        err_console.print(f"[red]No .env file found at[/red] {resolved_env}")
        raise typer.Exit(code=1)

    cfg = _load_app_config(env_file=resolved_env, require_smtp=True, require_sender=True)
    try:
        profile_obj = build_account_profile(
            name=name,
            email=cfg.sender.from_email,
            password=cfg.smtp.password,
            from_name=cfg.sender.from_name,
            username=cfg.smtp.username,
            smtp_host=cfg.smtp.host,
            smtp_port=cfg.smtp.port,
            smtp_security=cfg.smtp.security,
            imap_host=cfg.imap.host,
            imap_port=cfg.imap.port,
            drafts_mailbox=cfg.imap.drafts_mailbox,
            reply_to=cfg.sender.reply_to,
            unsubscribe_url=cfg.sender.unsubscribe_url,
            unsubscribe_email=cfg.sender.unsubscribe_email,
        )
        upsert_account(profile_obj, set_default=default)
    except (AccountStoreError, ValueError) as exc:
        err_console.print(f"[red]Failed to import .env account:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]Imported .env account into profile '{profile_obj.name}'[/green] ({profile_obj.email})"
    )


@account_app.command("list")
def account_list() -> None:
    """List saved email account profiles."""
    default_name, profiles = list_accounts()
    if not profiles:
        fallback_env = resolve_env_file(None)
        if fallback_env.is_file():
            try:
                cfg = load_config(env_file=fallback_env)
                if cfg.sender.from_email:
                    console.print(
                        f"[cyan]Active .env account:[/cyan] {cfg.sender.from_email} "
                        f"({cfg.smtp.host}:{cfg.smtp.port}) from {fallback_env}\n"
                        "[yellow]No named profiles in accounts.json yet. "
                        "Run 'pyoutbox account import-env personal' to save it, or 'pyoutbox account add' for another account.[/yellow]"
                    )
                    return
            except ConfigError:
                pass
        console.print("[yellow]No saved account profiles. Add one with 'pyoutbox account add'.[/yellow]")
        return

    table = Table(title="Saved Email Accounts")
    table.add_column("Profile", style="cyan")
    table.add_column("Default")
    table.add_column("Email")
    table.add_column("Provider")
    table.add_column("SMTP")
    table.add_column("IMAP")
    for acct in profiles:
        table.add_row(
            acct.name,
            "*" if acct.name == default_name else "",
            acct.email,
            acct.provider,
            f"{acct.smtp_host}:{acct.smtp_port} ({acct.smtp_security})",
            f"{acct.imap_host}:{acct.imap_port}",
        )
    console.print(table)


@account_app.command("use")
def account_use(
    name: str = typer.Argument(..., help="Profile name to make default."),
) -> None:
    """Switch the active default email account profile."""
    try:
        set_default_account(name)
    except AccountStoreError as exc:
        err_console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    console.print(f"[green]Active default account set to[/green] {name}")


def _execute_doctor(
    *,
    profile: Optional[str],
    env_file: Optional[Path],
    db_path: Optional[Path],
    skip_smtp: bool,
    skip_imap: bool,
) -> None:
    config = _load_app_config(env_file=env_file, db_path=db_path, profile=profile)
    results = run_doctor(config, check_smtp=not skip_smtp, check_imap=not skip_imap)

    table = Table(title="PyOutbox Diagnostics")
    table.add_column("Check", style="cyan")
    table.add_column("Status")
    table.add_column("Details")
    all_ok = True
    for item in results:
        status_label = "[green]PASS[/green]" if item.passed else "[red]FAIL[/red]"
        if not item.passed:
            all_ok = False
        table.add_row(item.name, status_label, item.detail)
    console.print(table)
    if not all_ok:
        raise typer.Exit(code=1)


@app.command("doctor")
def doctor(
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
    skip_smtp: bool = typer.Option(False, "--skip-smtp", help="Skip SMTP TLS/auth check."),
    skip_imap: bool = typer.Option(False, "--skip-imap", help="Skip IMAP folder/auth check."),
) -> None:
    """Verify config, SMTP TLS/auth, and IMAP INBOX/Drafts access (never prints secrets)."""
    _execute_doctor(
        profile=profile,
        env_file=env_file,
        db_path=db_path,
        skip_smtp=skip_smtp,
        skip_imap=skip_imap,
    )


@account_app.command("test")
def account_test(
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    db_path: Optional[Path] = typer.Option(None, "--db", help="SQLite database path."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
    skip_smtp: bool = typer.Option(False, "--skip-smtp", help="Skip SMTP TLS/auth check."),
    skip_imap: bool = typer.Option(False, "--skip-imap", help="Skip IMAP folder/auth check."),
) -> None:
    """Alias for 'pyoutbox doctor' to test a saved account profile."""
    _execute_doctor(
        profile=profile,
        env_file=env_file,
        db_path=db_path,
        skip_smtp=skip_smtp,
        skip_imap=skip_imap,
    )


@account_app.command("login-google")
def account_login_google(
    client_secrets: Path = typer.Option(
        ..., "--client-secrets", help="Path to Google OAuth client_secret.json file."
    ),
    email: Optional[str] = typer.Option(
        None, "--email", "-e", help="Gmail address for this OAuth profile."
    ),
    name: str = typer.Option(
        "gmail-oauth", "--name", "-n", help="Profile name to save in accounts.json."
    ),
    from_name: Optional[str] = typer.Option(
        None, "--from-name", help="Display name for outgoing emails."
    ),
    set_default: bool = typer.Option(
        True, "--default/--no-default", help="Set this OAuth profile as the active default."
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the login link without opening a browser window."
    ),
    print_token: bool = typer.Option(
        False,
        "--print-token",
        help="Print the obtained access token to stdout (disabled by default for safety).",
    ),
) -> None:
    """Sign in via Google browser link and save an auto-refreshing OAuth2 account profile."""
    try:
        creds = run_google_oauth_flow(client_secrets, open_browser=not no_browser)
    except OAuthTokenError as exc:
        err_console.print(f"[red]OAuth2 login failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    resolved_email = (email or "").strip() or typer.prompt("Gmail address for this account").strip()
    profile = build_account_profile(
        name=name,
        email=resolved_email,
        password="",
        provider="gmail",
        from_name=from_name,
        oauth_access_token=creds.access_token,
        oauth_refresh_token=creds.refresh_token,
        oauth_client_id=creds.client_id,
        oauth_client_secret=creds.client_secret,
        oauth_token_uri=creds.token_uri,
        oauth_token_expiry=creds.expiry,
    )
    upsert_account(profile, set_default=set_default)

    console.print(
        f"[green]Signed in and saved OAuth2 profile[/green] '{profile.name}' "
        f"({profile.email}){' [default]' if set_default else ''}."
    )
    if creds.refresh_token:
        console.print(
            "[dim]Refresh token saved locally (0600 permissions) — tokens auto-refresh silently.[/dim]"
        )
    else:
        console.print(
            "[yellow]Note:[/yellow] Google did not return a refresh token; re-run login when the access token expires."
        )
    if print_token:
        console.print(creds.access_token)


@account_app.command("remove")
def account_remove(
    name: str = typer.Argument(..., help="Profile name to delete."),
) -> None:
    """Delete a saved email account profile."""
    if remove_account(name):
        console.print(f"[green]Removed account profile[/green] {name}")
    else:
        console.print(f"[yellow]Account profile not found:[/yellow] {name}")


@drafts_app.command("list")
def drafts_list(
    limit: int = typer.Option(30, "--limit", "-n", help="Maximum recent drafts to show."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """List ALL drafts currently stored on your mail server (even drafts created outside CLI)."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            items = transport.list_server_drafts(limit=limit)
    except Exception as exc:
        err_console.print(f"[red]Failed to list server drafts:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not items:
        console.print("[yellow]No drafts found on the mail server.[/yellow]")
        return

    table = Table(title=f"Server Drafts ({config.imap.username or config.imap.host})")
    table.add_column("UID", style="cyan")
    table.add_column("To")
    table.add_column("Subject")
    table.add_column("Date")
    for item in items:
        table.add_row(item.uid, item.to or "(none)", item.subject or "(no subject)", item.date)
    console.print(table)


@drafts_app.command("send")
def drafts_send(
    uid: Optional[list[str]] = typer.Option(
        None, "--uid", "-u", help="Specific draft UID(s) from 'pyoutbox drafts list' (repeatable)."
    ),
    all_drafts: bool = typer.Option(
        False, "--all", help="Send ALL drafts currently in your server Drafts folder."
    ),
    email_delay: float = typer.Option(0.25, "--email-delay", help="Seconds between sends."),
    jitter: Optional[str] = typer.Option(
        None, "--jitter", help="Randomized delay range in seconds (e.g. 0.5-2.0)."
    ),
    fast: bool = typer.Option(False, "--fast", help="Disable delay between sends."),
    keep_server_drafts: bool = typer.Option(
        False, "--keep-server-drafts", help="Keep sent drafts in the server Drafts folder."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count matching server drafts without sending."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send ANY existing draft(s) from your mail server's Drafts folder via SMTP."""
    if not uid and not all_drafts:
        err_console.print(
            "[red]Specify at least one --uid from 'pyoutbox drafts list', or pass --all.[/red]"
        )
        raise typer.Exit(code=1)

    config = _load_app_config(
        env_file=env_file,
        profile=profile,
        require_smtp=not dry_run,
        require_imap=True,
        require_sender=False,
    )

    target_uids = None if all_drafts else list(uid or [])
    try:
        jitter_range = None if fast else parse_jitter(jitter)
    except ValueError as exc:
        err_console.print(f"[red]Invalid jitter:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not dry_run and not yes:
        label = "ALL drafts" if all_drafts else f"draft UID(s) {', '.join(target_uids or [])}"
        if not typer.confirm(f"Send {label} from {config.imap.username or config.sender.from_email}?"):
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    try:
        sent_count, err_count, errors = send_server_drafts(
            config=config,
            uids=target_uids,
            keep_server_drafts=keep_server_drafts,
            per_email_delay_seconds=0.0 if fast else email_delay,
            jitter=jitter_range,
            dry_run=dry_run,
        )
    except Exception as exc:
        err_console.print(f"[red]Failed to send server drafts:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if dry_run:
        console.print(f"[cyan]Dry-run:[/cyan] found {sent_count} server draft(s) ready to send.")
        return

    console.print(f"[green]Sent {sent_count} server draft(s)[/green] (failed: {err_count})")
    for err in errors:
        err_console.print(f"[red]- {err}[/red]")


@drafts_app.command("show")
def drafts_show(
    uid: str = typer.Argument(..., help="Draft UID from 'pyoutbox drafts list'."),
    save_attachments: Optional[Path] = typer.Option(
        None, "--save-attachments", "-o", help="Directory to save attachments into."
    ),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Inspect a server draft's headers, decoded body, and attachments by UID."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            msg = transport.read_draft(uid)
            saved_paths = (
                transport.save_attachments(msg, save_attachments)
                if (save_attachments is not None and msg.attachments)
                else []
            )
    except Exception as exc:
        err_console.print(f"[red]Failed to read draft UID {uid}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    att_summary = (
        ", ".join(f"{a.filename} ({a.size} B)" for a in msg.attachments)
        if msg.attachments
        else "None"
    )
    header_info = (
        f"[bold]UID:[/bold] {msg.uid}\n"
        f"[bold]From:[/bold] {msg.from_addr or '(none)'}\n"
        f"[bold]To:[/bold] {msg.to or '(none)'}\n"
        f"[bold]Cc:[/bold] {msg.cc or 'None'}\n"
        f"[bold]Date:[/bold] {msg.date or '(none)'}\n"
        f"[bold]Subject:[/bold] {msg.subject or '(no subject)'}\n"
        f"[bold]Attachments:[/bold] {att_summary}"
    )
    console.print(Panel(header_info, title=f"Server Draft {msg.uid}", border_style="cyan"))
    console.print(Panel(msg.text_body or "(empty body)", title="Body"))

    if saved_paths:
        console.print(
            "[green]Saved attachments:[/green] " + ", ".join(str(p) for p in saved_paths)
        )


@drafts_app.command("delete")
def drafts_delete(
    uid: Optional[list[str]] = typer.Option(
        None, "--uid", "-u", help="Specific draft UID(s) from 'pyoutbox drafts list' (repeatable)."
    ),
    all_drafts: bool = typer.Option(
        False, "--all", help="Delete ALL drafts currently in your server Drafts folder."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show matching server drafts without deleting."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Delete selected or all drafts from your mail server's Drafts folder."""
    if uid and all_drafts:
        err_console.print("[red]Pass either --uid or --all, not both.[/red]")
        raise typer.Exit(code=1)
    if not uid and not all_drafts:
        err_console.print(
            "[red]Specify at least one --uid from 'pyoutbox drafts list', or pass --all.[/red]"
        )
        raise typer.Exit(code=1)

    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            if all_drafts:
                items = transport.list_server_drafts(limit=0)
                target_uids = [item.uid for item in items]
            else:
                target_uids = [u.strip() for u in (uid or []) if u.strip()]

            if not target_uids:
                console.print("[yellow]No matching drafts found on the mail server.[/yellow]")
                return

            if dry_run:
                console.print(
                    f"[cyan]Dry-run:[/cyan] would delete {len(target_uids)} server draft(s) "
                    f"(UIDs: {', '.join(target_uids)})."
                )
                return

            if not yes:
                label = (
                    f"ALL {len(target_uids)} draft(s)"
                    if all_drafts
                    else f"draft UID(s) {', '.join(target_uids)}"
                )
                if not typer.confirm(
                    f"Permanently delete {label} from {config.imap.username or config.imap.host}?"
                ):
                    console.print("[yellow]Cancelled.[/yellow]")
                    raise typer.Exit(code=0)

            deleted_count = transport.delete_drafts_by_uid(target_uids)
    except typer.Exit:
        raise
    except Exception as exc:
        err_console.print(f"[red]Failed to delete server drafts:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Deleted {deleted_count} server draft(s).[/green]")


@inbox_app.command("folders")
def inbox_folders(
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """List all folders/labels available on the IMAP mail server."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            folders = transport.list_folders()
    except Exception as exc:
        err_console.print(f"[red]Failed to list folders:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not folders:
        console.print("[yellow]No folders returned by the mail server.[/yellow]")
        return

    table = Table(title=f"Mail Folders ({config.imap.username or config.imap.host})")
    table.add_column("Folder", style="cyan")
    table.add_column("Flags")
    for folder in folders:
        table.add_row(folder.name, " ".join(folder.flags))
    console.print(table)


@inbox_app.command("list")
def inbox_list(
    folder: str = typer.Option("INBOX", "--folder", "-f", help="IMAP folder name (default: INBOX)."),
    limit: int = typer.Option(20, "--limit", "-n", help="Maximum recent messages to show."),
    unread: bool = typer.Option(False, "--unread", "-u", help="Show only unread messages."),
    from_filter: Optional[str] = typer.Option(None, "--from", help="Filter by sender address or name."),
    subject: Optional[str] = typer.Option(None, "--subject", "-s", help="Filter by subject text."),
    query: Optional[str] = typer.Option(None, "--query", "-q", help="Search text in message."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """List recent emails in INBOX or another IMAP folder (newest first)."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            items = transport.list_messages(
                folder=folder,
                limit=limit,
                unread_only=unread,
                from_filter=from_filter,
                subject_filter=subject,
                query=query,
            )
    except Exception as exc:
        err_console.print(f"[red]Failed to list messages:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if not items:
        console.print(f"[yellow]No matching messages in {folder}.[/yellow]")
        return

    table = Table(title=f"{folder} ({config.imap.username or config.imap.host})")
    table.add_column("UID", style="cyan")
    table.add_column("Status")
    table.add_column("From")
    table.add_column("Subject")
    table.add_column("Date")
    for item in items:
        status_label = "[dim]Read[/dim]" if item.is_read else "[bold green]Unread[/bold green]"
        table.add_row(
            item.uid,
            status_label,
            item.from_addr or "(unknown)",
            item.subject or "(no subject)",
            item.date,
        )
    console.print(table)


@inbox_app.command("read")
def inbox_read(
    uid: str = typer.Argument(..., help="Message UID from 'pyoutbox inbox list'."),
    folder: str = typer.Option("INBOX", "--folder", "-f", help="IMAP folder name."),
    mark_read: bool = typer.Option(
        False, "--mark-read", help="Mark the message as read on the server."
    ),
    save_attachments: Optional[Path] = typer.Option(
        None, "--save-attachments", "-o", help="Directory to save attachments into."
    ),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Read a full email by UID and optionally save its attachments."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            msg = transport.read_message(uid, folder=folder, mark_read=mark_read)
            saved_paths = (
                transport.save_attachments(msg, save_attachments)
                if (save_attachments is not None and msg.attachments)
                else []
            )
    except Exception as exc:
        err_console.print(f"[red]Failed to read message UID {uid}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    att_summary = (
        ", ".join(f"{a.filename} ({a.size} B)" for a in msg.attachments)
        if msg.attachments
        else "None"
    )
    header_info = (
        f"[bold]UID:[/bold] {msg.uid} ({'Read' if msg.is_read else 'Unread'})\n"
        f"[bold]From:[/bold] {msg.from_addr}\n"
        f"[bold]To:[/bold] {msg.to}\n"
        f"[bold]Cc:[/bold] {msg.cc or 'None'}\n"
        f"[bold]Date:[/bold] {msg.date}\n"
        f"[bold]Subject:[/bold] {msg.subject or '(no subject)'}\n"
        f"[bold]Attachments:[/bold] {att_summary}"
    )
    console.print(Panel(header_info, title=f"{folder} — Message {msg.uid}", border_style="cyan"))
    console.print(Panel(msg.text_body or "(empty body)", title="Body"))

    if saved_paths:
        console.print(
            "[green]Saved attachments:[/green] " + ", ".join(str(p) for p in saved_paths)
        )


@inbox_app.command("mark")
def inbox_mark(
    uid: str = typer.Argument(..., help="Message UID."),
    folder: str = typer.Option("INBOX", "--folder", "-f", help="IMAP folder name."),
    unread: bool = typer.Option(False, "--unread", help="Mark as unread instead of read."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Mark an email as read or unread."""
    config = _load_app_config(env_file=env_file, profile=profile, require_imap=True)
    try:
        with ImapDraftTransport(config.imap) as transport:
            ok = transport.set_read_status(uid, seen=not unread, folder=folder)
    except Exception as exc:
        err_console.print(f"[red]Failed to update message status:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if ok:
        state = "unread" if unread else "read"
        console.print(f"[green]Marked UID {uid} as {state}.[/green]")
    else:
        err_console.print(f"[red]Could not update UID {uid} in {folder}.[/red]")
        raise typer.Exit(code=1)


@inbox_app.command("reply")
def inbox_reply(
    uid: str = typer.Argument(..., help="Message UID to reply to."),
    body: Optional[str] = typer.Option(None, "--body", "-b", help="Reply text (or '-' for stdin)."),
    text: Optional[Path] = typer.Option(None, "--text", help="Read reply text from file."),
    folder: str = typer.Option("INBOX", "--folder", "-f", help="IMAP folder name."),
    reply_all: bool = typer.Option(False, "--all", help="Reply to all To/Cc recipients."),
    no_quote: bool = typer.Option(False, "--no-quote", help="Omit quoted original message."),
    attach: Optional[list[Path]] = typer.Option(
        None, "--attach", "--resume", "-a", help="Attachment file path (repeatable)."
    ),
    draft: bool = typer.Option(False, "--draft", "--drafts", help="Save reply as draft instead of sending."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview reply without sending."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt."),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="Saved account profile."),
    env_file: Optional[Path] = typer.Option(None, "--env-file", help="Path to .env file."),
) -> None:
    """Send (or draft) a threaded reply to an email in INBOX or another folder."""
    config = _load_app_config(
        env_file=env_file,
        profile=profile,
        require_smtp=not dry_run and not draft,
        require_imap=True,
        require_sender=True,
    )

    reply_text = body
    if reply_text == "-":
        reply_text = sys.stdin.read()
    elif text is not None:
        reply_text = load_template_text(text, "text")
    if not reply_text:
        err_console.print("[red]Provide --body or --text for the reply.[/red]")
        raise typer.Exit(code=1)

    for att_path in attach or []:
        if not att_path.is_file():
            err_console.print(f"[red]Attachment file not found:[/red] {att_path}")
            raise typer.Exit(code=1)

    if not dry_run and not yes:
        verb = "Save reply draft" if draft else "Send reply"
        if not typer.confirm(f"{verb} to message UID {uid} in {folder}?"):
            console.print("[yellow]Cancelled.[/yellow]")
            raise typer.Exit(code=0)

    try:
        msg = reply_to_message(
            config=config,
            uid=uid,
            body=reply_text,
            folder=folder,
            reply_all=reply_all,
            include_quote=not no_quote,
            attachments=attach or (),
            draft_mode=draft,
            dry_run=dry_run,
        )
    except Exception as exc:
        err_console.print(f"[red]Reply failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    if dry_run:
        console.print(
            Panel(
                f"[bold]To:[/bold] {msg['To']}\n"
                f"[bold]Cc:[/bold] {msg.get('Cc') or 'None'}\n"
                f"[bold]Subject:[/bold] {msg['Subject']}\n"
                f"[bold]In-Reply-To:[/bold] {msg.get('In-Reply-To') or 'None'}",
                title="Reply Dry Run",
                border_style="cyan",
            )
        )
    elif draft:
        console.print(f"[green]Saved reply draft to[/green] {msg['To']} ({msg['Subject']})")
    else:
        console.print(f"[green]Sent reply to[/green] {msg['To']} ({msg['Subject']})")
