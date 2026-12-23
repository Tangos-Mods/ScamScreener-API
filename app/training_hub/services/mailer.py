from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..config.settings import TrainingHubSettings
from ..core.common import _format_day_time


class EmailDeliveryError(RuntimeError):
    """An email could not be sent. The text is safe to log, it never contains the address of the recipient."""


@lru_cache(maxsize=1)
def _email_template_environment() -> Environment:
    base_dir = Path(__file__).resolve().parents[3]
    return Environment(
        loader=FileSystemLoader(str(base_dir / "sites" / "emails")),
        autoescape=select_autoescape(enabled_extensions=("html", "xml")),
        auto_reload=False,
    )


def _site_label(settings: TrainingHubSettings) -> str:
    if settings.public_base_url:
        host = (urlsplit(settings.public_base_url).hostname or "").strip()
        if host:
            return host
    return "ScamScreener"


def _render_email_html(template_name: str, **context: str) -> str:
    template = _email_template_environment().get_template(template_name)
    return template.render(**context)


def _build_email_message(
    settings: TrainingHubSettings,
    *,
    recipient_email: str,
    subject: str,
    plain_text: str,
    html_template_name: str,
    html_context: dict[str, str],
    attachments: list[dict[str, object]] | None = None,
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = settings.smtp_from_email
    message["To"] = recipient_email
    message["Subject"] = subject
    message.set_content(plain_text)
    message.add_alternative(_render_email_html(html_template_name, **html_context), subtype="html")
    for attachment in attachments or []:
        message.add_attachment(
            bytes(attachment.get("content", b"")),
            maintype=str(attachment.get("maintype", "application")),
            subtype=str(attachment.get("subtype", "octet-stream")),
            filename=str(attachment.get("filename", "attachment.bin")),
        )
    return message


def _send_message(settings: TrainingHubSettings, message: EmailMessage) -> None:
    try:
        _deliver_message(settings, message)
    except (smtplib.SMTPException, OSError) as exception:
        # The original error of a refused recipient contains the address.
        codes = [code for code, _ in getattr(exception, "recipients", {}).values()]
        code = getattr(exception, "smtp_code", codes[0] if codes else None)
        reason = type(exception).__name__ if code is None else f"{type(exception).__name__}, SMTP code {code}"
        raise EmailDeliveryError(f"Email delivery failed ({reason}).") from None


def _deliver_message(settings: TrainingHubSettings, message: EmailMessage) -> None:
    timeout_seconds = 15
    if settings.smtp_use_tls:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            timeout=timeout_seconds,
            context=context,
        ) as smtp:
            if settings.smtp_username:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(message)
        return

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=timeout_seconds) as smtp:
        smtp.ehlo()
        if settings.smtp_use_starttls:
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password)
        smtp.send_message(message)


def send_account_data_export_email(
    settings: TrainingHubSettings,
    recipient_email: str,
    requested_at: str,
    archive_name: str,
    archive_bytes: bytes,
    size_bytes: int,
) -> None:
    subject = "ScamScreener account data export"
    formatted_requested_at = f"{_format_day_time(requested_at)} UTC"
    message = _build_email_message(
        settings,
        recipient_email=recipient_email,
        subject=subject,
        plain_text=(
            "You asked for an export of your ScamScreener account data. It is attached to this email.\n\n"
            f"Requested at: {formatted_requested_at}\n"
            f"Attachment: {archive_name} ({int(size_bytes):,} bytes)\n\n"
            "For security reasons, the export leaves out secret hashes, internal server paths, the contents of training "
            "bundles and the full detail text of the audit log."
        ),
        html_template_name="account_data_export_email.html",
        html_context={
            "subject": subject,
            "site_label": _site_label(settings),
            "site_url": settings.public_base_url,
            "requested_at": formatted_requested_at,
            "archive_name": archive_name,
            "size_bytes": f"{int(size_bytes):,}",
            "support_email": settings.smtp_from_email,
        },
        attachments=[
            {
                "content": archive_bytes,
                "maintype": "application",
                "subtype": "zip",
                "filename": archive_name,
            }
        ],
    )

    _send_message(settings, message)


def send_account_deletion_email(
    settings: TrainingHubSettings,
    recipient_email: str,
    username: str,
    deleted_at: str,
) -> None:
    subject = "ScamScreener account deleted"
    formatted_deleted_at = f"{_format_day_time(deleted_at)} UTC"
    message = _build_email_message(
        settings,
        recipient_email=recipient_email,
        subject=subject,
        plain_text=(
            "An administrator deleted your ScamScreener account.\n\n"
            f"Username: {username}\n"
            f"Deleted at: {formatted_deleted_at}\n\n"
            f"If you believe this was a mistake, contact support at {settings.smtp_from_email}."
        ),
        html_template_name="account_deletion_email.html",
        html_context={
            "subject": subject,
            "site_label": _site_label(settings),
            "site_url": settings.public_base_url,
            "username": username,
            "deleted_at": formatted_deleted_at,
            "support_email": settings.smtp_from_email,
        },
    )

    _send_message(settings, message)

