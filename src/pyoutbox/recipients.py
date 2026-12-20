"""Recipient list loading, validation, normalization, and deduplication."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Callable, Iterable

from pyoutbox.models import ImportReport, Recipient

EMAIL_REGEX = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)

EMAIL_ALIASES = ("email", "mail id", "mail_id", "mailid", "email id", "email_id", "e-mail", "to")
CC_ALIASES = ("cc",)
BCC_ALIASES = ("bcc",)
SUBJECT_ALIASES = ("subject",)
BODY_ALIASES = ("body", "message", "content", "text_body")
HTML_BODY_ALIASES = ("html", "html_body", "html body")
ATTACHMENT_ALIASES = ("attachment", "attachments", "file", "files")
INLINE_ALIASES = ("inline", "inline_image", "inline_images")

RESERVED_FIELDS = {
    *EMAIL_ALIASES,
    *CC_ALIASES,
    *BCC_ALIASES,
    "name",
    "consent_source",
    "opted_in_at",
    *SUBJECT_ALIASES,
    *BODY_ALIASES,
    *HTML_BODY_ALIASES,
    *ATTACHMENT_ALIASES,
    *INLINE_ALIASES,
}


class RecipientImportError(ValueError):
    """Raised when a recipient file cannot be parsed or lacks required fields."""


def normalize_email(email: str) -> str:
    """Normalize an email address for comparison and deduplication."""
    return email.strip().lower()


def parse_recipient_emails(raw_value: str) -> list[str] | None:
    """Parse one or more comma/semicolon-separated emails; return None if any is invalid."""
    parts = [normalize_email(part) for part in re.split(r"[,;]", raw_value) if part.strip()]
    if not parts:
        return None
    deduped: list[str] = []
    seen_local: set[str] = set()
    for addr in parts:
        if not is_valid_email(addr):
            return None
        if addr not in seen_local:
            seen_local.add(addr)
            deduped.append(addr)
    return deduped


def is_valid_email(email: str) -> bool:
    """Validate email syntax using practical RFC limits."""
    candidate = email.strip()
    if not candidate or len(candidate) > 254 or ".." in candidate:
        return False
    if "@" not in candidate:
        return False
    local, _, domain = candidate.partition("@")
    if not local or len(local) > 64 or not domain:
        return False
    return bool(EMAIL_REGEX.match(candidate))


def check_domain_mx(domain: str) -> bool:
    """Verify that the recipient domain publishes at least one MX record."""
    try:
        import dns.resolver  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RecipientImportError(
            "MX verification requires optional dependency 'dnspython'. "
            "Install with: pip install 'pyoutbox[mx]'"
        ) from exc

    try:
        answers = dns.resolver.resolve(domain, "MX")
        return len(answers) > 0
    except Exception:
        return False


def _clean_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _first_field(row: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for key in aliases:
        if key in row and row[key] is not None and str(row[key]).strip() != "":
            return row[key]
    return None


def _parse_attachments(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple)):
        return tuple(str(v).strip() for v in value if str(v).strip())
    raw = str(value).strip()
    if not raw:
        return ()
    return tuple(part.strip() for part in re.split(r"[;|]", raw) if part.strip())


def _parse_csv_rows(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise RecipientImportError(f"CSV file has no header row: {path}")
        lowered_fields = {name.strip().lower() for name in reader.fieldnames if name}
        if not any(alias in lowered_fields for alias in EMAIL_ALIASES):
            raise RecipientImportError(
                f"CSV file must include an email column (e.g. 'email' or 'mail id'): {path}"
            )
        rows: list[dict[str, Any]] = []
        for raw_row in reader:
            normalized_row = {
                (k.strip().lower() if k else ""): v
                for k, v in raw_row.items()
                if k is not None and k.strip()
            }
            rows.append(normalized_row)
        return rows


def _parse_json_rows(path: Path) -> list[dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RecipientImportError(f"Invalid JSON in {path}: {exc}") from exc

    if isinstance(payload, dict) and "recipients" in payload:
        payload = payload["recipients"]
    if not isinstance(payload, list):
        raise RecipientImportError(
            f"JSON recipient file must contain a list or {{'recipients': [...]}}: {path}"
        )

    rows: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            raise RecipientImportError(
                f"Each JSON recipient entry must be an object: {path}"
            )
        rows.append({str(k).strip().lower(): v for k, v in item.items()})
    return rows


def load_recipients(
    path: Path,
    *,
    suppressed_emails: set[str] | None = None,
    require_consent: bool = False,
    check_mx: bool = False,
    validate_attachments: bool = True,
    mx_checker: Callable[[str], bool] | None = None,
) -> ImportReport:
    """Load, validate, deduplicate, and filter recipients from CSV or JSON."""
    if not path.exists():
        raise RecipientImportError(f"Recipient file not found: {path}")

    suffix = path.suffix.lower()
    if suffix == ".csv":
        raw_rows = _parse_csv_rows(path)
    elif suffix == ".json":
        raw_rows = _parse_json_rows(path)
    else:
        raise RecipientImportError(
            f"Unsupported recipient file format '{suffix}'. Use .csv or .json."
        )

    suppressed = {normalize_email(e) for e in (suppressed_emails or set())}
    seen: set[str] = set()
    valid: list[Recipient] = []
    invalid_rows: list[dict[str, str]] = []
    duplicate_count = 0
    suppressed_count = 0
    mx_fn = mx_checker or check_domain_mx
    mx_cache: dict[str, bool] = {}

    for idx, row in enumerate(raw_rows, start=1):
        raw_email = _clean_str(_first_field(row, EMAIL_ALIASES)) or ""
        parsed_emails = parse_recipient_emails(raw_email)

        if parsed_emails is None:
            invalid_rows.append(
                {"row": str(idx), "email": raw_email, "reason": "invalid_email_syntax"}
            )
            continue

        email = ", ".join(parsed_emails)

        consent_source = _clean_str(row.get("consent_source"))
        opted_in_at = _clean_str(row.get("opted_in_at"))
        if require_consent and not (consent_source or opted_in_at):
            invalid_rows.append(
                {
                    "row": str(idx),
                    "email": email,
                    "reason": "missing_opt_in_consent_metadata",
                }
            )
            continue

        if check_mx:
            no_mx = False
            for addr in parsed_emails:
                domain = addr.partition("@")[2]
                if domain not in mx_cache:
                    mx_cache[domain] = mx_fn(domain)
                if not mx_cache[domain]:
                    no_mx = True
                    break
            if no_mx:
                invalid_rows.append(
                    {"row": str(idx), "email": email, "reason": "no_mx_record"}
                )
                continue

        attachments = _parse_attachments(_first_field(row, ATTACHMENT_ALIASES))
        inline_images = _parse_attachments(_first_field(row, INLINE_ALIASES))
        if validate_attachments:
            missing_files = [
                p for p in (*attachments, *inline_images) if not Path(p).is_file()
            ]
            if missing_files:
                invalid_rows.append(
                    {
                        "row": str(idx),
                        "email": email,
                        "reason": f"missing_attachment: {', '.join(missing_files)}",
                    }
                )
                continue

        raw_cc = _clean_str(_first_field(row, CC_ALIASES))
        cc_value: str | None = None
        if raw_cc:
            parsed_cc = parse_recipient_emails(raw_cc)
            if parsed_cc is None:
                invalid_rows.append(
                    {"row": str(idx), "email": email, "reason": "invalid_cc_syntax"}
                )
                continue
            cc_value = ", ".join(parsed_cc)

        raw_bcc = _clean_str(_first_field(row, BCC_ALIASES))
        bcc_value: str | None = None
        if raw_bcc:
            parsed_bcc = parse_recipient_emails(raw_bcc)
            if parsed_bcc is None:
                invalid_rows.append(
                    {"row": str(idx), "email": email, "reason": "invalid_bcc_syntax"}
                )
                continue
            bcc_value = ", ".join(parsed_bcc)

        eligible_emails = [addr for addr in parsed_emails if addr not in suppressed]
        if not eligible_emails:
            suppressed_count += 1
            continue
        dedup_key = ", ".join(sorted(eligible_emails))
        if dedup_key in seen:
            duplicate_count += 1
            continue
        seen.add(dedup_key)
        email = ", ".join(eligible_emails)

        attributes = {
            k: v
            for k, v in row.items()
            if k not in RESERVED_FIELDS and v is not None and str(v).strip() != ""
        }
        valid.append(
            Recipient(
                email=email,
                name=_clean_str(row.get("name")),
                consent_source=consent_source,
                opted_in_at=opted_in_at,
                subject=_clean_str(_first_field(row, SUBJECT_ALIASES)),
                body=_clean_str(_first_field(row, BODY_ALIASES)),
                html_body=_clean_str(_first_field(row, HTML_BODY_ALIASES)),
                cc=cc_value,
                bcc=bcc_value,
                attachments=attachments,
                inline_images=inline_images,
                attributes=attributes,
            )
        )

    return ImportReport(
        total_rows=len(raw_rows),
        valid=valid,
        invalid_rows=invalid_rows,
        duplicate_count=duplicate_count,
        suppressed_count=suppressed_count,
    )


def export_recipients(recipients: Iterable[Recipient], output_path: Path) -> int:
    """Write validated recipients to a CSV or JSON file."""
    items = list(recipients)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = output_path.suffix.lower()

    if suffix == ".json":
        payload = [
            {
                "email": r.email,
                "name": r.name,
                "consent_source": r.consent_source,
                "opted_in_at": r.opted_in_at,
                **({"subject": r.subject} if r.subject is not None else {}),
                **({"body": r.body} if r.body is not None else {}),
                **({"attachments": list(r.attachments)} if r.attachments else {}),
                **r.attributes,
            }
            for r in items
        ]
        output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return len(items)

    if suffix == ".csv":
        extra_keys: list[str] = sorted(
            {key for r in items for key in r.attributes.keys()}
        )
        base_fields = ["email", "name", "consent_source", "opted_in_at"]
        if any(r.subject is not None for r in items):
            base_fields.append("subject")
        if any(r.body is not None for r in items):
            base_fields.append("body")
        if any(r.attachments for r in items):
            base_fields.append("attachment")
        fieldnames = [*base_fields, *extra_keys]
        with output_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for r in items:
                row: dict[str, Any] = {
                    "email": r.email,
                    "name": r.name or "",
                    "consent_source": r.consent_source or "",
                    "opted_in_at": r.opted_in_at or "",
                }
                if "subject" in base_fields:
                    row["subject"] = r.subject or ""
                if "body" in base_fields:
                    row["body"] = r.body or ""
                if "attachment" in base_fields:
                    row["attachment"] = ";".join(r.attachments)
                for key in extra_keys:
                    row[key] = r.attributes.get(key, "")
                writer.writerow(row)
        return len(items)

    raise RecipientImportError(
        f"Unsupported export format '{suffix}'. Use .csv or .json."
    )
