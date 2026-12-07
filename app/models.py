from datetime import datetime, timezone
from enum import StrEnum

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(dt: datetime | None) -> datetime | None:
    """Toda data gravada no banco fica em UTC (o SQLite não guarda fuso)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def from_db(dt: datetime | None) -> datetime | None:
    """Datas lidas do SQLite voltam sem fuso; elas estão em UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class ContactStatus(StrEnum):
    NOVO = "novo"
    CONTATADO = "contatado"
    RESPONDEU = "respondeu"
    INTERESSADO = "interessado"
    CONTATO_POSTERIOR = "contato_posterior"
    REUNIAO_AGENDADA = "reuniao_agendada"
    RECUSOU = "recusou"
    DESCADASTRADO = "descadastrado"
    INVALIDO = "invalido"


# Status em que nenhuma mensagem de prospecção pode ser enviada.
BLOCKED_STATUSES = {ContactStatus.RECUSOU, ContactStatus.DESCADASTRADO, ContactStatus.INVALIDO}


class Channel(StrEnum):
    EMAIL = "email"
    WHATSAPP = "whatsapp"


class Contact(Base):
    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(primary_key=True)
    office_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(20), index=True)
    email: Mapped[str | None] = mapped_column(String(200), index=True)
    responsible: Mapped[str | None] = mapped_column(String(200))
    segment: Mapped[str | None] = mapped_column(String(120))
    priority: Mapped[int] = mapped_column(Integer, default=5)
    status: Mapped[str] = mapped_column(String(30), default=ContactStatus.NOVO, index=True)

    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False)
    email_opt_out: Mapped[bool] = mapped_column(Boolean, default=False)
    whatsapp_opt_in: Mapped[bool] = mapped_column(Boolean, default=False)
    whatsapp_opt_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    whatsapp_opt_in_source: Mapped[str | None] = mapped_column(String(300))

    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_contacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    follow_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    interactions: Mapped[list["Interaction"]] = relationship(
        back_populates="contact", cascade="all, delete-orphan", order_by="Interaction.created_at"
    )
    meetings: Mapped[list["Meeting"]] = relationship(back_populates="contact", cascade="all, delete-orphan")


class MessageTemplate(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    channel: Mapped[str] = mapped_column(String(20))
    subject: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    # WhatsApp: nome e idioma do template aprovado pela Meta. O corpo acima é só referência;
    # os campos {{...}} viram os parâmetros do template, na ordem de whatsapp_params.
    whatsapp_template_name: Mapped[str | None] = mapped_column(String(200))
    whatsapp_language: Mapped[str | None] = mapped_column(String(10), default="pt_BR")
    whatsapp_params: Mapped[str | None] = mapped_column(String(300))  # ex.: "responsavel,nome_escritorio"
    # Status do template na Meta, sincronizado pelo n8n (APPROVED, PENDING, REJECTED, PAUSED, DISABLED...)
    whatsapp_status: Mapped[str | None] = mapped_column(String(30))
    whatsapp_category: Mapped[str | None] = mapped_column(String(30))
    whatsapp_status_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CampaignStatus(StrEnum):
    ATIVA = "ativa"
    PAUSADA = "pausada"
    CANCELADA = "cancelada"


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id"))
    status: Mapped[str] = mapped_column(String(20), default=CampaignStatus.ATIVA)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    template: Mapped[MessageTemplate] = relationship()


# Status de mensagens de saída. Os de WhatsApp seguem a ordem dos eventos da Meta.
OUT_STATUS_RANK = {"pending": 0, "processing": 1, "simulated": 1, "sent": 2, "delivered": 3, "read": 4}
# Contam como "enviadas" no painel e no limite diário.
SENT_STATUSES = ("sent", "delivered", "read")
# Ocupam o limite diário enquanto aguardam o n8n.
IN_FLIGHT_STATUSES = ("pending", "processing")


class Interaction(Base):
    __tablename__ = "interactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    direction: Mapped[str] = mapped_column(String(10))  # "out" | "in" | "note"
    # out: pending | processing | simulated | sent | delivered | read | failed | blocked | cancelled
    # in: received
    status: Mapped[str] = mapped_column(String(20))
    content: Mapped[str | None] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(200), index=True)
    error: Mapped[str | None] = mapped_column(Text)
    ai_intent: Mapped[str | None] = mapped_column(String(40))
    ai_summary: Mapped[str | None] = mapped_column(Text)
    ai_suggested_reply: Mapped[str | None] = mapped_column(Text)
    # Pedidos de envio executados pelo n8n
    request_key: Mapped[str | None] = mapped_column(String(36), unique=True, index=True)
    template_id: Mapped[int | None] = mapped_column(ForeignKey("templates.id"))
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id"), index=True)
    dry_run: Mapped[bool | None] = mapped_column(Boolean)
    status_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    contact: Mapped[Contact] = relationship(back_populates="interactions")


class AppSetting(Base):
    """Configurações que mudam em tempo de execução (pausa global, status da conexão)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AutomationEvent(Base):
    """Histórico de execução dos workflows do n8n, registrado pelo backend."""

    __tablename__ = "automation_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    workflow: Mapped[str] = mapped_column(String(60))
    event: Mapped[str] = mapped_column(String(60))
    outcome: Mapped[str] = mapped_column(String(20))  # ok | blocked | failed | deferred | simulated
    request_key: Mapped[str | None] = mapped_column(String(36), index=True)
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class Suppression(Base):
    """Lista de supressão: hash de telefone/e-mail de quem pediu para sair ou foi apagado.

    Guarda só o hash, para que uma nova importação não volte a contatar a pessoa
    sem manter os dados pessoais dela.
    """

    __tablename__ = "suppressions"

    id: Mapped[int] = mapped_column(primary_key=True)
    value_hash: Mapped[str] = mapped_column(String(64), unique=True)
    reason: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Meeting(Base):
    __tablename__ = "meetings"

    id: Mapped[int] = mapped_column(primary_key=True)
    contact_id: Mapped[int] = mapped_column(ForeignKey("contacts.id"), index=True)
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(20), default="confirmada")  # confirmada | cancelada | realizada
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    contact: Mapped[Contact] = relationship(back_populates="meetings")
