from app.importer import import_contacts, normalize_email, normalize_phone
from app.models import Contact
from app.services.suppression import suppress


def test_normalize_phone_prefers_mobile():
    assert normalize_phone("(61) 3225-5875 / (61) 98136-0319") == "+5561981360319"


def test_normalize_phone_inherits_ddd():
    assert normalize_phone("Tel: (61) 3976-4343 / 3344-2121 / 99970-2121") == "+5561999702121"


def test_normalize_phone_landline_only():
    assert normalize_phone("(61) 3352-6150") == "+556133526150"


def test_normalize_phone_invalid():
    assert normalize_phone("Não localizado") is None


def test_normalize_email_takes_first_valid():
    assert normalize_email("contabbsb@gmail.com; financeiro@contabbsb.com.br") == "contabbsb@gmail.com"
    assert normalize_email("E-mail não localizado") is None


CSV = (
    "Nome do escritório;Telefone;E-mail;Responsável;Prioridade;Autorizou WhatsApp\n"
    "Alfa;(61) 3000-0001 / (61) 99000-0001;contato@alfa.exemplo;Ana;1;não\n"
    "Beta;(61) 3000-0002;contato@beta.exemplo;;1;\n"
    "Gama;(61) 98000-0003;;Carlos;2;sim\n"
    "Sem contato;;;;3;\n"
).encode("utf-8")


def test_import_csv_and_dedupe(db):
    report = import_contacts(db, "lista.csv", CSV)
    assert report.inserted == 3
    assert report.skipped == 1

    alfa = db.query(Contact).filter_by(office_name="Alfa").one()
    assert alfa.phone == "+5561990000001"
    assert alfa.whatsapp_opt_in is False
    assert alfa.priority == 1

    gama = db.query(Contact).filter_by(office_name="Gama").one()
    assert gama.whatsapp_opt_in is True
    assert "planilha" in gama.whatsapp_opt_in_source

    again = import_contacts(db, "lista.csv", CSV)
    assert again.inserted == 0
    assert again.updated == 3


def test_import_skips_suppressed(db):
    suppress(db, "contato@beta.exemplo", reason="descadastro")
    db.commit()
    report = import_contacts(db, "lista.csv", CSV)
    assert report.inserted == 2
    assert db.query(Contact).filter_by(office_name="Beta").count() == 0
