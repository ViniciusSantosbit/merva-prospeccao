import smtplib
from email.message import EmailMessage
from email.utils import make_msgid

from app.config import get_settings


def send_email(to: str, subject: str, body: str, unsubscribe_url: str | None = None) -> str:
    """Envia um e-mail de texto simples por SMTP e devolve o Message-ID."""
    s = get_settings()
    msg = EmailMessage()
    msg["From"] = f"{s.sender_name} - {s.sender_org} <{s.smtp_from}>"
    msg["To"] = to
    msg["Subject"] = subject
    message_id = make_msgid(domain=s.smtp_from.split("@")[-1] if "@" in s.smtp_from else None)
    msg["Message-ID"] = message_id
    if unsubscribe_url:
        msg["List-Unsubscribe"] = f"<{unsubscribe_url}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    msg.set_content(body)

    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
        if s.smtp_use_tls:
            smtp.starttls()
        if s.smtp_user:
            smtp.login(s.smtp_user, s.smtp_password)
        smtp.send_message(msg)
    return message_id
