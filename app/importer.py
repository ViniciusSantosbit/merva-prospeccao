"""Importação de contatos a partir de CSV ou Excel."""

import csv
import io
import re
import unicodedata
from dataclasses import dataclass, field

from openpyxl import load_workbook
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Contact, utcnow
from app.services.suppression import is_suppressed

DEFAULT_DDD = "61"

# Cabeçalho normalizado -> campo do modelo
HEADER_ALIASES = {
    "office_name": {"nome do escritorio", "escritorio", "nome", "empresa", "razao social", "nome_escritorio"},
    "phone": {"telefone", "telefones", "whatsapp", "celular", "fone", "tel"},
    "email": {"email", "e-mail", "emails", "e-mails"},
    "responsible": {"responsavel", "contato", "socio", "nome do responsavel"},
    "segment": {"segmento", "area", "area de atuacao", "especialidade"},
    "priority": {"prioridade", "grupo"},
    "whatsapp_opt_in": {"autorizou whatsapp", "whatsapp_opt_in", "opt-in whatsapp", "consentimento whatsapp"},
}


def _normalize_header(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", value.strip().lower().replace("_", " "))


def _map_headers(headers: list[str]) -> dict[int, str]:
    mapping = {}
    for idx, header in enumerate(headers):
        norm = _normalize_header(header)
        for fieldname, aliases in HEADER_ALIASES.items():
            if norm in {_normalize_header(a) for a in aliases} and fieldname not in mapping.values():
                mapping[idx] = fieldname
                break
    return mapping


def normalize_phone(raw: str | None, default_ddd: str = DEFAULT_DDD) -> str | None:
    """Converte '(61) 3225-5875 / 98136-0319' em um número E.164.

    Prefere celular (11 dígitos começando com 9 depois do DDD). Números sem DDD
    herdam o DDD do número anterior da mesma célula.
    """
    if not raw:
        return None
    parts = re.split(r"[/|;,]| ou ", str(raw))
    candidates: list[str] = []
    ddd = default_ddd
    for part in parts:
        digits = re.sub(r"\D", "", part)
        if digits.startswith("55") and len(digits) in (12, 13):
            digits = digits[2:]
        if digits.startswith("0") and len(digits) in (11, 12):
            digits = digits[1:]
        if len(digits) in (8, 9):
            digits = ddd + digits
        if len(digits) not in (10, 11):
            continue
        ddd = digits[:2]
        candidates.append(digits)
    if not candidates:
        return None
    mobiles = [d for d in candidates if len(d) == 11 and d[2] == "9"]
    chosen = mobiles[0] if mobiles else candidates[0]
    return "+55" + chosen


def is_mobile(e164: str | None) -> bool:
    return bool(e164) and len(e164) == 14 and e164[5] == "9"


def normalize_email(raw: str | None) -> str | None:
    if not raw:
        return None
    for part in re.split(r"[;,/\s]+", str(raw)):
        part = part.strip().lower()
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", part):
            return part
    return None


def _truthy(value) -> bool:
    return _normalize_header(str(value)) in {"sim", "s", "yes", "y", "true", "1", "x"}


def _read_rows(filename: str, content: bytes) -> list[list[str]]:
    name = filename.lower()
    if name.endswith((".xlsx", ".xlsm")):
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        return [["" if c is None else str(c) for c in row] for row in ws.iter_rows(values_only=True)]
    if name.endswith(".csv"):
        text = content.decode("utf-8-sig", errors="replace")
        first_line = text.splitlines()[0] if text.strip() else ""
        delimiter = max((";", ",", "\t"), key=first_line.count)
        return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    raise ValueError("Formato não suportado. Envie .csv ou .xlsx")


@dataclass
class ImportReport:
    inserted: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def import_contacts(db: Session, filename: str, content: bytes) -> ImportReport:
    rows = _read_rows(filename, content)
    report = ImportReport()
    if not rows:
        report.errors.append("Arquivo vazio")
        return report

    mapping = _map_headers(rows[0])
    if "office_name" not in mapping.values():
        report.errors.append("Coluna com o nome do escritório não encontrada")
        return report

    for line_no, row in enumerate(rows[1:], start=2):
        data = {fieldname: (row[idx].strip() if idx < len(row) and row[idx] else "") for idx, fieldname in mapping.items()}
        office = data.get("office_name")
        if not office:
            report.skipped += 1
            continue
        phone = normalize_phone(data.get("phone"))
        email = normalize_email(data.get("email"))
        if not phone and not email:
            report.skipped += 1
            report.errors.append(f"Linha {line_no}: sem telefone nem e-mail válido ({office})")
            continue
        if is_suppressed(db, phone, email):
            report.skipped += 1
            report.errors.append(f"Linha {line_no}: contato na lista de supressão, não importado")
            continue

        conditions = []
        if phone:
            conditions.append(Contact.phone == phone)
        if email:
            conditions.append(Contact.email == email)
        existing = db.scalar(select(Contact).where(or_(*conditions)))

        priority = None
        if data.get("priority"):
            digits = re.sub(r"\D", "", data["priority"])
            priority = int(digits) if digits else None

        if existing:
            existing.office_name = office
            existing.phone = existing.phone or phone
            existing.email = existing.email or email
            existing.responsible = data.get("responsible") or existing.responsible
            existing.segment = data.get("segment") or existing.segment
            if priority is not None:
                existing.priority = priority
            report.updated += 1
        else:
            contact = Contact(
                office_name=office,
                phone=phone,
                email=email,
                responsible=data.get("responsible") or None,
                segment=data.get("segment") or None,
                priority=priority if priority is not None else 5,
            )
            # Consentimento só é aceito se a planilha disser explicitamente que existe.
            if data.get("whatsapp_opt_in") and _truthy(data["whatsapp_opt_in"]):
                contact.whatsapp_opt_in = True
                contact.whatsapp_opt_in_at = utcnow()
                contact.whatsapp_opt_in_source = f"planilha importada: {filename}"
            db.add(contact)
            report.inserted += 1
    db.commit()
    return report
