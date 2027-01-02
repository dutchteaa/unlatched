"""The automatic browser: the whole run on an app with bugs and on the same app without them."""

import contextlib
import errno
import hashlib
import io
import ipaddress
import json
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urljoin

import httpx
import pytest
from conftest import (
    CANARY,
    FakePerson,
    address,
    container,
    docker,
    docker_objects,
    eventually,
    start,
)
from test_replay import ALICE, SECRET, App, get

from unlatched import automatic, browser, sandbox
from unlatched.automatic import (
    PROXY_SETTINGS,
    AutomaticBrowser,
    SetupCode,
    code_files_from_logs,
    download_packages,
    find_setup_code,
    logins_from_compose,
)
from unlatched.classify import Result, Verdict
from unlatched.compare import compare, load_report
from unlatched.compose import LABEL, container_ports, local_places
from unlatched.record import Contacted, load_lookups, load_recording
from unlatched.replay import PROXY_STOPPED, Replayer, TimeLimit, check_well_known
from unlatched.report import to_json, to_markdown, to_text
from unlatched.run import ByBrowser, CannotEnter, Options, Parts, _Test, run_app
from unlatched.sandbox import SandboxError

APPS = Path(__file__).parent / "apps"
LEAKY = APPS / "leaky" / "docker-compose.yml"
TIGHT = APPS / "tight" / "docker-compose.yml"
# From an earlier run on `leaky`. If you add a bug to that app, make a new one:
# uv run unlatched tests/apps/leaky/docker-compose.yml --output <folder>
EARLIER = Path(__file__).parent / "data" / "leaky-report.json"


# --- The words it looks for -------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "Delete my account",
        "Remove",
        "Reset everything",
        "Leave team",
        "Shut down",
        "Verwijderen",
        "Prullenbak",
        "Wissen",
        "Deactiveren",
        "Weggooien",
        "Opschonen",
        "Ontkoppelen",
        "Loskoppelen",
        "Account sluiten",
        "Löschen",
        "Entfernen",
        "Papierkorb",
        "Mülleimer",
        "Kündigen",
        "Verwerfen",
        "Trennen",
        "Konto schließen",
        "Supprimer",
        "Effacer",
        "Corbeille",
        "Désactiver",
        "Enlever",
        "Jeter",
        "Désabonner",
        "Fermer le compte",
        "Eliminar",
        "Borrar",
        "Papelera",
        "Dar de baja",
        "Descartar",
        "Desvincular",
        "Anular",
        "Cerrar cuenta",
        "Close account",
    ],
)
def test_dangerous_buttons_are_recognised(label):
    assert browser.DANGER.search(label)


@pytest.mark.parametrize(
    "label",
    [
        # Cross-language false friends: German "anlegen" (create), Spanish "leer" (read),
        # English "borrow"/"wish"/"wise", German "Ankündigung" (announcement),
        # surname "Muller", Spanish "borrador" (draft), German "herstellen" (make).
        "Konto anlegen",
        "Leer más",
        "Borrow a book",
        "Wish list",
        "Ankündigung",
        "Deskundig",
        "Muller",
        "Nuevo borrador",
        "Herstellen",
        "Opslaan",
        "Notitie toevoegen",
        "Speichern",
        "Notiz hinzufügen",
        "Enregistrer",
        "Ajouter une note",
        "Guardar",
        "Añadir nota",
    ],
)
def test_safe_words_in_other_languages_are_not_dangerous(label):
    assert not browser.DANGER.search(label)


@pytest.mark.parametrize(
    ("label", "goes_away"),
    [
        ("Skip", True),
        ("Skip this step", True),
        ("Got it!", True),
        ("Skip to content", False),
        ("Close", True),
        ("Close account", False),
        ("Overslaan", True),
        ("Sluiten", True),
        ("Account sluiten", False),
        ("Überspringen", True),
        ("Schließen", True),
        ("Konto schließen", False),
        ("Schließen Sie Ihr Konto", False),
        ("Fermer", True),
        ("Fermer le compte", False),
        ("Passer", True),
        ("Passer au contenu", False),
        ("Cerrar", True),
        ("Cerrar cuenta", False),
        ("Cerrar sesión", False),
        ("Fermer la session", False),
        ("Fermer ma session", False),
        ("Close session", False),
        ("Sessie sluiten", False),
        ("Saltar al contenido", False),
    ],
)
def test_messages_are_closed_but_a_skip_link_is_not_one(label, goes_away):
    assert bool(browser.GO_AWAY.search(label)) == goes_away


def test_clear_the_way_never_clicks_on_something_that_ends_the_session():
    # "Later" would go away, but this link logs us out.
    href = "http://127.0.0.1:1/logout"
    words = ["Fermer la session", "Later, log out", "Skip and delete"]
    for controls in ([control(label) for label in words], [control("Later", href=href)]):
        visitor, clicked = page_with("/", controls=controls), []
        visitor.click = lambda c, sends=False, clicked=clicked: clicked.append(c) or True
        visitor.clear_the_way()
        assert clicked == []


def test_clear_the_way_never_clicks_account_closing_buttons():
    clicked = []
    visitor = page_with(
        "/settings",
        controls=[
            control("Konto schließen"),
            control("Fermer le compte"),
            control("Cerrar cuenta"),
            control("Close my account"),
            control("Account sluiten"),
        ],
    )
    visitor.click = lambda c, sends=False: clicked.append(c) or True
    visitor.clear_the_way()
    assert clicked == []


@pytest.mark.parametrize(
    "label",
    [
        "Log out",
        "Sign out",
        "/logout",
        "/user/sign_out",
        "logoff",
        "Uitloggen",
        "Afmelden",
        "Abmelden",
        "Ausloggen",
        "Se déconnecter",
        "Déconnexion",
        "/deconnexion",
        "Cerrar sesión",
        "Cerrar la sesión",
        "Fermer la session",
        "Fermer ma session",
        "Salir",
        "Desconectar",
    ],
)
def test_logout_links_are_recognised(label):
    assert browser.LOG_OUT.search(label)


@pytest.mark.parametrize(
    "label",
    [
        "Blog outline",
        "New note",
        "Log in",
        "Inloggen",
        "Aanmelden",
        "Anmelden",
        "Se connecter",
        "Connexion",
        "Iniciar sesión",
    ],
)
def test_other_links_are_not_logout(label):
    assert not browser.LOG_OUT.search(label)


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Inloggen", True),
        ("Aanmelden", False),
        ("Anmelden", True),
        ("Anmeldung zum Sommerfest", False),
        ("Einloggen", True),
        ("Se connecter", True),
        ("Connexion", True),
        ("Iniciar sesión", True),
        ("Entrar", True),
        ("Uitloggen", False),
        ("Abmelden", False),
        ("Se déconnecter", False),
        ("Déconnexion", False),
        ("Cerrar sesión", False),
    ],
)
def test_login_words_in_other_languages_do_not_match_logout(label, expected):
    assert bool(browser.LOG_IN.search(label)) is expected


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        (
            browser.SIGN_UP,
            [
                "Account aanmaken",
                "Registreren",
                "Konto erstellen",
                "Konto anlegen",
                "Registrieren",
                "S'inscrire",
                "Créer un compte",
                "Registrarse",
                "Crear cuenta",
            ],
            ["Inloggen", "Anmelden", "Se connecter", "Iniciar sesión"],
        ),
        (
            browser.ADD,
            [
                "Notitie toevoegen",
                "Nieuwe notitie",
                "Notiz hinzufügen",
                "Neue Notiz",
                "Ajouter une note",
                "Nouvelle note",
                "Añadir nota",
                "Nueva nota",
            ],
            ["Opslaan", "Speichern", "Enregistrer", "Guardar"],
        ),
        (
            browser.SEND,
            ["Opslaan", "Speichern", "Enregistrer", "Guardar", "Volgende", "Weiter", "Suivant"],
            ["Annuleren", "Abbrechen", "Annuler", "Cancelar"],
        ),
        (
            browser.NEXT,
            ["Volgende", "Doorgaan", "Weiter", "Fortfahren", "Suivant", "Siguiente", "Continuar"],
            ["Terug", "Zurück", "Retour", "Volver"],
        ),
        (
            browser.NOT_SEND,
            [
                "Annuleren",
                "Terug",
                "Abbrechen",
                "Zurück",
                "Design wechseln",
                "Annuler",
                "Retour",
                "Cancelar",
                "Tema",
            ],
            ["Totaal", "Sistema", "Cartoon", "Save design", "Create design", "Upload design"],
        ),
        (
            browser.MENU,
            ["Profiel", "Instellingen", "Konto", "Einstellungen", "Compte", "Paramètres", "Cuenta"],
            ["Notities", "Notizen", "Notes", "Notas"],
        ),
        (
            browser.CODE,
            ["Geheim", "Sleutel", "Schlüssel", "Clé", "Jeton", "Código", "Secreto"],
            ["Article", "Clave", "Click"],
        ),
        (
            browser.OLD_PASSWORD,
            [
                "old_password",
                "oldPassword",
                "password_old",
                "oldPwd",
                "OldPass",
                "Huidig wachtwoord",
                "Oud wachtwoord",
                "oude_wachtwoord",
                "oudWachtwoord",
                "Aktuelles Passwort",
                "Altes Passwort",
                "altes_passwort",
                "altesPasswort",
                "passwort_alt",
                "Mot de passe actuel",
                "Contraseña actual",
            ],
            ["Cloud password", "Default password", "Salt"],
        ),
        (
            browser.NEW_PASSWORD,
            [
                "Nieuw wachtwoord",
                "Wachtwoord bevestigen",
                "Neues Passwort",
                "passwort_neu",
                "Passwort bestätigen",
                "Nouveau mot de passe",
                "Nueva contraseña",
            ],
            ["Wachtwoord", "Passwort", "Mot de passe", "Contraseña"],
        ),
        (
            browser.ACCOUNT,
            ["Mijn profiel", "Gebruikers", "Konto", "Mon compte", "Mi cuenta", "Usuarios"],
            ["Kontostand", "Lijst", "Rezepte", "Tous", "Todo"],
        ),
        (
            browser.AMOUNT,
            ["Aantal", "Prijs", "Anzahl", "Preis (EUR)", "Quantité", "Cantidad", "Precio"],
            ["Preisgericht", "Titel", "Description", "Nombre"],
        ),
    ],
)
def test_other_language_word_lists(pattern, good, bad):
    for label in good:
        assert pattern.search(label), label
    for label in bad:
        assert not pattern.search(label), label


# Normal English words and labels of apps. In an English app, no word from another language may
# change what the browser does.
ENGLISH = """
about access accessible activity actual actually add address admin advanced aide album albums all
alter alternative analytics ancient animals announcement annual answer anterior api app appearance
apps archive area arrange article articles assistant assistants attachment audio author automation
available back backup backups balance basic birthday board bookmark bookmarks books borrow brand
bread browse budget build bulk button cacher calculate calendar camera canary capacity caption
card carousel cart cartoon catalog categories category celery change channel charts chat chore
choose class classic clean client clients clipboard cloud code collection color column comment
community companies compare complete compute condition conditions confidentiality connection
connections contact content contributor cooking copy cost country course cover creative credit
current custom customer daily dashboard data database date deal default deliver demo design desk
destruction details device devices devise diary direct discover discussion display document
documents donate download draft drafts drive duplicate edit editor education elimination email
employee entries entry episode equipment event events example existing expense expenses explore
export extension external family favorite feature feed feedback field file files filter finance
folder folders follow font food form forum forward friends gallery game garden general gift goal
goals grade granular granularity graph group groups guest guide health highlight history holiday
home host household image images import inbox index info insight installer insurance interest
inventory invite invoice invoices item items job journal keep keyboard kitchen label land language
last latest layout leaderboard learn lesson library license limit link list lists loan local
location log logs lunch magazine mailing maintenance manage manual map market masquerade
mathematics maximum meal measure media meeting member members message messages metrics mobile
monitor month mood movie mull music mute name network news newsletter note notebook notes
notification notifications office open order orders organize original other outline overview owner
page paint paper partner password paste pattern pause pays payment people permission phone photo
photos picture places plan plant play playlist podcast poll portfolio position post preferences
preliminary present presentation preview price print priority privacy private product profiling
project projects property public publish purchase quality quantity question queue quick quiz quote
rating read recent recipe recipes record reduction reference region registrar relation release
reminder repetition repetitive reply report reports request resilience resilient resource resources
restaurant result review revocation reward role room rooms routine rule safety salt sample
schedule school science score script search section security select server service session
settings share shelf shipping shop shopping show site size sleep software song source space sport
staff star start statistics status storage store story student studio style subject suggestion
summary supplier support survey sync system table tag tags task tasks team template tenant test
text theme ticket tickets time timeline title today tool topic total track traffic training
transaction translate travel trip type unit update updates upload usage user users vacation value
vehicle version video videos view visitor volume vote wallet warehouse watch weather website week
weight welcome wise wish wizard work workflow workspace year zone
""".split()
ENGLISH += ["Preliminary results", "Such as: my first note", "AI Assistant", "Weather conditions"]
ENGLISH += [
    "Add land",
    "Create topic",
    "Such a day",
    "Order now",
    "Publish poll",
    "Eliminate waste",
]

# What 0.4.0 looked for, when it only knew English.
ONLY_ENGLISH = {
    "LOG_IN": r"\b(log|sign)[ -]?(in|on)\b",
    "SIGN_UP": r"\bsign[ -]?up\b|\bregist(er|ration)\b|\bcreate\b.{0,12}\b(account|user)\b"
    r"|\bget started\b|\bset ?up\b|\binstall(ation)?\b",
    "LOG_OUT": r"(?<![a-z])(log|sign)[ _-]?(out|off)(?![a-z])",
    "SURE_LOG_OUT": r"(?<![a-z])(log|sign)[ _-]?(out|off)(?![a-z])",
    "MENU": r"account|profile|user|avatar|menu|settings",
    "MAIN_MENU": r"\b(menu|hamburger|navigation|drawer|bars)\b",
    "REMOVES": r"delete|remove|destroy|erase|trash|uninstall|purge",
    "DANGER": r"delete|remove|destroy|erase|trash|reset|deactivate|disable|revoke|uninstall|clear"
    r"|purge|shut ?down|restart|reboot|leave|archive|block",
    "UNSAFE": r"delete|remove|destroy|erase|trash|reset|deactivate|disable|revoke|uninstall|clear"
    r"|purge|shut ?down|restart|reboot|leave|archive|block",
    "ADD": r"^\W*(new|add|create|compose|write|upload|start)\b|^\W*\+\W*$|\b(add|new)$",
    "SEND": r"\b(save|create|add|submit|post|publish|send|upload|continue|next|finish|done|ok"
    r"|install|set ?up|register|sign ?up|log ?in|sign ?in|start|confirm|go)\b",
    "NEXT": r"\b(next|continue|proceed|finish|complete)\b",
    "SETUP": r"\b(set ?up|install(ation|er)?|wizard|first run|onboarding)\b",
    "GO_AWAY": r"^\W*(skip(?! to\b)|ignore|got it|not now|maybe later|later|no thanks|close"
    r"|dismiss)\b",
    "RESTORES": r"restor|recover|migrat|\b(import|upload)\b",
    "NOT_SEND": r"cancel|back|show|hide|forgot|help|language|theme",
    "CODE": r"secret|token|code",
    "MAILED_CODE": r"(?<![a-z])(otp|pin)(?![a-z])|\bdigits?\b",
    "OTHER_CODE": r"post|zip|country|\barea|phone|currency|language|promo|coupon",
    "OLD_PASSWORD": r"current|existing|old",
    "NEW_PASSWORD": r"new|confirm|repeat|again",
    "TERMS": r"agree|terms|accept|privacy|consent",
    "WEB_ADDRESS": r"\burl\b|website|link",
    "USER_NAME": r"user|login|nick",
    "ANY_NAME": r"user|login|nick|name|mail",
    "SEARCH": r"^(search|filter)",
    # New in 0.5.0, so this is only what is English in them.
    "ICON_ADD": r"\b(new|add|plus|create|compose|write|upload)\b",
    "LOGIN_FIELD": r"mail|user|login|account|identifier",
    "NOT_LOGIN_FORM": r"newsletter|subscrib|mailing|updates|contact|comment|feedback",
    "ACCOUNT": r"\b(accounts?|profiles?|users?|avatar)\b",
    "AMOUNT": r"\b(amounts?|quantity|qty|prices?|costs?|servings|portions)\b",
}


@pytest.mark.parametrize("name", ONLY_ENGLISH)
def test_a_word_in_another_language_never_changes_an_english_app(name):
    assert len(ENGLISH) > 400
    now, before = getattr(browser, name), re.compile(ONLY_ENGLISH[name], re.I)
    now = re.compile(now, re.I) if isinstance(now, str) else now
    for label in ENGLISH:
        assert bool(now.search(label)) == bool(before.search(label)), label


def test_every_list_of_words_is_in_that_test():
    lists = {name for name, value in vars(browser).items() if isinstance(value, re.Pattern)}
    only_english = {"OTHER_LOGIN", "OTHER_ICON", "NOT_VERIFIED", "CAPTCHA_FIELD"}
    # These are whole sentences, lists of the others, or have only words that English doesn't have.
    others = {"VERIFY_EMAIL_TEXT", "NOT_AWAY", "PASSWORD_WORD"}
    # These only decide what we say about an app without a login.
    others |= {"LOGIN_WITH", "LOGIN_ADDRESS", "API_KEY"}
    others |= {"OTHER_PICTURES"}  # no words, but kinds of files
    assert lists - only_english - others == set(ONLY_ENGLISH) - {"SEARCH"}


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        # On a forum, this makes a topic.
        (
            browser.NOT_SEND,
            [
                "Tema",
                "Thema",
                "Thema wijzigen",
                "Thema wechseln",
                "Cambiar tema",
                "Changer le thème",
            ],
            ["Publicar tema", "Thema erstellen", "Tema nuevo", "Nieuw thema", "Thema plaatsen"],
        ),
        (
            browser.GO_AWAY,
            ["Passer", "Passer cette étape", "Passer l'introduction"],
            ["Passer commande", "Passer la commande", "Passer à la caisse"],
        ),
        # An assistant can also be something to chat with.
        (browser.SETUP, ["Ersteinrichtung", "Installatie"], ["Assistent", "Asistente"]),
        (
            browser.DANGER,
            ["verwijder_item", "notizLöschen", "/konto/loeschen/löschen", "Gelöschte Notizen"],
            ["Müller", "Muller", "Descartes"],
        ),
        (browser.SIGN_UP, ["Registrarse", "S'inscrire"], ["Registrar", "Cookies instellen"]),
        (browser.CODE, ["Einrichtungsschlüssel", "Installatiesleutel"], ["Clean"]),
        (browser.TERMS, ["Nutzungsbedingungen", "Conditions générales"], ["Air conditions"]),
        (browser.NEW_PASSWORD, ["nieuwWachtwoord", "neuesPasswort", "passwort_neu"], ["Neutral"]),
        (browser.ANY_NAME, ["Voornaam", "Nom"], ["Nominee"]),
    ],
)
def test_words_that_are_nearly_the_same(pattern, good, bad):
    for label in good:
        assert pattern.search(label), label
    for label in bad:
        assert not pattern.search(label), label


@pytest.mark.parametrize(
    ("pattern", "good", "bad"),
    [
        (
            browser.DANGER,
            "Kontolöschung Datenlöschung Datenbanklöschung Accountverwijdering Benutzerentfernung"
            " Passwortzurücksetzung Kontodeaktivierung Serverneustart Kontokündigung Kontosperrung"
            " Accountblokkering unwiderruflich Eliminación Effacement",
            "Ankündigung Vorankündigung Verkündigung Entsperren",
        ),
        (
            browser.OLD_PASSWORD,
            "huidigwachtwoord oudwachtwoord aktuellespasswort altespasswort motdepasseactuel"
            " ancienmotdepasse contrasenaactual",
            "neuespasswort nieuwwachtwoord nouveaumotdepasse nuevacontrasena passwort wachtwoord",
        ),
        (
            browser.NEW_PASSWORD,
            "neuespasswort nieuwwachtwoord nouveaumotdepasse nuevacontrasena passwortwiederholen"
            " passwortwiederholung passwortbestaetigen wachtwoordherhalen bevestigwachtwoord",
            "altespasswort huidigwachtwoord motdepasseactuel contrasenaactual passwort wachtwoord",
        ),
        (
            browser.LOGIN_FIELD,
            "nomutilisateur nombreusuario correoelectronico kundenkonto Kontoname",
            "titel nachricht",
        ),
        (browser.USER_NAME, "nomutilisateur nombreusuario firmenbenutzer", "titel vorname"),
        (browser.TERMS, "Gebruiksvoorwaarden Nutzungsbedingungen", "Nieuwsbrief"),
        (browser.NOT_LOGIN_FORM, "Kontaktformular Kundenkontakt", "Kundenkonto"),
    ],
)
def test_words_that_are_glued_together(pattern, good, bad):
    for word in good.split():
        assert pattern.search(word), word
    for word in bad.split():
        assert not pattern.search(word), word


# Every button and link here is one of a normal app. The first line is what 0.4.0 already knew.
SAVES = """
Save|Save and close|Save and exit|Save changes|Post reply|Continue
Opslaan|Opslaan en sluiten|Opslaan en afsluiten|Afsluiten en opslaan|Opslaan en terug
Opslaan en tonen|Bewaren en verlaten|Taal toevoegen|Hulp vragen|Bestelling afsluiten
Speichern|Speichern und schließen|Speichern und verlassen|Speichern und zurück|Wissen speichern
Speichern und anzeigen|Hilfe anfragen|Entfernung berechnen|Sprache hinzufügen|Kündigung speichern
Enregistrer|Enregistrer et fermer|Enregistrer et quitter|Enregistrer et retour|Envoyer un retour
Enregistrer et afficher|Ajouter une langue|Publier et afficher|Retirer de l'argent
Guardar|Guardar y cerrar|Guardar y salir|Guardar y volver|Guardar y mostrar|Pedir ayuda
Añadir idioma|Publicar tema|Volver a enviar
"""
NEVER_SENDS = """
Delete|Remove item|Reset|Clear|Leave team|Archive|Block user|Cancel|Go back|Close my account
Verwijderen|Lijst verwijderen|Prullenbak leegmaken|Annuleren|Terug
Terug naar inloggen|Zurück zum Login|Retour à la connexion|Volver al inicio
Löschen|Eintrag entfernen|Papierkorb leeren|Abbrechen|Zurück
Supprimer|Effacer la liste|Vider la corbeille|Annuler|Retour
Eliminar|Borrar todo|Vaciar papelera|Cancelar|Volver
"""


def texts(table):
    return [text for text in re.split(r"[|\n]", table) if text]


def sees(info):
    """Return a visitor of a page with only this button or link, and what they clicked on."""
    visitor, clicked = page_with("/notes", controls=[info]), []
    visitor.controls = lambda root=None: [(info | {"index": 0}, info["label"])]
    visitor.old_labels, visitor.tried, visitor.deadline = set(), set(), float("inf")
    visitor.made, visitor.canary, visitor.in_setup = 0, "canary", lambda: False
    visitor.page.locator = lambda _: SimpleNamespace(count=lambda: 0)
    visitor.page.keyboard = MagicMock()
    visitor.use_forms = visitor.use_loose_files = lambda *_, **__: None
    visitor.use_loose_fields = lambda *_: None
    visitor.user, visitor.email, visitor.names = "unlatched", "unlatched@example.com", []
    visitor.click = lambda c, sends=False: clicked.append(c) or True
    return visitor, clicked


@pytest.mark.parametrize("label", texts(SAVES))
def test_the_button_of_our_own_form_is_pressed(label):
    visitor, _ = sees(control(label, submit=True))
    assert visitor.send_button(None) == label
    assert visitor.send_button(None, sign_up=True) == label


@pytest.mark.parametrize("label", texts(NEVER_SENDS))
def test_a_button_that_removes_something_or_goes_back_is_not_pressed(label):
    visitor, _ = sees(control(label, submit=True))
    assert visitor.send_button(None) is None


@pytest.mark.parametrize("label", texts(SAVES + NEVER_SENDS))
def test_no_button_of_a_form_is_lost_since_0_4_0(label):
    # A leak stays hidden if we don't save our text. So the other languages may only stop a button
    # if they surely remove something, or if they only cancel or go back.
    danger, not_send = (
        re.compile(ONLY_ENGLISH[name], re.I).search(label) for name in ("DANGER", "NOT_SEND")
    )
    before = not (danger or not_send)
    now = bool(sees(control(label, submit=True))[0].send_button(None))
    allowed = browser.REMOVES.search(label) or re.fullmatch(browser.NOT_SEND, label)
    assert now == before or allowed or label == "Close my account"


@pytest.mark.parametrize(
    ("table", "opened"),
    [
        (
            "Notes|Documents|Notities|Blokken|Afsluiten|Kundige|Wissen|Wissen & Tipps|Entfernungen"
            "|Kündigungen|Trennung|Müllkalender|Sperrliste|Verlassene Orte|Archivierung"
            "|Résiliation|Quitter|Anular|Limpiar|Abandonar",
            True,
        ),
        (
            "Delete|Archive|Reset|Log out|Verwijderen|Uitloggen|Löschen|Abmelden|Supprimer"
            "|Se déconnecter|Eliminar|Cerrar sesión|Salir|Finalizar sesión|Terminer la session"
            "|Sitzung beenden|Sessie beëindigen|Cerrar todas las sesiones"
            "|Fermer toutes les sessions",
            False,
        ),
    ],
)
def test_links_are_opened_as_in_0_4_0_unless_they_surely_remove_something(table, opened):
    for label in table.split("|"):
        visitor, _ = sees(control(label, href="http://127.0.0.1:1/page"))
        assert bool(visitor.links()) is opened, label


@pytest.mark.parametrize(
    ("table", "clicked"),
    [
        (
            "New note|Add|Create list|Nieuwe notitie|Nieuw bericht|Notitie toevoegen"
            "|Maak een lijst|Schrijf een reactie|Neu|Neu anlegen|Neue Notiz|Neuer Eintrag"
            "|Notiz hinzufügen|Kommentar schreiben|Datei hochladen|Nouvelle note|Nouveau"
            "|Ajouter une note|Écrire un message|Nueva nota|Nuevo|Añadir nota|Crear lista",
            True,
        ),
        (
            "Empty list|Remove|Maak lijst leeg|Maak alles leeg|Maak ongedaan|Schrijf mij uit"
            "|Alles wissen|Wissen|Neu aufsetzen|Neu installieren|Neu generieren|Neu starten"
            "|Neu anmelden|Index neu erstellen|Konto auflösen|Crear de nuevo|Subir de nivel"
            "|Cancelar cuenta|Tout quitter|Kündigung anlegen",
            False,
        ),
    ],
)
def test_a_loose_button_is_only_clicked_if_it_clearly_adds_something(table, clicked):
    for label in table.split("|"):
        visitor, pressed = sees(control(label))
        visitor.create_things("http://127.0.0.1:1/notes")
        assert bool(pressed) is clicked, label


def adds(label, place, href=None):
    return control(label, href=href) | {"place": place}


def many_pages(pages, opens=None):
    """Return a visitor of an app with these buttons on its pages, and what they clicked on.

    `opens`: what is there too after a click on the button in this place.
    """
    visitor, clicked = sees(control(""))
    visitor.canary, opens, shown = CANARY, opens or {}, []

    def open_page(address):
        visitor.page.url = address
        shown[:] = pages[address.removeprefix(visitor.base)]
        return True

    def click(info, sends=False):
        clicked.append((visitor.page.url.removeprefix(visitor.base), info["place"]))
        shown.extend(opens.get(info["place"], []))
        return True

    visitor.open, visitor.click = open_page, click
    visitor.controls = lambda root=None: [(info, info) for info in shown]
    visitor.fields = lambda root=None: [(i, None) for i in shown if "kind" in i]
    for path in pages:
        open_page(visitor.base + path)
        visitor.create_things(visitor.base + path)
    return visitor, clicked


@pytest.mark.parametrize("busy", [0, 4])  # half seconds without anything to press
def test_the_app_gets_time_to_make_something(busy):
    # It can do that in the page itself, so there is no request to wait for. If we leave too early,
    # it never becomes ready.
    visitor, pressed = sees(control("New notebook"))
    app = SimpleNamespace(busy=0, waited=0, interrupted=False)
    old_controls = visitor.controls

    def click(button, sends=False):
        pressed.append(button)
        visitor.page.url, app.busy = "http://127.0.0.1:1/notebook", busy
        return True

    def open_page(address):
        app.interrupted = app.busy > 0
        visitor.page.url, app.busy = address, busy
        return True

    def wait(milliseconds):
        app.waited, app.busy = app.waited + 1, max(app.busy - 1, 0)

    visitor.click, visitor.open = click, open_page
    visitor.controls = lambda root=None: [] if app.busy else old_controls(root)
    visitor.look = lambda page: ([], "Making it...")
    visitor.can_load_more = lambda page: True
    visitor.page.wait_for_timeout = wait
    visitor.create_things("http://127.0.0.1:1/notes")
    assert pressed and not app.interrupted
    assert not app.busy  # so we can see the links of this page now
    assert app.waited == 2 * busy


def test_a_button_of_the_page_itself_goes_before_the_one_on_every_page():
    menu, own = adds("Create", "nav"), adds("Create", "main")
    pages = {"/": [menu], "/notes": [menu, own], "/tags": [menu, own], "/help": [menu]}
    _, clicked = many_pages(pages)
    assert clicked == [("/", "nav"), ("/notes", "main"), ("/tags", "main")]


def test_a_button_that_is_on_a_lot_of_pages_is_not_pressed_on_all_of_them():
    _, clicked = many_pages({f"/{name}": [adds("New", "main")] for name in "abcdefgh"})
    assert clicked == [("/a", "main")]
    # Not on the first page, so it can be another button each time. But there is a limit.
    pages = {"/": []} | {f"/{name}": [adds("New", "main")] for name in "abcdefgh"}
    _, clicked = many_pages(pages)
    assert clicked == [(f"/{name}", "main") for name in "abcd"]


def test_buttons_with_other_words_in_the_same_place_have_a_limit_too():
    row = [adds(f"Add a page to {one}{two}", "li") for one in "abcdefgh" for two in "abcde"]
    _, clicked = many_pages({"/": []} | {f"/{name}": row for name in "abcdefghijkl"})
    # Each of them once, as before, and then only a few on the other pages.
    assert len(clicked) == 40 + 8


def test_the_harmless_things_in_a_small_menu_are_used():
    link = adds("Import", "link", href="http://127.0.0.1:1/import")
    danger = [adds("New password, log out", "out"), adds("Create and delete old ones", "bad")]
    other = [adds("Help", "help"), adds("Add everything again: reset", "reset")]
    opens = {"nav": [adds("New note", "first"), adds("New list", "second"), link, *danger, *other]}
    visitor, clicked = many_pages({"/": [adds("Create", "nav")]}, opens)
    assert [place for _, place in clicked] == ["nav", "first", "nav", "second"]
    assert visitor.menu_links == ["http://127.0.0.1:1/import"]


def test_a_form_that_opens_is_no_menu():
    title = field("title") | {"label": "", "href": None, "menu": False, "submit": False}
    opens = {"nav": [title, adds("Add", "send")]}
    _, clicked = many_pages({"/": [adds("Create", "nav")]}, opens)
    assert [place for _, place in clicked] == ["nav"]


@pytest.mark.parametrize(
    ("table", "clicked"),
    [
        (
            "Account|My profile|User menu|Mijn profiel|Konto|Mein Konto|Benutzermenü|Mon compte"
            "|Cuenta|Mi cuenta|Menú",
            True,
        ),
        (
            "Delete account|Account sluiten|Konto auflösen|Konto löschen|Benutzer sperren"
            "|Clôturer le compte|Cancelar cuenta|Cerrar cuenta|Notes",
            False,
        ),
    ],
)
def test_only_a_menu_is_opened_to_look_for_the_logout(table, clicked):
    for label in table.split("|"):
        visitor, pressed = sees(control(label))
        assert not visitor.find_log_out()
        assert bool(pressed) is clicked, label


@pytest.mark.parametrize(
    ("table", "clicked"),
    [
        ("Close|Skip|Sluiten|Schließen|Später|Fermer|Compris|Cerrar|Entendido", True),
        (
            "Close all sessions|Close session|Cerrar todas las sesiones|Cerrar las sesiones"
            "|Cerrar otras sesiones|Fermer toutes les sessions|Fermer mes sessions"
            "|Fermer tous les comptes|Fermer définitivement|Fermer le projet|Cerrar cuentas"
            "|Schließen des Kontos|Sluiten van dossier|Ignorer cet utilisateur",
            False,
        ),
    ],
)
def test_only_a_message_is_closed(table, clicked):
    for label in table.split("|"):
        visitor, pressed = sees(control(label))
        visitor.clear_the_way()
        assert bool(pressed) is clicked, label


@pytest.mark.parametrize(
    ("label", "submit", "href", "pressed"),
    [
        ("Next step", False, "http://127.0.0.1:1/2", True),
        ("Paso siguiente", False, "http://127.0.0.1:1/2", True),
        ("Finalizar", False, None, True),
        ("Finalizar sesión", False, "http://127.0.0.1:1/end", False),
        ("Finalizar todas las sesiones", False, None, False),
        ("Terminer mes sessions", False, "http://127.0.0.1:1/end", False),
        ("Log out", True, None, False),
        ("Abmelden", True, None, False),
        ("Konto sperren und bestätigen", False, None, False),
    ],
)
def test_a_form_without_a_button_never_leads_to_the_logout(label, submit, href, pressed):
    # Then we look for a button in the rest of the page.
    visitor, _ = sees(control(label, submit=submit, href=href))
    assert visitor.send_button(None, outside=True) == (label if pressed else None)


def test_a_long_name_of_a_field_is_not_slow():
    started = time.perf_counter()
    for piece in ("aB", "a", "a_", "konto ", "schließen ", "Fermer ", "verwijder", "conditions "):
        for name in ONLY_ENGLISH:
            re.compile(getattr(browser, name)).search((piece * 20_000)[:20_000])
    assert time.perf_counter() - started < 5


def test_localized_fields_are_filled_with_matching_values():
    visitor = object.__new__(browser.Visitor)
    visitor.user, visitor.email, visitor.password = "me", "me@example.com", "pw"
    assert visitor.value_for("text", "gebruikersnaam", "t", None, None) == "me"
    assert visitor.value_for("text", "benutzername", "t", None, None) == "me"
    assert visitor.value_for("text", "nom d'utilisateur", "t", None, None) == "me"
    assert visitor.value_for("text", "usuario", "t", None, None) == "me"
    assert visitor.value_for("text", "correo electrónico", "t", None, None) == "me@example.com"
    assert visitor.value_for("text", "titel", "t", None, None) == "t"


def test_a_field_with_only_an_example_of_an_address_gets_an_address():
    visitor = object.__new__(browser.Visitor)
    visitor.user, visitor.email, visitor.password = "me", "me@example.com", "pw"
    address = visitor.value_for("text", "e.g. http://example.com/", "t", None, None)
    assert address == "https://example.com/t"
    assert visitor.value_for("text", "e.g. my first note", "t", None, None) == "t"


def test_probed_paths_stay_short_so_english_apps_are_not_slowed_down():
    assert len(browser.LOGIN_PATHS) == 6
    assert len(browser.SIGNUP_PATHS) == 6


def test_pages_that_are_all_alike_have_the_same_shape():
    shape = browser.shape
    assert shape("http://a/notes/12") == shape("http://a/notes/345")
    assert shape("http://a/notes?q=one&page=1") == shape("http://a/notes?page=2&q=two")
    assert shape("http://a/notes") != shape("http://a/files")
    assert shape("http://a/notes") != shape("http://a/notes?q=one")
    assert shape("http://a/#/notes/1") == shape("http://a/#/notes/2")
    assert shape("http://a/#/notes") != shape("http://a/#/files")
    # Another part of the app is on another port.
    assert shape("http://localhost:3000/") != shape("http://localhost:8000/")


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("/?page=users", "/?page=files", False),
        ("/?page=users&id=1", "/?page=files&id=1", False),
        ("/?page=admin/users", "/?page=admin/files", False),
        ("/#/settings", "/?page=settings", False),
        # Only another number, or a code that is new every time.
        ("/?page=users&id=1", "/?page=users&id=2", True),
        ("/?page=users&rid=5f3a9c1e", "/?page=users&rid=77be01aa", True),
        ("/?month=2026-01", "/?month=2026-02", True),
        ("/?page=1", "/?page=2", True),
        # The same list, in another way.
        ("/?page=users&sort=name", "/?page=users&sort=date", True),
        ("/?page=users&order_by=name&dir=asc", "/?page=users&order_by=date&dir=desc", True),
        ("/?filter=open", "/?filter=closed", True),
        ("/?q=summer", "/?q=winter", True),
        ("/?search=summer", "/?search=winter", True),
        ("/?text=what+is+new", "/?text=what+is+old", True),
        ("/?lang=nl", "/?lang=de", True),
        # This does something, so it is better not to open all of them.
        ("/?page=users&action=ban&id=1", "/?page=users&action=mail&id=1", True),
        ("/?do=ban", "/?do=mail", True),
        ("/?module=users", "/?module=files", False),
    ],
)
def test_a_word_in_the_address_can_be_another_page(one, other, same):
    page_of = browser.page_of
    assert (page_of(f"http://a{one}") == page_of(f"http://a{other}")) is same


class Linked(browser.Visitor):
    """An app with these pages, and the links on each of them."""

    def __init__(self, links):
        self.base, self.canary, self.deadline = "http://a", CANARY, float("inf")
        self.pages, self.opened, self.made = links, [], 0
        self.uploads = self.failed_uploads = 0
        self.finish_setup = self.clear_the_way = lambda: None
        self.open_menus = list
        self.page = SimpleNamespace(url="http://a/")

    def open(self, address, page=None):
        self.opened.append(address)
        self.page.url = urljoin(self.base, address)
        return True

    def links(self):
        links = self.pages(self.page.url) if callable(self.pages) else self.pages
        return [self.base + link for link in links]

    def create_things(self, address):
        pass


WORDS = ("news", "people", "help", "about", "rooms", "tags", "notes", "files")


def test_all_pages_on_one_address_are_opened():
    visitor = Linked([f"/?page={word}" for word in WORDS])
    seen = visitor.visit_pages(["http://a/"], create=False, limit=60)
    assert {address.partition("=")[2] for address in seen} == {"", *WORDS}
    assert not visitor.more_pages


def test_a_link_that_goes_away_when_we_make_something_is_still_opened():
    # Such as "Import your notes" on a page that has nothing yet.
    visitor = Linked(lambda _: ["/lists/1"] if visitor.made else ["/settings/import"])
    visitor.create_things = lambda address: setattr(visitor, "made", 1)
    seen = visitor.visit_pages(["http://a/"], create=True, limit=25)
    assert seen == ["http://a/", "http://a/settings/import", "http://a/lists/1"]


def test_the_answer_has_every_page_and_where_we_sent_something():
    def links(address):
        # Only after we made it, and only on the page that we opened before that.
        return ["/notes", "/people"] + ["/notes/1"] * (visitor.made and address == "http://a/")

    def create(address):
        visitor.made += address == "http://a/notes"
        visitor.accepted += address == "http://a/people"  # a picture that it takes right away

    visitor = Linked(links)
    visitor.create_things = create
    answer = visitor.use()
    sent = " (sent something)"
    assert answer["opened"] == ["/", f"/notes{sent}", f"/people{sent}", "/notes/1"]
    assert answer["pages"] == 3  # without what it only found when it looked once more


def test_endless_pages_still_stop():
    def links(address):
        number = int(re.search(r"\d+|$", address)[0] or 0) + 1
        sorts = [f"/?page=list&sort={word}" for word in WORDS]
        return [f"/?page=calendar&month={number}", *sorts, f"/?q={'x' * number}", "/last"]

    visitor = Linked(links)
    seen = visitor.visit_pages(["http://a/"], create=False, limit=60)
    assert "http://a/last" in seen
    assert len(seen) <= 14  # four of each kind, the start page and the last one
    # They are all alike, so nothing is missing.
    assert not visitor.more_pages


def test_pages_that_only_differ_in_a_word_come_after_all_others():
    # Such as a tag for every word that someone thought of.
    tags = [f"/?tag={chr(97 + one)}{chr(97 + two)}" for one in range(9) for two in range(9)]
    visitor = Linked([*tags, "/settings", "/people"])
    seen = visitor.visit_pages(["http://a/"], create=False, limit=20)
    assert seen[5:7] == ["http://a/settings", "http://a/people"]
    assert visitor.more_pages


def test_the_same_pages_with_new_codes_do_not_hide_the_other_pages():
    names = [*WORDS, "home", "people", "rules", "stats"]
    codes = iter(range(10**7, 10**8))
    visitor = Linked(lambda _: [f"/?page={name}&rid={next(codes)}" for name in names])
    seen = visitor.visit_pages(["http://a/"], create=False, limit=25)
    assert {name for name in names if any(f"={name}&" in link for link in seen)} == {*names}


def test_choosing_the_next_page_is_fast():
    def links(address):
        here = len(visitor.opened)
        items = [f"/item/{here}{number:03}?view=list" for number in range(400)]
        return [*(f"/page{word}" for word in "abcdefghij"), *items]

    visitor = Linked(links)
    start = time.monotonic()
    seen = visitor.visit_pages(["http://a/"], create=False, limit=60)
    assert len(seen) == 15  # the start page, ten others, and four of the items
    assert time.monotonic() - start < 5


def test_one_list_in_many_ways_does_not_hide_the_other_pages():
    lists = [f"/?view=list&{name}=1" for name in ("get", "state", "id", "week", "size", "at")]
    lists += [f"{link}&more={number}" for link in lists for number in range(4)]
    words = [f"/?view=settings&part={word}" for word in WORDS]
    notes = [f"/notes/{number}" for number in range(9)]
    seen = Linked([*lists, *notes, *words]).visit_pages(["http://a/"], create=False, limit=30)
    assert {link.removeprefix("http://a") for link in seen} >= {*words, *notes[:4]}


@pytest.mark.parametrize(("number", "left"), [(8, False), (81, True)])
def test_the_browser_says_if_it_left_out_pages(number, left):
    links = [f"/{chr(97 + n // 9)}/{chr(97 + n % 9)}" for n in range(number)]
    visitor = Linked(links)
    assert visitor.use()["pages_left"] is left


def request_to(address, failure="", page=False):
    return SimpleNamespace(
        url=address, failure=failure, is_navigation_request=lambda: page, method="GET"
    )


def answer_to(method, status, headers=None, page=False):
    request = SimpleNamespace(method=method, is_navigation_request=lambda: page)
    return SimpleNamespace(url="http://a/", status=status, headers=headers or {}, request=request)


@pytest.mark.parametrize(
    ("address", "failure", "contacted"),
    [
        ("https://cdn.example.org/a.js", "net::ERR_NAME_NOT_RESOLVED", {"cdn.example.org"}),
        ("http://127.0.0.1:4000/a.js", "net::ERR_ABORTED", set()),
        # This computer itself is not another server.
        ("http://127.0.0.1:9999/a.js", "net::ERR_CONNECTION_REFUSED", set()),
        ("http://localhost:9999/a.js", "net::ERR_CONNECTION_REFUSED", set()),
        ("data:text/plain,x", "net::ERR_ABORTED", set()),
        # The app itself doesn't allow this one, so no browser would send it.
        ("https://blocked.example.org/a.js", "csp", set()),
        ("https://blocked.example.org/a.js", "net::ERR_BLOCKED_BY_CSP", set()),
        ("wss://live.example.org/feed", None, {"live.example.org"}),
        ("http:///nowhere", None, set()),
    ],
)
def test_requests_to_other_servers_are_remembered(address, failure, contacted):
    visitor = object.__new__(browser.Visitor)
    visitor.contacted, visitor.on_answer = set(), lambda request: None
    visitor.is_container = lambda name: False
    visitor.base, visitor.missing = "http://127.0.0.1:4000", set()
    visitor.places = {visitor.base}
    visitor.on_failure(request_to(address, failure))
    assert visitor.contacted == contacted


def looks_up(monkeypatch, names):
    """Let Docker know only these names. It takes an address in numbers for what it is."""

    def lookup(name):
        if name in names or re.fullmatch(r"[0-9.]+", name):
            return names.get(name, name)
        raise socket.gaierror

    monkeypatch.setattr(browser.socket, "gethostbyname", lookup)


def test_what_the_pages_load_straight_from_a_container_is_remembered(monkeypatch):
    # The browser of the user can't do that. Ours could, and then we would miss it.
    looks_up(monkeypatch, {"notes": "172.20.0.3", "0a1b2c3d4e5f": "172.20.0.3"})
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.places = "http://127.0.0.1:4000", {"http://127.0.0.1:4000"}
    visitor.asked, visitor.container_ports = set(), {}
    visitor.missing, visitor.not_loaded, visitor.contacted = set(), set(), set()
    visitor.not_reached, visitor.on_answer = set(), lambda request: None
    visitor.network = ipaddress.ip_network("172.20.0.0/16")
    for url in (
        "http://me:secret@notes:8000/open/notes?token=1",
        "http://172.20.0.3:8000/a.png",
        "http://172.21.0.3:8000/a.png",
        "https://cdn.example.org/a.js",
        "http://127.0.0.1:4000/fine.js",
    ):
        visitor.on_failure(request_to(url, "net::ERR_NAME_NOT_RESOLVED"))
    visitor.remember_server("ws://0a1b2c3d4e5f:8000/live")
    for url in ("http://notes:8000/moved", "https://live.example.org/", "http://["):
        visitor.on_response(answer_to("GET", 403, headers={"x-unlatched-blocked": url}))
    assert visitor.not_reached == {
        "http://notes:8000/open/notes",
        "http://172.20.0.3:8000/a.png",
        "ws://0a1b2c3d4e5f:8000/live",
        "http://notes:8000/moved",
    }
    # Other servers stay what they were: information.
    assert visitor.contacted == {"172.21.0.3", "cdn.example.org"}
    visitor.not_loaded = set()
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    assert "http://172.20.0.3:8000/a.png" in visitor.enter()["why"]


def test_an_app_that_needs_another_port_says_so_when_nobody_gets_in(monkeypatch):
    # For example a page that gets everything from an API in another container.
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.missing, visitor.contacted = "http://localhost:3000", set(), set()
    visitor.places, visitor.not_loaded = {visitor.base, "http://localhost:8000"}, set()
    visitor.not_reached = set()
    visitor.on_answer = lambda request: None
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    assert visitor.enter() == {"ok": False, "why": "no"}
    ours = ["http://localhost:3000/a", "http://localhost:8000/a"]
    for url in (*ours, "http://me:secret@localhost:9000/b?token=1"):
        visitor.on_failure(SimpleNamespace(url=url, failure="net::ERR_CONNECTION_REFUSED"))
    why = visitor.enter()["why"]
    assert "http://localhost:9000" in why
    assert "3000" not in why
    assert "8000" not in why
    assert "token" not in why
    assert "secret" not in why


def test_what_the_pages_load_from_our_own_https_address_is_remembered():
    # The browser is on http, so this never works there. Without a word, a page that is half empty
    # would look like a good test.
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.places = "http://127.0.0.1:4000", {"http://127.0.0.1:4000"}
    visitor.missing, visitor.not_loaded, visitor.contacted = set(), set(), set()
    visitor.is_container = lambda name: False
    visitor.on_answer = lambda request: None
    for url in (
        "https://me:secret@127.0.0.1:4000/app.js?token=1",
        "http://127.0.0.1:4000/fine.js",
        "https://127.0.0.1:4001/other.js",
        "https://127.0.0.1.example.com:4000/cdn.js",
    ):
        visitor.on_failure(request_to(url, "net::ERR_CERT_AUTHORITY_INVALID"))
    visitor.remember_server("wss://127.0.0.1:4000/live")
    visitor.remember_server("ws://127.0.0.1:4000/live")
    assert visitor.not_loaded == {"https://127.0.0.1:4000/app.js", "wss://127.0.0.1:4000/live"}
    assert visitor.missing == {"https://127.0.0.1:4001"}
    assert visitor.contacted == {"127.0.0.1.example.com"}


@pytest.mark.parametrize("asks_for_https", [True, False])
def test_a_page_that_asks_for_https_itself_still_loads_everything(asks_for_https):
    # Our proxy only changes a header, and this can also be in the page.
    options = []
    page = SimpleNamespace(evaluate=lambda script: asks_for_https)
    context = MagicMock(new_page=lambda: page)
    chromium = SimpleNamespace(new_context=lambda **given: options.append(given) or context)
    config = {"address": "a", "places": [], "container_ports": {}, "canary": "c", "password": "p"}
    config |= {"given_logins": [], "common_logins": [], "only_given": False}
    visitor = browser.Visitor(chromium, {**config, "network": "172.20.0.0/16"})
    visitor.open = lambda address: visitor.not_loaded.add("https://a/after/a/redirect")
    assert visitor.first_look()["ok"]
    visitor.start_over(None, "", [])
    visitor.someone_else()
    assert [given["bypass_csp"] for given in options] == [False, asks_for_https, asks_for_https]
    # It loads from now on. If something really needs https://, we see that again.
    assert bool(visitor.not_loaded) != asks_for_https


def test_an_https_address_that_does_not_load_is_named_when_nobody_gets_in(monkeypatch):
    visitor = object.__new__(browser.Visitor)
    visitor.missing, visitor.not_loaded = set(), {"https://127.0.0.1:4000/app.js"}
    visitor.not_reached = set()
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    assert "https://127.0.0.1:4000/app.js" in visitor.enter()["why"]
    # An app can also send everyone to its other port, and then not even the start page opens.
    visitor.open = lambda address: False
    why = visitor.before()["why"]
    assert why.startswith("the start page did not open")
    assert "https://127.0.0.1:4000/app.js" in why
    assert "--port" in why
    # Not if we already use the right one.
    visitor.https = ["127.0.0.1:4000"]
    assert "--port" not in visitor.before()["why"]


def sent_to(address, ports, blocked):
    """Let the pages send a visitor to this address. We open the first of these ports."""
    published = [{"published": str(p), "target": t} for p, t in ports]
    project = {"services": {"web": {"ports": published}}}
    entry = ("web", ports[0][1])
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.asked = "http://127.0.0.1:4000", set()
    visitor.missing, visitor.not_loaded, visitor.contacted = set(), set(), set()
    visitor.not_reached = set()
    visitor.places = {visitor.base, *(f"http://{host}" for host in local_places(project, entry))}
    visitor.container_ports = json.loads(json.dumps(container_ports(project, entry)))
    visitor.is_container = lambda name: False
    visitor.on_answer = lambda request: None
    if blocked:  # the proxy stops most of these
        visitor.on_response(answer_to("GET", 403, headers={"x-unlatched-blocked": address}))
    else:
        visitor.on_failure(request_to(address, page=True))
    return visitor


@pytest.mark.parametrize("blocked", [True, False])
@pytest.mark.parametrize(
    ("address", "ports", "port"),
    [
        ("https://127.0.0.1:8443/login", [(8080, 8080), (8443, 8443)], 8443),
        # Browsers leave out port 443.
        ("https://localhost/", [(80, 80), (443, 443)], 443),
        ("https://localhost/", [(80, 8080), (443, 8443)], 8443),
        # --port wants the port inside the container.
        ("https://127.0.0.1:8444/", [(8080, 8080), (8444, 8443)], 8443),
        ("https://localhost:9444/", [(8080, 8080), (9444, 9443)], 9443),
    ],
)
def test_a_port_that_sends_everyone_to_https_names_the_right_one(
    monkeypatch, address, ports, port, blocked
):
    visitor = sent_to(address, ports, blocked)
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    answer = visitor.enter()
    assert answer["other_port"]
    assert answer["why"] == (
        f"no. This port sends visitors to HTTPS on port {port}. Choose that one with --port {port}"
    )
    visitor.open = lambda address: False
    assert f"--port {port}" in visitor.before()["why"]


@pytest.mark.parametrize(
    "address",
    [
        "https://localhost:9999/",
        "https://127.0.0.1:4000/",
        "https://localhost:8080/",
        "http://[bad",
    ],
)
def test_other_https_addresses_keep_their_own_message(monkeypatch, address):
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    for blocked in (True, False) if "bad" not in address else (True,):
        answer = sent_to(address, [(8080, 8080), (8443, 8443)], blocked).enter()
        assert "other_port" not in answer
        assert "This port sends" not in answer["why"]
    if "9999" in address:
        assert "https://localhost:9999, which is not in the compose file" in answer["why"]


def test_a_script_on_another_https_port_does_not_send_anyone_there(monkeypatch):
    visitor = sent_to("https://localhost:9999/", [(80, 80), (443, 443)], blocked=True)
    visitor.on_failure(request_to("https://localhost/a.js"))
    monkeypatch.setattr(browser.Visitor, "find_a_way_in", lambda self: {"ok": False, "why": "no"})
    assert "other_port" not in visitor.enter()


@pytest.mark.parametrize("other_port", [True, False])
def test_a_login_is_only_advised_if_it_can_help(monkeypatch, other_port):
    answer = {"ok": False, "why": "no", **({"other_port": True} if other_port else {})}

    class Browser(contextlib.nullcontext):
        asked = ()

        def __init__(self, *args, **values):
            super().__init__(self)

        def do(self, command, **values):
            return answer

    monkeypatch.setattr("unlatched.run.AutomaticBrowser", Browser)
    monkeypatch.setattr(_Test, "explain_crashes", lambda self: [])
    parts = SimpleNamespace(own=None, places={}, container_ports={})
    parts.replayer = SimpleNamespace(limit=TimeLimit(), check_proxy=lambda: None)
    person = FakePerson(interactive=False)
    test = _Test(person, "0123456789ab", 4000, CANARY, Options(), [], [], {}, parts)
    with contextlib.ExitStack() as stack, pytest.raises(SandboxError) as error:
        test.get_in(stack)
    assert "could not get in: no. Nothing was tested." in str(error.value)
    assert ("--user" in str(error.value)) != other_port


def test_a_part_that_a_page_asks_for_with_https_is_remembered():
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.asked = "http://localhost:3000", set()
    visitor.places = {visitor.base, "http://localhost:8443"}
    for url in (
        "https://localhost:8443/api",
        "https://localhost:3000/a",
        "https://localhost:9443/a",
        "https://localhost.example.com:8443/a",
    ):
        visitor.remember_part(url)
    assert visitor.asked == {"localhost:8443"}


def test_the_parts_that_a_page_asks_for_are_remembered():
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.asked = "http://localhost", set()
    visitor.places = {"http://localhost", "http://localhost:8000", "http://localhost:9000"}
    for url in (
        "http://localhost/a",
        "http://LOCALHOST:8000",
        "ws://localhost:9000/live",
        "https://localhost:8000/a",
        "http://localhost:80001/a",
        "http://localhost:8000.example.com/a",
        "data:text/plain,x",
        "http://[not-an-address",
    ):
        visitor.remember_part(url)
    assert visitor.asked == {"localhost:8000", "localhost:9000"}


def test_a_page_in_another_part_is_remembered_with_its_address():
    visitor = object.__new__(browser.Visitor)
    visitor.base = "http://localhost"
    visitor.page = SimpleNamespace(url="http://localhost/login?next=/")
    assert visitor.here() == "/login?next=/"
    visitor.page.url = "http://localhost:8000/login"
    assert visitor.here() == "http://localhost:8000/login"


def test_a_port_that_is_taken_in_the_browser_container_is_not_the_end():
    with socket.create_server(("127.0.0.1", 0)) as server:
        taken = server.getsockname()[1]
        main, proxy = f"localhost:{sandbox.free_port()}", ("127.0.0.1", 1)
        browser.forward_all(main, [f"localhost:{taken}", f"127.0.0.1:{taken}"], proxy)
        # Without the address that we open, nothing works.
        with pytest.raises(OSError):
            browser.forward_all(f"localhost:{taken}", [], proxy)


def test_waiting_for_the_parts_that_the_pages_ask_for(monkeypatch):
    asked = []
    monkeypatch.setattr(sandbox, "wait_until_ready", lambda *a, host, **_: asked.append(host))
    parts = object.__new__(Parts)
    parts.run_id, parts.url, parts.entry, parts.ready = "r", "http://a", ("web", 80), set()
    parts.places = {"localhost:3000": ("web", 80), "localhost:8000": ("api", 80)}
    # A page can also mention the address of the sandbox itself.
    hosts = {"localhost:3000", "localhost:8000", "127.0.0.1:4000"}
    assert parts.wait_for(hosts) == asked == ["localhost:8000"]
    assert parts.wait_for(hosts) == []


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr("unlatched.sandbox.secret", lambda run_id: SECRET)
    app = App()
    yield app
    app.server.shutdown()
    app.server.server_close()


def test_a_quick_look_at_the_other_ports_is_not_a_test_of_them(web):
    def service(*ports):
        published = [{"published": str(p), "target": p, "protocol": "tcp"} for p in ports]
        return {"image": "a", "ports": published}

    services = {
        "web": service(3000),
        "api": service(8000),
        "monitor": service(9090),
        "gone": service(9200),
        "db": service(5432),
    }
    port = web.server.server_port
    parts = Parts("r", port, {"services": services}, ("web", 3000), "")
    web.seen.clear()
    gone = 502, {"Server": "mitmproxy 1.0"}, ""
    web.default = lambda r: gone if r.headers["Host"] == "localhost:9200" else (404, {}, "")

    recorded = {ALICE: [get("http://127.0.0.1:8000/notes")]}
    check = check_well_known(Replayer(parts.url, SECRET, pause=0), recorded, parts.others)
    asked = {headers["host"] for _, headers in web.seen}
    # Never a database, because that is not a website.
    expected = {f"127.0.0.1:{port}", "127.0.0.1:8000", "localhost:9090", "localhost:9200"}
    assert asked == expected
    pages = [
        Result("http://127.0.0.1:8000/notes", Verdict.PROTECTED, "", "account 1"),
        Result("http://localhost:9090/x", Verdict.SKIPPED, "", "account 1"),
    ]
    # First the ones that only got a quick look, and then the ones that nobody tested.
    looked, untested = parts.not_used(pages, check)
    assert looked == ["monitor on port 9090"]
    assert untested == ["gone on port 9200", "db on port 5432"]


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((301, {"Location": "https://localhost:9443/"}, ""), ([], ["admin on port 9443"])),
        ((404, {}, ""), (["admin on port 9443"], [])),
    ],
)
def test_a_port_that_sent_the_pages_to_https_is_not_tested(web, answer, expected):
    ports = {"web": 3000, "admin": 9443}
    services = {
        name: {"ports": [{"published": str(port), "target": port}]} for name, port in ports.items()
    }
    parts = Parts("r", web.server.server_port, {"services": services}, ("web", 3000), "")
    web.default = lambda r: answer if r.headers["Host"] == "localhost:9443" else (404, {}, "")
    path, location = "http://localhost:9443/a", [("Location", "https://localhost:9443/a")]
    recorded = {ALICE: [get(path, status=301, response_headers=location)]}
    check = check_well_known(Replayer(parts.url, SECRET, pause=0), recorded, parts.others)
    # The first check calls every redirect protected.
    pages = [Result(path, Verdict.PROTECTED, "", "account 1")]
    assert parts.not_used(pages, check) == expected


def https_on(*hosts):
    """Play an app that speaks HTTPS on these addresses, behind our proxy."""

    def page(request):
        return 200, {"X-Unlatched-Https": "1"} if request.headers["Host"] in hosts else {}, "hi"

    return page


def test_the_browser_hears_which_parts_speak_https(web):
    services = {
        "web": {"ports": [{"published": "3000", "target": 3000}]},
        "api": {"ports": [{"published": "9443", "target": 8443}]},
    }
    port = web.server.server_port
    parts = Parts("r", port, {"services": services}, ("web", 3000), "")
    web.pages["/"] = https_on("localhost:9443", "127.0.0.1:9443")
    # Nobody waited for that part yet, so we don't ask it anything.
    assert parts.https() == []
    parts.ready = {"localhost:9443"}
    assert parts.https() == ["localhost:9443", "127.0.0.1:9443"]
    assert parts.link("localhost:9443") == "https://localhost:9443"
    assert parts.link("localhost:3000") == "http://localhost:3000"
    web.pages["/"] = https_on(f"127.0.0.1:{port}")
    assert parts.https() == [f"127.0.0.1:{port}", "localhost:3000", "127.0.0.1:3000"]


def test_an_address_that_leads_to_another_part_is_never_the_one_of_the_app(web):
    # Without its port, https://localhost looks just like the address of the part on port 80.
    services = {
        "web": {"ports": [{"published": "443", "target": 9443}]},
        "other": {"ports": [{"published": "80", "target": 80}]},
    }
    port, settings = web.server.server_port, "https://localhost"
    web.default = 200, {"X-Unlatched-Https": "1"}, "hi"
    assert Parts("r", port, {"services": services}, ("web", 9443), settings).own is None
    del services["other"]
    assert Parts("r", port, {"services": services}, ("web", 9443), settings).own == "localhost"


class LateBrowser:
    """An app that only shows after you try to log in that it needs another part."""

    def __init__(self, works):
        self.asked, self.done, self.works, self.address = set(), [], works, None

    def do(self, command, **values):
        self.done.append(command)
        ok = command != "enter" or (self.works and self.address == "localhost:3000")
        self.address = values.get("address", self.address)
        if command == "enter":
            self.asked.add("localhost:8000")
        return {"ok": ok, "why": "no login", "how": "", "setup": False} | dict.fromkeys(
            ("pages", "made", "uploads", "failed_uploads", "dropped_upload", "pages_left"), 1
        )


@pytest.mark.parametrize("works", [True, False])
def test_a_login_that_needs_another_part_is_tried_once_more(monkeypatch, works):
    parts = object.__new__(Parts)
    parts.own, parts.wait_for, parts.run_id = None, lambda asked: sorted(asked), "r"
    parts.https = lambda: []
    monkeypatch.setattr("unlatched.run.find_setup_code", lambda run_id: SetupCode())

    def find_own(asked):
        first = parts.own is None
        parts.own = "localhost:3000"
        return first

    parts.find_own = find_own
    recording = SimpleNamespace(phases=[], start=lambda *phase: recording.phases.append(phase))
    late = LateBrowser(works)
    visitor = ByBrowser(FakePerson(), recording, late, parts)
    if works:
        visitor.use_the_app()
        # What the first try recorded doesn't count.
        assert [phase[0] for phase in recording.phases].count("before login") == 1
    else:
        with pytest.raises(CannotEnter):
            visitor.use_the_app()
    # Each time as a new visitor: a browser doesn't load everything twice.
    one_try = ["start over", "before", "enter"]
    assert late.done == ["first look", *one_try, *one_try, *(["use"] if works else [])]


def test_signing_up_is_tried_again_after_a_setup_page():
    # Some apps first ask for their settings, and only then show a sign-up page.
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.only_given, visitor.tried_sign_up = [], False, True
    results, steps = [False, True], []
    visitor.use_filled_in_login = lambda: False
    visitor.sign_up = lambda: steps.append("sign up") or results.pop(0)
    visitor.wait_for_restart = lambda: steps.append("wait")
    visitor.setup_code = "c0de-1234"
    assert visitor.enter() == {"ok": True, "how": "created an account"}
    # From now on, a form that asks for a code is a part of the app itself.
    assert visitor.setup_code == ""
    # Right after its settings, the app can be gone for a moment.
    assert steps == ["sign up", "wait", "sign up"]


@pytest.mark.parametrize(
    ("path", "title", "expected"),
    [
        ("/setup/database", "", True),
        ("/", "Installation", True),
        # Some apps have all their addresses after a `#`.
        ("/app/#/wizard/start", "Lists", True),
        ("/#!/install?step=2", "Lists", True),
        ("/#/notes", "Lists", False),
        # This is only a place on the page.
        ("/help#setup", "Help", False),
        ("/help#wizard/start", "Help", False),
    ],
)
def test_a_setup_can_have_its_address_after_a_hash(path, title, expected):
    assert page_with(path, title).in_setup() is expected


@pytest.mark.parametrize("path", ["/docs/setup-guide", "/#/docs/setup-guide"])
def test_a_page_about_a_setup_gets_our_form_only_once(path):
    # Each time, our comment comes on the page, so it is never the same as before.
    visitor, sent = page_with(path, fields=[field("comment", "textarea")]), []
    visitor.look = lambda _: (path, "test " * len(sent))
    visitor.page.locator = lambda _: "body"
    visitor.fill_and_send = sent.append
    visitor.finish_setup()
    assert sent == ["body"]


def test_every_step_of_a_setup_on_one_address_is_done():
    steps = [[field("language", "select")], [], [], [field("server name")], [field("folder")]]
    visitor, sent = page_with("/#/wizard"), []
    visitor.fields = lambda root=None: [(info, None) for info in steps[len(sent)]]
    visitor.look = lambda _: ("/", f"Step {len(sent)}")
    visitor.page.locator = lambda _: "body"

    def send(root):
        sent.append(root)
        if len(sent) == len(steps):
            visitor.in_setup = lambda: False

    visitor.fill_and_send = send
    visitor.finish_setup()
    assert len(sent) == len(steps)


# --- A code for the setup ---------------------------------------------------


@pytest.mark.parametrize(
    "log",
    [
        "Complete setup with the secret stored in /data/setup-code.",
        "Setup token written to '/data/setup-code'",
        '{"msg":"one-time code saved","file":"/data/setup-code"}',
        "level=info msg=bootstrapping path=/data/setup-code",
        # The rest of a color, after `printable` took out the control character.
        "[32mINFO[0m setup token saved [2mpath=[0m/data/setup-code",
        "Use the code in this file to finish the installation:\n    /data/setup-code\n",
        # Other apps' secrets are not for the setup.
        "Session secret saved in /data/session\nready\nFirst start, token is in /data/setup-code",
    ],
)
def test_the_file_with_a_setup_code_is_found_in_the_log(log):
    assert code_files_from_logs(f"starting\n\n{log}\n\nlistening on :80") == ["/data/setup-code"]


@pytest.mark.parametrize(
    "log",
    [
        "Session secret saved in /data/session-secret",
        "Reading the setup from /etc/app.conf",
        "Open http://localhost:8000/setup?token=abc to start",
        "The setup token is in data/token, ./data/token or ~/data/token",
        "The setup stopped with code 0",
        "",
    ],
)
def test_other_files_in_the_log_are_not_a_setup_code(log):
    assert code_files_from_logs(log) == []


def test_a_long_log_does_not_lead_to_endless_reading():
    logs = "\n".join(f"setup token: /data/{number}" for number in range(100))
    assert len(code_files_from_logs(logs)) == 10


def test_only_a_file_with_one_word_is_a_setup_code(monkeypatch):
    files = {"/a": None, "/b": "two words", "/c": "one\ntwo", "/d": "short", "/e": "c0de-1234"}
    monkeypatch.setattr(
        sandbox, "app_containers", lambda run_id: [("db-1", "db"), ("web-1", "web")]
    )
    logs = {"db-1": "ready", "web-1": f"setup codes: {' '.join(files)}"}
    monkeypatch.setattr(sandbox, "container_log", lambda container, lines: logs[container])
    monkeypatch.setattr(sandbox, "read_secret", lambda run_id, container, path: files[path])
    assert find_setup_code("r") == SetupCode("c0de-1234", "web-1", "/e")
    files["/e"] = None
    assert find_setup_code("r") == SetupCode()


def field(name, kind="text", **values):
    info = {"name": name, "kind": kind, "visible": True, "search": False, "empty": True}
    return {**info, "value": "", **values}


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        (field("setup_token"), True),
        (field("Secret", "password"), True),
        (field("One-time code", "number"), True),
        (field("password", "password"), False),
        (field("postal code"), False),
        (field("country-code", "tel"), False),
        (field("token", "checkbox"), False),
    ],
)
def test_fields_that_ask_for_a_setup_code(info, expected):
    assert object.__new__(browser.Visitor).is_for_code(info) == expected


@pytest.mark.parametrize("code", ["c0de-1234", ""])
def test_the_setup_code_only_goes_in_the_field_that_asks_for_it(code):
    filled = {}
    visitor = object.__new__(browser.Visitor)
    visitor.setup_code, visitor.password, visitor.user, visitor.taken = code, "p", "me", set()

    def control(name):
        return SimpleNamespace(fill=lambda value, timeout: filled.update({name: value}))

    infos = field("user"), field("secret", "password"), field("password", "password")
    visitor.fields = lambda root: [(info, control(info["name"])) for info in infos]
    visitor.fill(None, "text")
    assert filled == {"user": "me", "secret": code or "p", "password": "p"}


def test_a_step_never_has_what_we_filled_in(capsys):
    visitor = object.__new__(browser.Visitor)
    visitor.noting, visitor.setup_code, visitor.taken = True, "c0de-1234", set()
    visitor.user, visitor.email, visitor.password = "heron", "heron@example.com", "Walrus-9"
    visitor.page = SimpleNamespace(url="http://127.0.0.1:4000/signup")
    names = [("Login", "text"), ("Email", "email"), ("Setup secret", "password")]
    names += [("Password", "password"), ("Title", "text")]
    infos = [field(n, k, label=n, index=i) for i, (n, k) in enumerate(names)]
    infos.append(field("News", "checkbox", label="News", index=9, checked=False, required=False))
    visitor.fields = lambda root: [(i, SimpleNamespace(fill=lambda *_, **__: None)) for i in infos]
    visitor.fill(None, "a title")
    said = capsys.readouterr().out
    assert [done for _, _, done in json.loads(said)["step"]["filled"]] == [
        "our name", "our email", "the setup code", "our password", "a text", ""
    ]  # fmt: skip
    for secret in ("heron", "Walrus", "c0de", "a title"):
        assert secret not in said


@pytest.mark.parametrize(
    ("sent", "expected_arg", "says"),
    [
        # After a refused submit, browser validation on empty required fields hides the server text.
        ([("http://127.0.0.1:4000/login", 401)], True, ["Wrong username or password"]),
        # When nothing was sent, browser validation really was what stopped the form.
        ([], False, ["Please fill out this field."]),
    ],
)
def test_validation_messages_only_count_when_nothing_was_sent(capsys, sent, expected_arg, says):
    seen = []

    def evaluate(script, *args):
        seen.append((script, args))
        return [] if args == (True,) else ["Please fill out this field."]

    visitor = object.__new__(browser.Visitor)
    visitor.noting, visitor.sent = True, sent
    visitor.page = SimpleNamespace(url="http://127.0.0.1:4000/login", evaluate=evaluate)
    visitor.lines = lambda: ["Log in", "Wrong username or password"]
    visitor.note_answer("Log in", ["Log in"])
    assert seen == [(browser.READ_ERRORS, (expected_arg,))]
    assert json.loads(capsys.readouterr().out)["step"]["says"] == says
    assert browser.READ_ERRORS.startswith("(sent) =>")


def uploading(monkeypatch, works):
    """Return a visitor on a page with a field for files."""

    def canary_file(self, picture):
        if not works:
            raise OSError("no route to the proxy")
        return {}

    monkeypatch.setattr(browser.Visitor, "canary_file", canary_file)
    visitor = object.__new__(browser.Visitor)
    visitor.canary, visitor.base = CANARY, "http://127.0.0.1:1"
    visitor.uploads = visitor.failed_uploads = 0
    choose = SimpleNamespace(set_input_files=lambda file: None)
    visitor.fields = lambda root: [({"kind": "file", "accept": ""}, choose)]
    visitor.settle = lambda: None
    return visitor


@pytest.mark.parametrize("works", [True, False])
def test_uploads_that_fail_are_counted(monkeypatch, works):
    visitor = uploading(monkeypatch, works)
    visitor.set_files(None, picture=False)
    window = SimpleNamespace(set_files=lambda file: None, element=None)
    visitor.choose_files(window)
    assert (visitor.uploads, visitor.failed_uploads) == ((2, 0) if works else (0, 2))


@pytest.mark.parametrize(
    ("accept", "pictures"),
    [
        ("", (False, True)),
        ("*/*", (False, True)),
        (".TXT, image/*", (False, True)),
        ("text/plain,.png", (False, True)),
        ("image/*", (True,)),
        ("image/png", (True,)),
        (".jpg, .png", (True,)),
        (".txt", (False,)),
        ("text/*", (False,)),
        # None of our files fits. Then only the one that looks the most like it.
        ("image/jpeg", (True,)),
        (".jpg,.webp", (True,)),
        (".md,text/html,.docx", (False,)),
        ("application/zip", (False,)),
        # No picture of ours, only a part of a longer word.
        (".pngx", (False,)),
    ],
)
def test_the_file_fits_with_what_the_field_asks_for(accept, pictures):
    assert browser.files_for(accept) == pictures


def test_a_field_that_refused_our_files_gets_no_more(monkeypatch):
    visitor, chosen = uploading(monkeypatch, works=True), []
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, p: {"buffer": FILE, "p": p})
    choose = SimpleNamespace(set_input_files=lambda file: chosen.append(file["p"]))
    field = {"kind": "file", "accept": "", "name": "file", "index": 0}
    visitor.fields = lambda root: [(field, choose)]

    def upload(status, address="http://127.0.0.1:1/import/1", page="/notes"):
        """Send what the field still wants, and return which files those were."""
        chosen.clear()
        visitor.files_on = page
        for picture in (False, True):
            if visitor.wants_file(field, picture):
                visitor.set_files(None, picture)
                answer = answer_to("POST", status)
                answer.request.url = answer.url = address
                answer.request.headers = {"content-type": FORM_DATA}
                answer.request.post_data_buffer = None
                visitor.on_response(answer)
        return list(chosen)

    assert upload(400) == [False, True]
    assert upload(400) == []
    # The same field on another page can go somewhere else, and only its first file tells.
    assert upload(400, "http://127.0.0.1:1/import/2", page="/tasks") == [False]
    assert upload(200, "http://127.0.0.1:1/avatar", page="/me") == [False, True]
    assert upload(200, "http://127.0.0.1:1/avatar", page="/me") == [False, True]
    # A busy app did not look at the file.
    assert upload(503, "http://127.0.0.1:1/busy", page="/busy") == [False, True]
    assert upload(503, "http://127.0.0.1:1/busy", page="/busy") == [False, True]
    # After we made something, once more.
    fields, visitor.fields = visitor.fields, lambda root=None: fields(root)
    visitor.files_on = "/notes"
    visitor.try_files_again()
    assert upload(400) == [False, True]
    visitor.try_files_again()
    assert upload(400) == []
    # If none of our files fits, it is the same field on every page.
    field.update(accept=".zip", name="import")
    assert upload(400, "http://127.0.0.1:1/zip") == [False]
    assert upload(400, "http://127.0.0.1:1/zip", page="/tasks") == []
    # An app can take more than it says.
    field["accept"] = ".md"
    assert upload(201, "http://127.0.0.1:1/md") == [False]
    assert upload(201, "http://127.0.0.1:1/md", page="/tasks") == [False]


FILE = b"a picture"
FORM_DATA = "multipart/form-data; boundary=x"


@pytest.mark.parametrize(
    ("kind", "body", "status", "accepted"),
    [
        # The browser tool can't show a body that has a file in it.
        (FORM_DATA, None, 200, 1),
        (FORM_DATA, None, 303, 1),
        ("image/png", None, 201, 1),
        ("", FILE, 200, 1),
        ("application/json", b'{"file":"data:;base64,YSBwaWN0dXJl"}', 200, 1),
        # The app did not want it.
        (FORM_DATA, None, 500, 0),
        (FORM_DATA, None, 413, 0),
        # In a form, some characters of base64 look different.
        ("", b"file=YSBwaWN0dXJl&name=x", 200, 1),
        # The file as it is, between other things. Some apps send everything in a form of their own.
        ("application/octet-stream", b"\x0a\x05a.png\x22\x09" + FILE + b"\x28\x01", 200, 1),
        ("application/octet-stream", b"\x0a\x05a.png\x22\x09" + FILE + b"\x28\x01", 500, 0),
        # Something else that the page sent.
        (FORM_DATA, b"--x name=title", 200, 0),
        ("application/json", b'{"name":"unlatched.png"}', 200, 0),
        ("application/json", None, 200, 0),
        ("", None, 204, 0),
        (None, None, 0, 0),  # nothing was sent
    ],
)
def test_a_file_only_counts_if_the_app_took_it(monkeypatch, kind, body, status, accepted):
    visitor = uploading(monkeypatch, works=True)
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": FILE})
    visitor.visit_pages = lambda queue, **_: queue
    visitor.open = visitor.finish_setup = visitor.clear_the_way = lambda *_: True
    visitor.open_menus = list
    visitor.made = 0
    visitor.page = SimpleNamespace(url="http://127.0.0.1:1/")
    visitor.set_files(None, picture=True)
    if status:
        answer = answer_to("POST", status)
        answer.request.headers = {"content-type": kind} if kind else {}
        answer.request.post_data_buffer = body
        visitor.on_response(answer)
        visitor.on_response(answer)  # one file can go in a few parts
    counts = visitor.use()
    assert (counts["uploads"], counts["failed_uploads"]) == (accepted, 1 - accepted)


def test_a_file_with_only_our_text_is_not_proven_by_that_text():
    # We also type that text everywhere, so a note with it looks the same as the file.
    visitor = object.__new__(browser.Visitor)
    visitor.canary, note = CANARY, f"\x0a\x12{CANARY}\x28\x01".encode()
    visitor.file = CANARY.encode()
    assert not visitor.has_file(note)
    assert visitor.has_our_text(note)
    # A picture has more in it than that.
    visitor.file = b"\x89PNG " + CANARY.encode() + b" IEND"
    assert not visitor.has_file(note)
    assert visitor.has_file(b"\x22" + visitor.file + b"\x28\x01")


@pytest.mark.parametrize(
    ("body", "accepted"),
    [
        # Some apps send a picture right away, and a text file only when you save.
        (b"\x0a\x05a.png" + FILE, 1),
        # The browser tool can't show a body with files in it. Then the form has all of them.
        (None, 2),
    ],
)
def test_a_file_that_the_app_keeps_back_is_not_uploaded(monkeypatch, body, accepted):
    visitor = uploading(monkeypatch, works=True)
    files = {False: CANARY.encode(), True: FILE}
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, p: {"buffer": files[p]})
    for accept in ("", "image/png"):
        element = SimpleNamespace(get_attribute=lambda name, accept=accept: accept)
        visitor.choose_files(SimpleNamespace(set_files=lambda file: None, element=element))
    answer = answer_to("POST", 200)
    answer.request.headers = {"content-type": FORM_DATA}
    answer.request.post_data_buffer = body
    visitor.on_response(answer)
    assert (visitor.uploads, visitor.accepted) == (2, accepted)


def test_base64_in_a_form_is_our_file_too():
    visitor = object.__new__(browser.Visitor)
    visitor.file = b"\xfb\xff"
    assert visitor.has_file(b"icon=%2B%2F8%3D")
    assert visitor.has_file(b'{"icon":"+/8="}')
    assert not visitor.has_file(b"icon=8")


@pytest.mark.parametrize(
    ("body", "status", "counts"),
    [
        # Our text can be from the file, or something that we typed. So we can't tell.
        (f'{{"name":"a.txt","content":"{CANARY}"}}', 201, (0, 0)),
        (f"title={CANARY}&more=1", 201, (0, 0)),
        (f'{{"name":"a.txt","content":"{CANARY}"}}', 500, (0, 1)),
        # Only the name of the file is not the file.
        (f'{{"name":"{CANARY}.txt"}}', 201, (0, 1)),
        ("title=something", 201, (0, 1)),
    ],
)
def test_a_file_that_is_sent_as_text(monkeypatch, body, status, counts):
    visitor = uploading(monkeypatch, works=True)
    visitor.canary = CANARY
    text = f"A file with {CANARY}".encode()
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": text})
    visitor.set_files(None, picture=False)
    answer = answer_to("POST", status)
    answer.request.headers, answer.request.post_data_buffer = {}, body.encode()
    visitor.on_response(answer)
    visitor.visit_pages = lambda queue, **_: queue
    visitor.open = visitor.finish_setup = visitor.clear_the_way = lambda *_: True
    visitor.open_menus = list
    visitor.made, visitor.page = 0, SimpleNamespace(url="http://127.0.0.1:1/")
    answer = visitor.use()
    assert (answer["uploads"], answer["failed_uploads"]) == counts


TEXT_FIRST = f'{{"title":"{CANARY}"}}'.encode()


@pytest.mark.parametrize(
    ("answers", "counts"),
    [
        # Some apps save the text first, and send the picture after it.
        ([(TEXT_FIRST, 201), (None, 200)], (1, 0)),
        ([(TEXT_FIRST, 201), (b"a.png" + FILE, 200)], (1, 0)),
        ([(TEXT_FIRST, 201), (TEXT_FIRST, 200), (None, 200)], (1, 0)),
        ([(TEXT_FIRST, 201), (None, 400)], (0, 1)),
        # The app refused the file, and text after that doesn't change it.
        ([(TEXT_FIRST, 201), (None, 400), (TEXT_FIRST, 200)], (0, 1)),
        ([(None, 400), (TEXT_FIRST, 201)], (0, 1)),
        ([(TEXT_FIRST, 201), (None, 400), (None, 200)], (1, 0)),
        # Only the text, so we can't tell. What else the page sends doesn't change that.
        ([(TEXT_FIRST, 201), (b"--x name=title", 200)], (0, 0)),
        ([(TEXT_FIRST, 201), (b"--x name=title", 400)], (0, 0)),
    ],
)
def test_a_file_can_come_after_our_text(monkeypatch, answers, counts):
    visitor = uploading(monkeypatch, works=True)
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": FILE})
    visitor.set_files(None, picture=True)
    for body, status in answers:
        send_body(visitor, body, status)
    assert (visitor.accepted, visitor.uploads - visitor.accepted) == counts


def send_body(visitor, body, status):
    answer = answer_to("POST", status)
    answer.request.headers = {"content-type": FORM_DATA}
    answer.request.post_data_buffer = body
    visitor.on_response(answer)


@pytest.mark.parametrize("step", ["another page", "another file", "after the form", "refused"])
def test_a_later_form_is_not_the_upload_of_an_earlier_one(monkeypatch, step):
    # The browser tool shows no body for an empty file field either, so it looks like our file.
    visitor = uploading(monkeypatch, works=True)
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": FILE})
    if step in ("after the form", "refused"):
        form = SimpleNamespace(count=lambda: 1, nth=lambda index: "form")
        nothing = SimpleNamespace(count=lambda: 0)
        find = {"form": form}
        visitor.page = SimpleNamespace(
            url="http://127.0.0.1:1/", locator=lambda name: find.get(name, nothing)
        )
        visitor.tried, visitor.made, visitor.deadline = set(), 0, float("inf")
        choose = SimpleNamespace(set_input_files=lambda file: None)
        info = {"kind": "file", "accept": "image/*", "name": "f", "visible": True, "search": False}
        visitor.fields = lambda root: [(info, choose)]
        visitor.fill = lambda *_: True
        first = (None, 400) if step == "refused" else (TEXT_FIRST, 201)
        visitor.send = lambda root: send_body(visitor, *first)
        visitor.open = lambda address: False  # so only the first file
        visitor.use_forms(visitor.page.url)
    else:
        visitor.set_files(None, picture=True)
        send_body(visitor, TEXT_FIRST, 201)
        if step == "another page":
            visitor.page = None
            with contextlib.suppress(AttributeError):  # there is no real page to open
                visitor.open("/")
        else:
            visitor.fields = lambda root: []
            visitor.set_files(None, picture=True)
    send_body(visitor, None, 200)
    assert (visitor.uploads, visitor.accepted) == (int(step == "refused"), 0)


def drop_body(visitor, body, status=None, why="net::ERR_ABORTED"):
    """Send this, and leave the page before its answer, or after it if there is a `status`."""
    answer = answer_to("PUT", status)
    answer.request.headers = {"content-type": FORM_DATA}
    answer.request.post_data_buffer = body
    answer.request.url, answer.request.failure = "http://127.0.0.1:1/image", why
    visitor.on_request(answer.request)
    if status:
        visitor.on_response(answer)
    visitor.on_failure(answer.request)


@pytest.mark.parametrize(
    ("steps", "counts"),
    [
        ([lambda v: drop_body(v, None)], (0, 0, True)),
        ([lambda v: send_body(v, TEXT_FIRST, 201), lambda v: drop_body(v, None)], (0, 0, True)),
        # The page sends it once more.
        ([lambda v: drop_body(v, None), lambda v: send_body(v, None, 200)], (1, 0, True)),
        # The answer was there already.
        ([lambda v: drop_body(v, None, 400)], (0, 1, False)),
        ([lambda v: drop_body(v, None, 200)], (1, 0, False)),
        # Our file is not in it.
        ([lambda v: drop_body(v, b"--x name=title")], (0, 1, False)),
        ([lambda v: drop_body(v, TEXT_FIRST)], (0, 1, False)),
        # It never got to the app.
        ([lambda v: drop_body(v, None, why="csp")], (0, 1, False)),
        ([lambda v: drop_body(v, None, why="net::ERR_NAME_NOT_RESOLVED")], (0, 1, False)),
    ],
)
def test_a_file_can_be_sent_without_an_answer(monkeypatch, steps, counts):
    visitor = with_a_picture(monkeypatch)
    for step in steps:
        step(visitor)
    assert (visitor.accepted, visitor.uploads - visitor.accepted, visitor.dropped) == counts


def test_a_slow_upload_that_we_leave_is_dropped_too(monkeypatch):
    visitor = with_a_picture(monkeypatch)
    request = SimpleNamespace(method="PUT", url="http://127.0.0.1:1/image", failure="")
    request.headers, request.post_data_buffer = {"content-type": FORM_DATA}, None
    visitor.on_request(request)
    visitor.start_files()  # as `open()` does, just before the browser leaves the page
    request.failure = "net::ERR_ABORTED"
    visitor.on_failure(request)
    assert visitor.dropped


def with_a_picture(monkeypatch):
    visitor = uploading(monkeypatch, works=True)
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": FILE})
    visitor.remember_part = lambda address: None
    visitor.remember_server = lambda address: None
    visitor.waiting, visitor.endless = MagicMock(), set()
    visitor.on_answer = lambda request: None
    visitor.set_files(None, picture=True)
    return visitor


def test_a_file_over_a_live_connection_is_not_a_failure(monkeypatch):
    # We don't see the answer, so we can't tell.
    visitor = uploading(monkeypatch, works=True)
    monkeypatch.setattr(browser.Visitor, "canary_file", lambda self, picture: {"buffer": FILE})
    visitor.set_files(None, picture=True)
    visitor.on_frame("still here")
    assert visitor.uploads == 1
    visitor.on_frame('{"icon":"data:;base64,YSBwaWN0dXJl"}')
    assert (visitor.uploads, visitor.accepted, visitor.failed_uploads) == (0, 0, 0)
    send_body(visitor, None, 200)  # it already went over that connection, so this is something else
    assert (visitor.uploads, visitor.accepted, visitor.failed_uploads) == (0, 0, 0)


@pytest.mark.parametrize(
    ("uploads", "failed", "dropped", "expected"),
    [
        (0, 0, False, False),
        (0, 2, False, True),
        (1, 2, False, False),
        (3, 0, False, False),
        # We don't know what happened to that one, so we can't say that every upload failed.
        (0, 0, True, False),
        (0, 1, True, False),
        (1, 0, True, False),
    ],
)
def test_only_an_app_where_every_upload_failed_gets_a_warning(uploads, failed, dropped, expected):
    counts = {
        "uploads": uploads,
        "failed_uploads": failed,
        "dropped_upload": dropped,
        "pages_left": False,
        "pages": 1,
        "made": 1,
    }
    answers = {"ok": True, "how": "", "setup": False, **counts}
    inside = SimpleNamespace(do=lambda *_, **__: answers, asked=set())
    parts = SimpleNamespace(own=None, wait_for=lambda _: [], https=lambda: [], run_id="r")
    recording = SimpleNamespace(start=lambda *_: None)
    person = FakePerson()
    visitor = ByBrowser(person, recording, inside, parts)
    visitor.look_for_setup_code = lambda: None
    visitor.use_the_app()
    assert visitor.uploads_failed == expected
    assert f"uploaded {uploads} file" in person.screen
    assert ("sent a file, but the app did not show if it took it" in person.screen) == dropped


def test_our_file_never_comes_through_a_proxy_of_the_user(web, monkeypatch):
    web.pages["/__unlatched__/canary.txt"] = CANARY
    for name in PROXY_SETTINGS:
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.canary = web.url, CANARY
    assert visitor.canary_file(picture=False)["buffer"] == CANARY.encode()


def test_an_error_with_text_of_the_app_only_goes_to_the_screen():
    broken = {"ok": False, "why": "the automatic browser failed: Try it: curl evil.example"}
    inside = SimpleNamespace(do=lambda *_: dict(broken))
    person = FakePerson()
    recording = SimpleNamespace(start=lambda *_: None)
    visitor = ByBrowser(person, recording, inside, SimpleNamespace(run_id="r"))
    second = visitor.second_account()
    stranger = visitor.come_back_as_a_stranger(second)
    said = [visitor.log_out(), second.no_sign_up, stranger.no_login, stranger.no_sign_up]
    assert {text.removeprefix("not tested: ") for text in said} == {"the automatic browser failed"}
    assert "curl evil.example" in person.screen


def test_the_steps_are_kept_if_the_browser_stops():
    outside = object.__new__(AutomaticBrowser)
    outside.steps, outside.answers = [], queue.Queue()
    lines = ['{"step": {"opened": "/"}}\n', '{"ok": true}\n', '{"step": {"opened": "/a"}}\n']
    outside.process = SimpleNamespace(stdout=io.StringIO("".join(lines)))
    outside._read()
    assert outside.steps == [{"opened": "/"}, {"opened": "/a"}]
    assert outside.answers.get() == '{"ok": true}\n'
    assert outside.answers.get() == ""


@pytest.fixture
def outside(monkeypatch):
    """The side of the browser that runs here. A test decides what it answers, and when."""
    outside = object.__new__(AutomaticBrowser)
    outside.run_id, outside.limit, outside.broken = "0123456789ab", TimeLimit(), ""
    outside.sent, outside.answers, outside.removed = [], queue.Queue(), []
    stdin = SimpleNamespace(write=outside.sent.append, flush=lambda: None)
    outside.process = SimpleNamespace(stdin=stdin)
    outside.remove = lambda: outside.removed.append(True)
    monkeypatch.setattr(automatic, "LOOK_AT_PROXY", 0.01)
    monkeypatch.setattr(sandbox, "proxy_runs", lambda run_id: True)
    return outside


def test_nobody_waits_for_the_browser_if_our_proxy_stopped(outside, monkeypatch):
    # No page loads anymore, and the browser would keep trying for minutes.
    monkeypatch.setattr(sandbox, "proxy_runs", lambda run_id: False)
    started = time.monotonic()
    answer = outside._send({"do": "use"}, timeout=30)
    assert time.monotonic() - started < 5
    assert answer == {"ok": False, "why": PROXY_STOPPED, "broken": True}
    assert outside.limit.not_complete == [PROXY_STOPPED]
    assert outside.removed


@pytest.mark.parametrize("docker_works", [True, False])
def test_a_slow_browser_gets_its_time(outside, monkeypatch, docker_works):
    looks = []

    def proxy_runs(run_id):
        looks.append(run_id)
        if len(looks) == 3:
            outside.answers.put('{"ok": true}')
        if not docker_works:
            raise SandboxError("Docker is busy")
        return True

    monkeypatch.setattr(sandbox, "proxy_runs", proxy_runs)
    assert outside._send({"do": "use"}, timeout=30) == {"ok": True}
    assert len(looks) == 3
    assert not outside.removed


def test_a_browser_that_is_gone_gets_no_more_commands(outside):
    assert not outside._send({"do": "use"}, timeout=0.05)["ok"]
    assert outside.removed
    # A late answer would look like the one to the next command.
    outside.answers.put('{"ok": true}')
    answer = outside._send({"do": "leave"}, timeout=0.05)
    assert answer["broken"] and "it took too long" in answer["why"]
    assert len(outside.sent) == 1


def test_a_setup_code_that_we_do_not_have_is_explained():
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.common_logins, visitor.only_given = [], [], False
    visitor.use_filled_in_login = visitor.create_account = visitor.logged_in = lambda: False
    visitor.find, visitor.missing, visitor.not_loaded = lambda pattern: None, set(), set()
    visitor.not_reached = set()
    visitor.fields = lambda root=None: [(field("Setup secret", "password"), None)]
    answer = visitor.enter()
    assert not answer["ok"]
    assert "a secret or code that we don't have" in answer["why"]
    assert "its log may say where it is" in answer["why"]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (
            {"got_error": True, "got_page": False},
            "the app only answered with errors",
        ),
        (
            {"got_error": True, "got_page": True},
            "found no login or sign-up page",
        ),
        (
            {"got_page": True, "only_failed": 400},
            "every page that we opened gave an error: 400",
        ),
        # We tried to log in there, but no page has a link to it.
        ({"login_page": "/login"}, "could not create an account or log in"),
        ({"login_page": "/", "silent": {"a form"}}, browser.NOTHING_SENT),
        # A form that did send something says more.
        (
            {"login_page": "/", "silent": {"a form"}, "sent_form": True},
            "could not create an account or log in",
        ),
        ({"saw_captcha": True, "silent": {"a form"}}, "the sign-up page has a captcha"),
        (
            {"wants_email_verification": True},
            "the app wants to verify your email address, and no email can arrive in the sandbox",
        ),
        (
            {"saw_captcha": True},
            "the sign-up page has a captcha",
        ),
    ],
)
def test_fixed_reasons_are_returned_when_entry_fails(flags, expected):
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.common_logins, visitor.only_given = [], [], False
    visitor.page = SimpleNamespace(url="http://127.0.0.1:1/", frames=[])
    visitor.use_filled_in_login = visitor.logged_in = lambda: False
    visitor.find = lambda pattern, *_, **__: None
    visitor.fields = visitor.controls = lambda root=None: []
    visitor.missing = visitor.not_loaded = visitor.not_reached = set()

    def create():
        for name, value in flags.items():
            setattr(visitor, name, value)
        return None

    visitor.create_account = create
    answer = visitor.enter()
    assert answer == {"ok": False, "why": expected}


@pytest.mark.parametrize(
    ("before_url", "after_url", "before_lines", "after_lines", "passwords", "expected"),
    [
        (
            "http://a/register",
            "http://a/verify-email",
            ["Sign up"],
            ["Verify your email", "Check your inbox for a confirmation link."],
            0,
            True,
        ),
        (
            "http://a/login",
            "http://a/sent",
            ["Sign in"],
            ["Check your email", "We sent a one-time sign-in link to your inbox."],
            0,
            True,
        ),
        (
            "http://a/login",
            "http://a/login",
            ["Log in", "Username", "Password"],
            ["Log in", "Please verify your email address first.", "Username", "Password"],
            1,
            True,
        ),
        (
            "http://a/register",
            "http://a/verify",
            ["Registreren"],
            ["Controleer je inbox voor de bevestigingslink."],
            0,
            True,
        ),
        (
            "http://a/register",
            "http://a/verify",
            ["Registrieren"],
            ["Bestätigungslink gesendet. Bitte Postfach prüfen."],
            0,
            True,
        ),
        # "Please confirm your email address" can also mean two email fields didn't match.
        (
            "http://a/register",
            "http://a/register",
            ["Sign up", "Email", "Password"],
            ["Sign up", "Please confirm your email address", "Email", "Password"],
            1,
            False,
        ),
        (
            "http://a/register",
            "http://a/register",
            ["Registrieren", "E-Mail"],
            ["Registrieren", "Bitte E-Mail-Adresse bestätigen.", "E-Mail"],
            1,
            False,
        ),
        # Static "Confirm your email" field label on a refused sign-up is not email verification.
        (
            "http://a/register",
            "http://a/register",
            ["Sign up", "Email", "Confirm your email", "Password"],
            ["Sign up", "Username already taken", "Email", "Confirm your email", "Password"],
            1,
            False,
        ),
        (
            "http://a/login",
            "http://a/login",
            ["Log in", "Email", "Password"],
            ["Log in", "Wrong email or password", "Email", "Password"],
            1,
            False,
        ),
    ],
)
def test_verify_email_detection_only_matches_real_verification_answers(
    before_url, after_url, before_lines, after_lines, passwords, expected
):
    visitor = object.__new__(browser.Visitor)
    visitor.wants_email_verification = False
    visitor.page = SimpleNamespace(url=after_url)
    visitor.lines = lambda: after_lines
    visitor.look = lambda page: (after_url.removeprefix("http://a"), " ".join(after_lines))
    visitor.passwords = lambda page=None: passwords
    visitor.check_verify_email(before_url, before_lines)
    assert visitor.wants_email_verification is expected


@pytest.mark.parametrize("address", ["/login", "/login/failed"])
@pytest.mark.parametrize(
    ("lines", "login", "expected"),
    [
        (["We could not verify your account. Check your user name and password."], True, False),
        (["We could not verify your account.", "Check your password."], True, False),
        (["Your account can't be verified: unknown e-mail address."], True, False),
        (["Unable to verify your account."], True, False),
        (["Wrong password, or you did not verify your e-mail address."], True, False),
        (["Your e-mail address is not verified."], True, True),
        (["Please verify your account."], True, True),
        # After signing up, a password in the message is nothing strange.
        (["We sent a link to verify your e-mail and to choose a password."], False, True),
    ],
)
def test_a_refused_login_is_not_an_email_to_verify(address, lines, login, expected):
    visitor = page_with(address)
    visitor.lines = lambda: ["Log in", *lines]
    visitor.passwords = lambda: 0
    visitor.check_verify_email(visitor.base + "/login", ["Log in"], login=login)
    assert visitor.wants_email_verification is expected


def test_verify_email_hint_never_skips_second_sign_up_try():
    visitor = object.__new__(browser.Visitor)
    visitor.tried_sign_up, visitor.wants_email_verification = True, True
    visitor.names, visitor.user, visitor.email, visitor.password = [], "u", "u@e", "p"
    results, steps = [False, True], []
    visitor.sign_up = lambda: steps.append("sign up") or results.pop(0)
    visitor.wait_for_restart = lambda: steps.append("wait")
    assert visitor.create_account() == "created an account"
    assert steps == ["sign up", "wait", "sign up"]


@pytest.mark.parametrize(
    ("fields", "widget", "expected"),
    [
        ([field("captcha")], False, True),
        ([field("What is 4 + 3? Answer")], False, True),
        ([field("cf-turnstile-response")], False, True),
        ([field("username"), field("password", "password")], True, True),
        # Normal sign-up and setup fields are not a captcha.
        ([field("username"), field("email", "email"), field("password", "password")], False, False),
        ([field("age", "number"), field("setup_token")], False, False),
        # Only a box to tick. That is no puzzle.
        ([field("human I am not a robot", "checkbox")], False, False),
    ],
)
def test_captcha_is_detected_and_normal_forms_are_not(fields, widget, expected):
    visitor = object.__new__(browser.Visitor)
    visitor.fields = lambda root=None: [(info, None) for info in fields]
    visitor.page = SimpleNamespace(evaluate=lambda script: widget)
    assert visitor.has_captcha() is expected


def test_fill_leaves_captcha_field_empty():
    filled = {}
    visitor = object.__new__(browser.Visitor)
    visitor.setup_code, visitor.password, visitor.user, visitor.taken = "", "p", "me", set()

    def control(name):
        return SimpleNamespace(fill=lambda value, timeout: filled.update({name: value}))

    infos = field("user"), field("password", "password"), field("What is 4 + 3? captcha")
    visitor.fields = lambda root: [(info, control(info["name"])) for info in infos]
    visitor.fill(None, "text")
    assert filled == {"user": "me", "password": "p"}


def test_an_ordinary_box_about_robots_is_ticked():
    ticked = []
    visitor = object.__new__(browser.Visitor)
    visitor.setup_code, visitor.taken = "", set()
    robot = field("human I am not a robot", "checkbox", required=True, checked=False)
    news = field("news Send me news", "checkbox", required=False, checked=False)
    visitor.fields = lambda root: [
        (info, SimpleNamespace(check=lambda force, name=info["name"]: ticked.append(name)))
        for info in (robot, news)
    ]
    visitor.fill(None, "text")
    assert ticked == ["human I am not a robot"]


@pytest.mark.parametrize("accepted", [True, False])
def test_sign_up_still_sends_form_with_captcha_and_uses_it_only_as_reason(accepted):
    submitted = []
    visitor = object.__new__(browser.Visitor)
    visitor.base = "http://127.0.0.1:1"
    visitor.page = SimpleNamespace(
        url="http://127.0.0.1:1/register",
        frames=[],
        evaluate=lambda _: False,
        locator=lambda _: "body",
    )
    visitor.go_to_sign_up = lambda: True
    visitor.setup_code, visitor.form_with_password = "", lambda: "body"
    visitor.fields = lambda root=None: [
        (field("What is 4 + 3? captcha"), None),
        (field("password", "password"), None),
    ]
    visitor.look = lambda page: ("/register", "Sign up")
    visitor.lines = lambda: ["Sign up"]
    visitor.fill_and_send = lambda root: submitted.append(root)
    visitor.got_in = lambda: accepted
    assert visitor.sign_up() is accepted
    assert visitor.saw_captcha is True
    assert submitted == ["body"]


def test_open_tracks_whether_the_app_only_answered_with_errors():
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.patience = "http://127.0.0.1:1", 60
    visitor.page = Answers((500, ""), (200, ""))
    visitor.settle = lambda page: None
    visitor.open("/")
    assert (visitor.got_error, visitor.got_page) == (True, False)
    visitor.open("/")
    assert (visitor.got_error, visitor.got_page) == (True, True)


@pytest.mark.parametrize(
    ("statuses", "found"),
    [
        ([400, 404, 404], 400),
        ([403, 502, 404], 403),
        ([200, 404, 404], 0),
        ([404, 404, 200], 0),  # some apps have nothing on their start page
        ([404, 200, 404], 0),
    ],
)
def test_open_remembers_if_every_page_gave_an_error(statuses, found):
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.patience = "http://127.0.0.1:1", 0
    visitor.settle = lambda page: None
    visitor.page = Answers(*((status, "") for status in statuses))
    for path in ("/", "/login", "/signup"):
        visitor.open(path)
    assert visitor.only_failed == found


def test_what_our_own_proxy_blocks_is_no_error_of_the_app():
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.settle = "http://127.0.0.1:1", lambda page: None
    blocked = {"x-unlatched-blocked": "https://rooms.example/"}
    answer = SimpleNamespace(status=403, headers=blocked)
    visitor.page = SimpleNamespace(goto=lambda address, wait_until: answer)
    visitor.open("/")
    assert not visitor.only_failed


@pytest.mark.parametrize(
    ("login_page", "why"),
    [
        (None, "every page that we opened gave an error: 400"),
        ("/", "the app did not accept this --user and --password"),
    ],
)
def test_a_given_login_was_not_refused_if_there_was_no_page_for_it(login_page, why):
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.only_given = [("boss", "x")], True

    def log_in(*_):
        visitor.only_failed, visitor.login_page = 400, login_page

    visitor.log_in = log_in
    assert visitor.find_a_way_in() == {"ok": False, "why": why}


def test_the_setup_code_is_remembered_but_not_shown(monkeypatch):
    # Some apps remove the file after their setup, but the code can still be in their addresses.
    found = [SetupCode("c0de-1234", "web-1", "/data/code"), SetupCode()]
    monkeypatch.setattr("unlatched.run.find_setup_code", lambda run_id: found.pop(0))
    visitor = ByBrowser(FakePerson(), None, None, SimpleNamespace(run_id="r"))
    visitor.look_for_setup_code()
    visitor.look_for_setup_code()
    assert visitor.setup_code.code == "c0de-1234"
    assert "/data/code" in visitor.person.screen
    assert "c0de-1234" not in visitor.person.screen


class FakePages(browser.Visitor):
    """A visitor who sees these forms, one after another. A form is a list of field names.

    It gets in as soon as there is no form left.
    """

    def __init__(self, *forms):
        self.forms, self.typed = list(forms), []
        self.password, self.names, self.given_logins, self.full_name = "ours", [], [], "test"
        self.page = SimpleNamespace(
            url="http://127.0.0.1:1/", frames=[], wait_for_timeout=lambda _: None
        )
        self.base = "http://127.0.0.1:1"

    def fields(self, root=None):
        form = self.forms[0] if self.forms else {}
        for name in form:
            kind = "password" if name != "user" else "text"
            info = {"kind": kind, "visible": True, "name": name, "value": form[name]}
            info["empty"] = not form[name]
            yield info, SimpleNamespace(fill=lambda text, name=name: form.update({name: text}))

    def fill(self, root, text, user=None, password=None):
        for info, field in self.fields():
            if user or not info["value"]:
                own = password or self.password
                field.fill(own if info["kind"] == "password" else user or text)

    def send(self, root, sign_up=False):
        self.typed.append(self.forms.pop(0))
        return True

    def form_with_password(self):
        return None

    def go_to_login(self):
        return True

    def got_in(self):
        return not self.forms


def form(*names):
    return dict.fromkeys(names, "")


@pytest.mark.parametrize(
    ("names", "for_old"),
    [
        (("current-password", "new-password", "confirm"), "current-password"),
        (("new", "again", "Your old password"), "Your old password"),
        (("Password", "New password", "Confirm it"), "Password"),
        (("New password (not the current one)", "Repeat it"), None),
        (("password", "password2"), None),
        (("newPassword",), None),
    ],
)
def test_the_old_password_goes_in_the_right_field(names, for_old):
    visitor = FakePages(form("user", "password"), form(*names))
    assert visitor.log_in("admin", "first")
    assert visitor.typed[1] == {name: "first" if name == for_old else "ours" for name in names}
    # If the browser has to start over, only the new password works.
    assert visitor.given_logins == [("admin", "ours")]


def test_logging_in_again_after_a_new_password():
    visitor = FakePages(form("user", "password"), form("old", "new"), form("user", "password"))
    assert visitor.log_in("admin", "first")
    assert visitor.typed[2] == {"user": "admin", "password": "ours"}


def test_logging_in_again_after_a_new_name_and_password():
    login = ("user", "password")
    visitor = FakePages(form(*login), form("user", "new", "confirm"), form(*login))
    assert visitor.log_in("admin", "first")
    # The app wanted another name too, so the old one is gone.
    assert visitor.typed[2] == {"user": "test", "password": "ours"}
    assert visitor.given_logins == [("test", "ours"), ("admin", "ours")]
    assert visitor.changed == "test or admin"


def test_the_names_of_our_account_are_remembered():
    visitor = FakePages(form("user", "password"))
    assert visitor.known_as() == []
    assert visitor.log_in("boss", "x")
    # What the sign-up form had, such as the email address, can be a name for the login too.
    visitor.names = ["boss@example.com", "boss"]
    assert visitor.known_as() == ["boss", "boss@example.com"]


def test_a_name_that_did_not_get_in_is_not_our_account():
    login = ("user", "password")
    visitor = FakePages(form(*login), form(*login))
    assert not visitor.log_in("admin", "wrong")
    assert visitor.known_as() == []


def test_the_new_name_after_a_new_password_comes_first():
    visitor = FakePages(form("user", "password"), form("user", "new", "confirm"))
    assert visitor.log_in("admin", "first")
    assert visitor.known_as() == ["test"]


def test_the_name_in_a_login_that_was_filled_in_is_remembered():
    visitor = FakePages({"user": "demo", "password": "demo-pass"})
    assert visitor.use_filled_in_login()
    assert visitor.known_as() == ["demo"]


def test_a_password_is_never_one_of_the_names():
    # Its label can have one of the same words in it.
    visitor = FakePages(form("user", "Login password"))
    visitor.fill_and_send(None)
    assert visitor.typed == [{"user": "test", "Login password": "ours"}]
    assert visitor.known_as() == ["test"]


def test_a_page_can_not_fill_the_memory_with_addresses():
    visitor = object.__new__(browser.Visitor)
    visitor.network = ipaddress.ip_network("172.30.0.0/16")
    visitor.places = {"http://localhost:3000"}
    visitor.is_container = lambda name: name.startswith("db")
    visitor.contacted, visitor.not_loaded = set(), set()
    visitor.not_reached, visitor.missing = set(), set()
    for number in range(1000):
        end = f"/{number}/" + "x" * 5000
        visitor.remember_server(f"https://{number}.{'x' * 5000}.example/")
        visitor.remember_server(f"https://localhost:3000{end}")
        visitor.remember_server(f"http://db{end}")
        visitor.remember_server(f"http://localhost:{number}{end}")
    found = visitor.contacted, visitor.not_loaded, visitor.not_reached, visitor.missing
    for places in found:
        assert 100 <= len(places) <= 500
        assert max(map(len, places)) <= 500
    # The first part is enough to know which address it was.
    assert any(place.startswith("https://localhost:3000/0/xxx") for place in visitor.not_loaded)


def test_the_browser_tells_which_names_our_account_has():
    outside = object.__new__(AutomaticBrowser)
    outside.contacted, outside.asked, outside.user, outside.names = set(), set(), "u", []
    outside.not_loaded = outside.not_reached = set()
    answers = [{"ok": True, "names": ["boss"]}, {"ok": False, "why": "it stopped"}]
    outside._send = lambda message, timeout: answers.pop(0)
    assert outside.do("enter") == {"ok": True}
    assert outside.names == ["boss"]
    # If the browser stops later, we still know them.
    outside.do("stranger")
    assert outside.names == ["boss"]


def test_a_refused_login_next_to_a_sign_up_form_is_not_about_a_new_password():
    page = ("user", "password", "sign up password", "confirm password")
    visitor = FakePages(form(*page), form(*page))
    assert not visitor.log_in("admin", "wrong")
    assert len(visitor.typed) == 1
    assert visitor.given_logins == []


def test_a_new_password_that_the_app_refuses_is_not_remembered():
    ask = ("old", "new")
    visitor = FakePages(form("user", "password"), *(form(*ask) for _ in range(5)))
    assert not visitor.log_in("admin", "first")
    assert visitor.given_logins == []


def control(label, submit=False, href=None, visible=True, menu=False):
    return {"visible": visible, "label": label, "submit": submit, "href": href, "menu": menu}


def page_with(path="/", title="", body="", fields=(), controls=()):
    visitor = object.__new__(browser.Visitor)
    visitor.base = "http://127.0.0.1:1"
    visitor.places = {visitor.base}
    visitor.setup_code = ""
    visitor.page = SimpleNamespace(url=visitor.base + path, title=lambda: title, frames=[])
    visitor.fields = lambda root=None: [(info, None) for info in fields]
    visitor.controls = lambda root=None: [(info, None) for info in controls]
    visitor.look = lambda page: (path, body)
    return visitor


@pytest.mark.parametrize(
    ("path", "title", "body", "fields", "controls", "expected"),
    [
        # Two-step login pages.
        (
            "/login",
            "Sign in",
            "Sign in Email Next",
            [field("email", "email")],
            [control("Next", submit=True)],
            True,
        ),
        (
            "/",
            "Sign in",
            "Sign in Username Continue",
            [field("username")],
            [control("Continue", submit=True)],
            True,
        ),
        (
            "/",
            "Workspace",
            "Sign in with your account Email Next",
            [field("email", "email")],
            [control("Next", submit=True)],
            True,
        ),
        (
            "/auth/login",
            "Workspace",
            "Account Next",
            [field("login")],
            [control("Next", submit=True)],
            True,
        ),
        # Search boxes and generic inputs on a start page are not a login.
        (
            "/",
            "Wiki",
            "Search the wiki",
            [field("q", "search", search=True)],
            [control("Search", submit=True)],
            False,
        ),
        (
            "/",
            "Wiki",
            "Search the wiki",
            [field("query")],
            [control("Go", submit=True)],
            False,
        ),
        # Newsletter and contact forms on a start page are not a login.
        (
            "/",
            "Blog",
            "Join our newsletter",
            [field("email", "email")],
            [control("Subscribe", submit=True)],
            False,
        ),
        (
            "/",
            "Blog",
            "Get weekly updates",
            [field("newsletter_email", "email")],
            [control("OK", submit=True)],
            False,
        ),
        (
            "/",
            "Blog",
            "Log in Get weekly tips",
            [field("email", "email")],
            [
                control("Log in", href="http://127.0.0.1:1/login"),
                control("OK", submit=True),
            ],
            False,
        ),
        (
            "/",
            "Contact",
            "Send us a message",
            [field("email", "email"), field("message", "textarea")],
            [control("Send", submit=True)],
            False,
        ),
        # A setup code field, a logged-in page, or an SSO-only button is not a two-step login.
        (
            "/setup",
            "Setup",
            "Enter your token",
            [field("setup_token")],
            [control("Continue", submit=True)],
            False,
        ),
        (
            "/profile",
            "Sign in settings",
            "Email Save Log out",
            [field("email", "email")],
            [control("Save", submit=True), control("Log out", href="http://127.0.0.1:1/logout")],
            False,
        ),
        (
            "/login",
            "Sign in",
            "Sign in with Google",
            [field("email", "email")],
            [control("Sign in with Google", submit=True)],
            False,
        ),
    ],
)
def test_a_two_step_login_page_is_recognised_and_other_forms_are_not(
    path, title, body, fields, controls, expected
):
    visitor = page_with(path, title, body, fields, controls)
    assert visitor.has_login_step() is expected


def secret_in(name, *others, form=0):
    """A field for a password, with these other fields next to it."""
    fields = [field(name, "password", form=form)]
    return fields + [field(other, form=form) for other in others]


@pytest.mark.parametrize(
    ("fields", "login"),
    [
        ([], False),
        (secret_in("password"), True),
        (secret_in("password", "user"), True),
        (secret_in("password", "team"), True),
        # This can only be a setting.
        (secret_in("new password"), False),
        (secret_in("password", "title", "color", "language"), False),
        # A sign-up also asks for a new password, and can have more fields.
        (secret_in("new password", "email"), True),
        (secret_in("password", "title", "color", "language", "username"), True),
        # Only what is in the same form says something about it.
        ([*secret_in("new password"), field("user name", form=1)], False),
        ([*secret_in("password"), *(field(name, form=1) for name in "abc")], True),
        ([*secret_in("new password", form=None), field("user name", form=1)], True),
        # Hidden fields are no questions, but the form itself can still be behind a button.
        ([*secret_in("password"), *(field(n, "hidden", form=0) for n in "abc")], True),
        ([field("password", "password", form=0, visible=False)], True),
        # Some fields have an example of an address in their name.
        (secret_in("new password", "proxy http://user:pass@proxy.example:8080"), False),
        (secret_in("new password", "user http://proxy.example"), True),
    ],
)
def test_a_password_field_that_can_not_be_a_login(fields, login):
    visitor = page_with(path="/settings", fields=fields)
    visitor.watching, visitor.has_captcha, visitor.lines = True, lambda: False, list
    visitor.watch()
    assert visitor.saw_login is login
    assert visitor.password_page == ("" if login or not fields else "/settings")


@pytest.mark.parametrize("name", ["api key", "mail_api_key", "apikey", "access token", "secret"])
def test_a_field_for_a_key_is_no_place_to_turn_a_login_on(name):
    visitor = page_with(path="/keys", fields=secret_in(name, "title", "color", "language"))
    visitor.watching, visitor.has_captcha, visitor.lines = True, lambda: False, list
    visitor.watch()
    assert not visitor.saw_login and not visitor.password_page
    # But without the other fields, it can still be a login.
    visitor = page_with(path="/keys", fields=secret_in(name))
    visitor.watching, visitor.has_captcha, visitor.lines = True, lambda: False, list
    visitor.watch()
    assert visitor.saw_login


@pytest.mark.parametrize(
    ("info", "login"),
    [
        (control("Log in"), True),
        (control("Create an account", visible=False), True),
        (control("My profile"), True),
        (control("Continue with Google"), True),
        (control("Continue with Microsoft"), True),
        (control("Weiter mit Google"), True),
        (control("Mit Apple fortfahren"), True),
        (control("Continuer avec votre compte Google"), True),
        (control("Microsoft"), True),
        (control("Google / GitHub"), True),
        (control("Microsoft Entra ID"), True),
        (control("Company SSO"), True),
        (control("Link: OAuth"), True),
        (control("OpenIDConnect"), True),
        (control("Go", href="http://127.0.0.1:1/auth/google"), True),
        (control("Our company", href="http://127.0.0.1:1/connect/microsoft"), True),
        (control("") | {"hint": "google"}, True),
        # The name of a company or a part of a word says nothing about a login.
        (control("Microsoft Office files"), False),
        (control("Import from GitHub"), False),
        (control("Files", href="http://127.0.0.1:1/files/microsoft"), False),
        (control("Apple pie"), False),
        (control("Pineapple"), False),
        (control("Espresso"), False),
        (control("Lesson 1", href="http://127.0.0.1:1/lesson/1"), False),
        (control("") | {"hint": "fa user circle"}, True),
        (control("") | {"hint": "sign in alt"}, True),
        (control("More", href="http://127.0.0.1:1/login"), True),
        (control("Our code", href="https://github.com/"), False),
        (control("Add a list"), False),
        (control("Settings"), False),
        (control("") | {"hint": "fa gear"}, False),
    ],
)
def test_everything_that_can_lead_to_a_login_is_noticed(info, login):
    visitor = page_with(controls=[info])
    visitor.watching, visitor.has_captcha, visitor.lines = True, lambda: False, list
    visitor.watch()
    assert visitor.saw_login is login
    # Only if we look for it, because this takes time on every page.
    quiet = page_with(controls=[info])
    quiet.watch()
    assert not quiet.saw_login


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize(
    ("status", "headers", "closed"),
    [
        (401, {}, True),
        (403, {}, True),
        (404, {}, False),
        # Our own proxy stopped this, and not the app.
        (403, {"x-unlatched-blocked": "http://rooms.example/"}, False),
    ],
)
def test_an_app_that_refuses_us_somewhere_can_have_a_login(method, status, headers, closed):
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.places, visitor.asked = "http://a", {"http://a"}, set()
    visitor.is_container = lambda name: False
    visitor.noting, visitor.sent = True, []
    answer = answer_to(method, status, headers)
    answer.url = answer.request.url = "http://a/items"
    visitor.on_response(answer)
    assert visitor.was_closed is closed


def test_we_wait_for_a_form_that_sent_nothing_yet_but_only_once():
    fields, waits = [field("password", "password")], []
    visitor = page_with(fields=fields)
    visitor.login, visitor.settle = ("me", "secret"), lambda: None

    def wait(milliseconds, sends_after=None):
        waits.append(milliseconds)
        visitor.went_out = len(waits) == sends_after

    def press(name="Go", **values):
        waits.clear()
        visitor.went_out = values.get("went_out", False)
        visitor.page.wait_for_timeout = lambda ms: wait(ms, values.get("sends_after"))
        silent = visitor.is_silent(visitor.this_form(), name)
        return silent, sum(waits)

    assert press(went_out=True) == (False, 0)
    silent, waited = press(sends_after=4)
    assert not silent and waited < 3000
    silent, waited = press()
    assert silent and waited == 3000
    assert press() == (True, 0)  # the page itself refused it, and says the same again
    assert press("Another button") == (True, 3000)
    # Something new to fill in is the next step, and that needs no request.
    form = visitor.this_form()
    fields[:] = [field("code")]
    waits.clear()
    assert not visitor.is_silent(form, "Next") and not waits
    # But a page without any field can be a message.
    fields.clear()
    assert visitor.is_silent(form, "Next") and waits
    # A button without anything to fill in can be any button, such as an icon in the menu.
    waits.clear()
    assert not visitor.is_silent((visitor.page.url,), "") and not waits
    # Only for a form to get in.
    visitor.login = None
    waits.clear()
    assert not visitor.is_silent(form, "Save") and not waits


NO_LOGIN = {"ok": False, "why": "found no login or sign-up page"}


@pytest.mark.parametrize(
    "doubt",
    [
        *({name: True} for name in ("got_error", "unclear", "saw_captcha", "tried_sign_up")),
        {"was_closed": True},
        {"setup_code": "a-code"},
        {"given_logins": [("boss", "x")]},
        {"missing": {"http://localhost:9"}},
    ],
)
def test_an_app_without_a_login_leaves_no_doubt(doubt):
    def enter(**values):
        visitor = object.__new__(browser.Visitor)
        visitor.setup_code, visitor.given_logins = "", []
        visitor.missing = visitor.not_loaded = visitor.not_reached = set()
        visitor.find_a_way_in = lambda: NO_LOGIN
        for name, value in values.items():
            setattr(visitor, name, value)
        return visitor.enter()

    assert enter() == NO_LOGIN | {"no_login": True}
    assert "no_login" not in enter(**doubt)


def test_without_time_there_is_no_proof():
    visitor, guest = object.__new__(browser.Visitor), page_with()
    for who in (visitor, guest):
        who.missing = who.not_loaded = who.not_reached = set()
        who.setup_code, who.given_logins = "", []
    guest.context, guest.clear_the_way = SimpleNamespace(close=lambda: None), lambda: None
    guest.open, guest.open_menus = lambda address: True, list
    guest.visit_pages = lambda *_, **__: []  # the time was up before it opened a page
    visitor.someone_else = lambda: guest
    assert visitor.visit() == {"ok": True, "open": False, "page": "", "password_page": ""}
    guest.seen_at = "/list"
    assert visitor.visit()["open"] is True
    # Whoever of the two came across a login, or was sent away.
    for who, name in ((visitor, "saw_login"), (guest, "saw_login"), (guest, "was_closed")):
        setattr(who, name, True)
        assert visitor.visit() == {"ok": True, "open": False, "page": "", "password_page": ""}
        setattr(who, name, False)


def test_go_to_login_finds_a_two_step_page_and_ignores_a_newsletter():
    pages = {
        "/": ("/login", "Sign in", [field("email", "email")], [control("Next", submit=True)]),
    }
    visitor = page_with()

    def open_page(address):
        path, title, fields, controls = pages.get(address, (address, "Not found", [], []))
        visitor.page = SimpleNamespace(url=visitor.base + path, title=lambda t=title: t, frames=[])
        visitor.fields = lambda root=None, f=fields: [(info, None) for info in f]
        visitor.controls = lambda root=None, c=controls: [(info, None) for info in c]
        visitor.look = lambda page, p=path, t=title: (p, t)
        return True

    visitor.open = open_page
    assert visitor.go_to_login() is True
    # Only a newsletter on `/` and nothing on LOGIN_PATHS is not a login page.
    pages["/"] = ("/", "Blog", [field("email", "email")], [control("Subscribe", submit=True)])
    assert visitor.go_to_login() is False


def site(pages, clicks=None):
    """A visitor of an app with these pages. `clicks`: where each of the buttons leads to."""
    visitor, clicks = page_with(), clicks or {}

    def open_page(address):
        empty = {"title": "Not found", "fields": [], "controls": [], "framed": []}
        page = empty | pages.get(address, {})
        words = " ".join([page["title"], *(info["label"] for info in page["controls"])])
        visitor.page = SimpleNamespace(url=visitor.base + address, title=lambda: page["title"])
        visitor.page.frames = [visitor.page, SimpleNamespace(url=visitor.base + "/frame")]
        visitor.look = lambda _: (address, words)
        visitor.controls = lambda root=None: [(info, info["label"]) for info in page["controls"]]
        visitor.fields = lambda root=None: [
            (info, None) for info in page["framed" if root in visitor.page.frames[1:] else "fields"]
        ]
        return address in pages

    visitor.open = open_page
    visitor.click = lambda label: open_page(clicks.get(label, "/gone")) or True
    return visitor


ASKS_NAME = {"title": "Sign in", "fields": [field("user")], "controls": [control("Next", True)]}
WAITING_LIST = {
    "title": "Notes",
    "fields": [field("email", "email")],
    "controls": [control("Request access", True), control("Log in")],
}
FORM = {"title": "Notes", "fields": [field("user"), field("password", "password")]}


@pytest.mark.parametrize(
    ("pages", "clicks", "where", "in_frame"),
    [
        # A form for a waiting list, and a button that opens the real login.
        ({"/": WAITING_LIST, "/dialog": FORM}, {"Log in": "/dialog"}, "/dialog", False),
        # The first page only asks for a name, but there is a normal form too.
        ({"/": ASKS_NAME, "/admin": FORM}, {}, "/admin", False),
        ({"/login": ASKS_NAME, "/admin": FORM}, {}, "/admin", False),
        ({"/": {"framed": [field("pin", "password")]}, "/login": FORM}, {}, "/login", False),
        # Without a normal form.
        ({"/": ASKS_NAME}, {}, "/", False),
        ({"/": {}, "/signin": ASKS_NAME}, {}, "/signin", False),
        ({"/": {}, "/login": {"framed": [field("password", "password")]}}, {}, "/login", True),
        (
            {"/": {"controls": [control("Log in")]}, "/a": {"framed": FORM["fields"]}},
            {"Log in": "/a"},
            "/a",
            True,
        ),
        ({"/": {}}, {}, None, False),
    ],
)
def test_a_normal_login_form_comes_first(pages, clicks, where, in_frame):
    visitor = site(pages, clicks)
    for _ in range(2):  # the second time, it knows the way
        assert visitor.go_to_login() is bool(where)
        assert not where or visitor.here() == where
        assert visitor.login_in_frame is in_frame


def test_a_two_step_login_submits_both_steps_and_stops_if_step_two_never_appears():
    visitor = FakePages(form("user"), form("password"))
    assert visitor.log_in("alice@example.com", "secret")
    assert visitor.typed == [{"user": "alice@example.com"}, {"password": "secret"}]
    assert visitor.known_as() == ["alice@example.com"]
    # If step 1 fails and never leads to a password field, stop instead of submitting again.
    stuck = FakePages(form("user"), form("user"))
    assert not stuck.log_in("alice@example.com", "secret")
    assert len(stuck.typed) == 1
    assert stuck.known_as() == []
    # Nobody refused the password, because it was never sent.
    assert stuck.unclear and not visitor.unclear


def test_a_password_field_that_comes_a_moment_later_is_still_used():
    visitor = FakePages(form("user"), form(), form("password"))
    visitor.page.wait_for_timeout = lambda _: visitor.forms[0] or visitor.forms.pop(0)
    assert visitor.log_in("admin", "admin")
    assert visitor.typed[-1] == {"password": "admin"}
    assert not visitor.unclear


def test_a_name_without_a_password_is_never_a_login():
    # The app asks for a name, and then for a code from an email. That page is only for us.
    visitor, cleared = FakePages(form("user")), []
    visitor.context = SimpleNamespace(clear_cookies=lambda: cleared.append("cookies"))
    visitor.page.evaluate = cleared.append

    def got_in():
        visitor.home = "/login/check"
        return True

    visitor.got_in = got_in
    assert not visitor.log_in("admin", "admin")
    assert visitor.unclear  # so it isn't called refused either
    assert visitor.known_as() == []
    # Otherwise a later look at the start page would still say that we are in.
    assert visitor.home == "/"
    assert cleared[0] == "cookies" and "localStorage" in cleared[1]


@pytest.mark.parametrize(
    ("asks", "code", "works"),
    [
        ([field("email", "email")], "", False),
        ([field("email", "email"), field("password", "password")], "", True),
        # Only whoever may do the setup has this one.
        ([field("setup_token")], "c0de-1234", True),
    ],
)
def test_a_sign_up_without_a_password_is_never_an_account(asks, code, works):
    # The app asks for an email address, and then for a code that it sends there.
    visitor, cleared = page_with("/join", body="Join", fields=asks), []
    visitor.setup_code = code
    visitor.context = SimpleNamespace(clear_cookies=lambda: cleared.append("cookies"))
    visitor.page.evaluate = lambda _: False
    visitor.page.locator = lambda _: SimpleNamespace(count=lambda: 0)
    visitor.lines = lambda: []
    visitor.go_to_sign_up = lambda: True
    visitor.fill_and_send = lambda root: None

    def got_in():
        visitor.home = "/join/check"
        return True

    visitor.got_in = got_in
    visitor.only_we_can_log_out = lambda: False
    assert visitor.sign_up() is works
    assert visitor.unclear is not works
    assert visitor.home == ("/join/check" if works else "/")
    assert cleared == ([] if works else ["cookies"])


LONG = "These are the notes of the whole family, sorted by the day on which we wrote them. " * 5
MAIL = "Check your mail. We sent you a link."


@pytest.mark.parametrize(
    ("ours", "theirs", "asks", "works"),
    [
        (f"Your notes. {LONG} Log out", f"Notes. {LONG} Sign up", [], True),
        (f"Uw notities. {LONG} Uitloggen", f"Notities. {LONG} Registreren", [], True),
        ("Your notes. Log out", "Notes. Sign up", [field("title")], True),
        # Without a way to log out, or with one that everybody has, it proves nothing.
        (f"Your notes. {LONG}", f"Notes. {LONG} Sign up", [field("title")], False),
        (f"Notas. {LONG} Salir", f"Notes. {LONG} Sign up", [field("title")], False),
        (f"Your notes. {LONG} Log out", f"Notes. {LONG} Log out", [field("title")], False),
        # The app still wants something from us, and then we are not in yet.
        (f"{MAIL} {LONG} Log out", f"Notes. {LONG} Sign up", [field("title")], False),
        (f"Controleer je mail. {LONG} Log out", f"Notes. {LONG}", [field("title")], False),
        (f"Notes. {LONG} Log out", f"Notes. {LONG}", [field("otp 6 digits")], False),
        (f"Notes. {LONG} Log out", f"Notes. {LONG}", [field("a 6 Ziffern")], False),
        (f"Notes. {LONG} Log out", f"Notes. {LONG}", [field("code")], False),
        (f"Notes. {LONG} Log out", f"Notes. {LONG}", [field("", short=True)] * 6, False),
        # Nobody knows all words for that, so a message is no proof.
        ("Bijna klaar. Er is een bericht onderweg. Log out", f"Notes. {LONG}", [], False),
    ],
)
def test_a_new_account_without_a_password_needs_the_strongest_proof(ours, theirs, asks, works):
    visitor = Compared("/", {"/": (ours, theirs)})
    visitor.to_click = 3
    visitor.lines = lambda: [ours]
    visitor.fields = lambda page=None: [(i, None) for i in asks if page in (None, visitor.page)]
    visitor.got_in = lambda: True
    visitor.forget = lambda: None
    assert visitor.let_in(with_password=False, new_account=True) is works
    assert visitor.unclear is not works
    # A login that never asked for the password is still no login.
    visitor.unclear = False
    assert not visitor.let_in(with_password=False)
    assert visitor.unclear


def test_login_form_in_own_iframe_is_found_and_foreign_frames_are_ignored():
    class FakeScope:
        def __init__(self, url, forms=(), loose_fields=()):
            self.url = url
            self._forms = list(forms)
            self._loose = list(loose_fields)
            self.body = ("body", url)

        def locator(self, selector):
            if selector == "form":
                return SimpleNamespace(count=lambda: len(self._forms), nth=lambda i: self._forms[i])
            if selector == "body":
                return self.body
            return SimpleNamespace()

    pw = field("password", "password")
    own_form = ("form", "own")
    foreign_form = ("form", "foreign")
    own_frame = FakeScope("http://127.0.0.1:4000/auth-frame", forms=[own_form])
    foreign_frame = FakeScope("https://accounts.example.org/login", forms=[foreign_form])
    blank_frame = FakeScope("about:blank")
    top = FakeScope("http://127.0.0.1:4000/login")
    top.frames = [top, blank_frame, foreign_frame, own_frame]

    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.places = "http://127.0.0.1:4000", {"http://127.0.0.1:4000"}
    visitor.page = top

    def fake_fields(root=None):
        scope = root or visitor.page
        if scope in (own_form, foreign_form):
            return [(pw, None)]
        if scope is own_frame:
            return [(pw, None)] if (own_frame._forms or own_frame._loose) else []
        if scope is foreign_frame:
            return [(pw, None)]
        return []

    visitor.fields = fake_fields
    assert visitor.own_frames() == [own_frame]
    # As long as the login itself is not in a frame, a field there says nothing.
    visitor.find = lambda *_, **__: None
    assert visitor.passwords() == 0
    assert not visitor.wants_password()
    assert visitor.form_with_password() == top.body
    visitor.look_in_frames()
    assert visitor.wants_password()
    assert visitor.passwords() == 1
    assert visitor.form_with_password() == own_form
    # A same-origin iframe without a <form> falls back to that frame's body.
    own_frame._forms, own_frame._loose = [], [pw]
    assert visitor.form_with_password() == own_frame.body
    # Only a cross-origin iframe with a password field is ignored completely.
    top.frames = [top, foreign_frame, blank_frame]
    assert visitor.own_frames() == []
    assert visitor.passwords() == 0
    assert visitor.form_with_password() == top.body


class AfterLogin(browser.Visitor):
    """What the browser sees right after it sent a login. A box can wake up the button "Open"."""

    def __init__(self, fields=(), controls=(), dialog=False, status=200):
        self.seen, self.to_press, self.dialog = fields, controls, dialog
        self.statuses, self.login_statuses = (), (status,)
        self.ticked, self.pressed, self.captcha = [], [], False
        self.known = {"Sign in", "Name", "Remember me"}
        self.page = SimpleNamespace(url="/", wait_for_timeout=lambda _: None, locator=self.locator)

    def locator(self, selector):
        assert selector == browser.DIALOGS
        return SimpleNamespace(count=lambda: int(self.dialog), nth=lambda _: "dialog")

    def look(self, page):
        return "/", " ".join(self.pressed)

    def has_captcha(self):
        return self.captcha

    def read(self, selector, script, root):
        if self.pressed or (self.dialog and not root):
            return []  # the page after this has nothing to press
        if script == browser.READ_FIELDS:
            tick = self.ticked.append
            return [
                (i, SimpleNamespace(evaluate=lambda _, i=i: tick(i["label"]))) for i in self.seen
            ]
        awake = [{**i, "visible": i["visible"] or bool(self.ticked)} for i in self.to_press]
        return [({"hint": "", "index": n, **i}, i["label"]) for n, i in enumerate(awake)]

    def click(self, control, sends=False):
        self.pressed.append(control)
        return True


def box(label, kind="checkbox", checked=False, required=False, beside=""):
    info = {"visible": True, "kind": kind, "checked": checked, "required": required, "index": 0}
    return info | {"label": label, "name": label, "beside": beside, "search": False}


ASLEEP = control("Open", visible=False)
YES, NO = control("I agree", True), control("I do not agree", True)


@pytest.mark.parametrize("dialog", [True, False])
@pytest.mark.parametrize(
    ("fields", "controls", "ticked", "pressed"),
    [
        # The button that wakes up is the right one, whatever the words are.
        ([box("I have seen this")], [control("Stay here"), ASLEEP], ["I have seen this"], ["Open"]),
        ([box("", beside="Gelesen")], [ASLEEP], [""], ["Open"]),
        ([], [control("Continue")], [], ["Continue"]),
        ([], [control("Einverstanden")], [], ["Einverstanden"]),
        ([], [NO, YES], [], ["I agree"]),
        ([], [control("Decline"), control("Accept")], [], ["Accept"]),
        ([box("Already on", checked=True)], [control("Continue")], [], ["Continue"]),
        # Here we can't tell which one goes on.
        ([], [control("Ablehnen"), control("Akzeptieren")], [], []),
        # A box about something that we never do stays empty, and so does one against robots.
        ([box("Delete my old data")], [control("Continue")], [], ["Continue"]),
        ([box("", beside="Reset everything")], [ASLEEP], [], []),
        ([box("I am not a robot")], [control("Continue")], [], ["Continue"]),
        # This was on the login page too, such as after a wrong password.
        ([box("Remember me")], [control("Sign in", True)], [], []),
        # The app itself, or a form for something else.
        ([box("Name", "text")], [control("Continue")], [], []),
        ([box("Search", "text")], [control("Continue")], [], []),
        ([box("Password again", "password")], [control("Continue")], [], []),
        ([], [control("Delete everything")], [], []),
        ([], [control("Log out")], [], []),
        ([], [control("Log in with another name")], [], []),
        ([], [control("Continue with Google")], [], []),
        ([], [control("Back"), control("Menu"), control("My profile")], [], []),
        ([], [control("Read more", href="http://127.0.0.1:1/more")], [], []),
    ],
)
def test_a_step_after_the_login(dialog, fields, controls, ticked, pressed):
    visitor = AfterLogin(fields, controls, dialog)
    visitor.finish_login()
    assert (visitor.ticked, visitor.pressed) == (ticked, pressed)


@pytest.mark.parametrize(
    "controls",
    [
        [control("New note"), control("Continue")],
        [control(name) for name in ("Rooms", "Plans", "People", "Continue")],
    ],
)
def test_the_app_itself_is_no_step_after_the_login(controls):
    visitor = AfterLogin(controls=controls)
    visitor.finish_login()
    assert visitor.pressed == []


@pytest.mark.parametrize(
    ("status", "pressed"), [(200, True), (403, True), (400, False), (500, False)]
)
def test_the_right_login_can_get_a_403_until_the_step_is_done(status, pressed):
    visitor = AfterLogin([box("I have seen this")], [control("Continue")], status=status)
    visitor.finish_login()
    assert bool(visitor.pressed) is pressed


def test_nothing_is_accepted_after_a_refused_login_or_with_a_captcha():
    fields, controls = [box("I have seen this")], [control("Continue")]
    refused = AfterLogin(fields, controls, status=401)
    guarded = AfterLogin(fields, controls)
    guarded.captcha = True
    elsewhere = AfterLogin(fields, controls)
    elsewhere.known = None  # we did not send a login
    for visitor in (refused, guarded, elsewhere):
        visitor.finish_login()
        assert visitor.ticked == visitor.pressed == []


class Input:
    """A field with our text in it. `sends`: what the page does after Enter."""

    def __init__(self, visitor, value="canary", sends=True):
        self.visitor, self.value, self.sends, self.pressed = visitor, value, sends, []

    def input_value(self, timeout):
        return self.value

    def press(self, key, timeout):
        self.pressed.append(key)
        self.visitor.wrote |= self.sends


def with_enter(controls=(), near=(), form=0, **options):
    """Return a visitor who filled in a field, on a page with these buttons, and that field."""
    visitor, clicked = sees(control(""))
    page = [info | {"form": info.get("form"), "index": i} for i, info in enumerate(controls)]
    visitor.controls = lambda root=None: [
        (info, info["label"]) for info in (near if root == "near" else () if root else page)
    ]
    visitor.page.locator = lambda _: None  # the whole page
    visitor.settle, visitor.around = lambda: None, lambda _: "near"
    typed = Input(visitor, **options)
    visitor.last_field = field("title", form=form), typed
    return visitor, typed, clicked


@pytest.mark.parametrize("sends", [True, False])
def test_a_form_without_a_button_is_sent_with_enter(sends):
    menu = control("Menu", submit=True)
    visitor, typed, clicked = with_enter([menu], sends=sends)
    visitor.wrote = False
    assert visitor.send("form")
    assert typed.pressed == ["Enter"]
    assert visitor.wrote is sends
    # Another button on the page is only the last chance.
    assert clicked == ([] if sends else ["Menu"])


def test_enter_is_not_used_if_there_is_a_button():
    visitor, typed, clicked = with_enter([control("Save"), control("Menu", submit=True)])
    assert visitor.send("form")
    assert (typed.pressed, clicked) == ([], ["Save"])


def test_a_text_is_not_sent_twice():
    # The page already saved it when we left the field, and made that empty.
    visitor, typed, clicked = with_enter([control("Menu", submit=True)], value="")
    assert visitor.send("form")
    assert (typed.pressed, clicked) == ([], [])


@pytest.mark.parametrize(
    ("label", "values", "pressed"),
    [
        # The browser presses the button of the form, also if we can't see it.
        ("Go", {"submit": True, "visible": False}, True),
        ("Delete list", {"submit": True, "visible": False}, False),
        ("Lijst verwijderen", {"submit": True, "visible": False}, False),
        ("Konto sperren", {}, False),
        ("Log out", {"submit": True, "visible": False}, False),
        ("Cancel", {"submit": True, "visible": False}, False),
        ("Back", {}, True),
        ("Log in with GitHub", {"submit": True, "visible": False}, False),
    ],
)
def test_enter_never_presses_a_button_that_we_leave_alone(label, values, pressed):
    button = control(label, **values)
    for page, near in (([button | {"form": 0}], []), ([], [button])):
        visitor, typed, _ = with_enter(page, near)
        assert visitor.press_enter() is pressed
        assert typed.pressed == ["Enter"] * pressed
    # In another form, it says nothing about ours.
    visitor, typed, _ = with_enter([button | {"form": 1}])
    assert visitor.press_enter()


@pytest.mark.parametrize("label", ["Delete", "Log out", "Lijst verwijderen", "Items"])
def test_enter_never_presses_a_link(label):
    link = control(label, href="http://127.0.0.1:1/page")
    for page, near, form in (([link | {"form": 0}], [], 0), ([], [link], 0), ([], [link], None)):
        visitor, typed, _ = with_enter(page, near, form)
        assert visitor.press_enter()
        assert typed.pressed == ["Enter"]


def test_enter_is_only_for_a_field_of_one_line():
    visitor, _, _ = with_enter()
    visitor.setup_code, visitor.taken = "", set()
    visitor.password, visitor.names = "p", []
    infos = [
        field("title", form=0),
        field("text", "textarea", form=0),
        field("Search", search=True),
    ]
    infos = [info | {"index": index} for index, info in enumerate(infos)]
    typed = SimpleNamespace(fill=lambda value, timeout: None)
    visitor.note_fields = lambda *_: None
    visitor.fields = lambda root=None: [(info, typed) for info in infos]
    assert visitor.fill(None, "text") == 2
    assert visitor.last_field[0]["name"] == "title"
    infos.pop(0)
    visitor.fill(None, "text")
    assert visitor.last_field is None
    assert not visitor.press_enter()


@pytest.mark.parametrize(
    ("near", "sends", "made", "expected"),
    [
        ([], True, 1, (["Enter"], [])),
        ([], False, 0, (["Enter"], [])),
        ([control("Add", submit=True)], True, 0, ([], ["Add"])),  # the click here does nothing
        ([control("Delete list")], True, 0, ([], [])),
        # Without a form, Enter presses no button at all, and we never press these.
        ([control("Log out", submit=True)], True, 1, (["Enter"], [])),
        ([control("Log out", submit=True)], False, 0, (["Enter"], [])),
        ([control("Uitloggen", href="http://127.0.0.1:1/uit")], True, 1, (["Enter"], [])),
        ([control("Cancel", submit=True)], True, 1, (["Enter"], [])),
        # Only the last chance, because it can be about something else.
        ([control("+", submit=True)], True, 1, (["Enter"], [])),
        ([control("+", submit=True)], False, 0, (["Enter"], ["+"])),
    ],
)
def test_a_field_without_a_form_is_used_once(near, sends, made, expected):
    # A button somewhere else on the page has nothing to do with this field.
    other, near = control("Save settings"), [info | {"index": 0} for info in near]
    visitor, typed, clicked = with_enter([other], near, form=None, sends=sends)
    visitor.fields = lambda root=None: [
        (field("title", form=None), typed),
        (field("name", form=0), None),
        (field("Search", search=True, form=None), None),
    ]
    dialogs = SimpleNamespace(count=lambda: 0)
    visitor.page.locator = lambda _: dialogs
    filled = []
    visitor.fill = lambda root, text, loose: filled.append(loose) or 1
    browser.Visitor.use_loose_fields(visitor, visitor.page.url)
    browser.Visitor.use_loose_fields(visitor, visitor.page.url)
    assert filled == [True]
    assert (typed.pressed, clicked) == expected
    assert visitor.made == made


class Editor:
    """A big text field with this around it: for each step up in the page, the buttons in there."""

    def __init__(self, *around):
        self.around, self.typed = around, []

    def locator(self, path):
        step = int(re.search(r"\[(\d+)\]$", path)[1])
        return SimpleNamespace(step=step, count=lambda: step <= len(self.around))

    def fill(self, text, timeout=None):
        self.typed.append(text)


def with_editor(*around, **values):
    """Return a visitor of a page with a big text field, and what they typed and clicked on."""
    visitor, clicked = sees(control(""))
    info = field("Write something", "textarea", form=None, empty=True) | values
    editor = Editor(*around)
    visitor.fields = lambda root=None: [(info, editor)]
    visitor.controls = lambda root=None: [
        (info | {"index": index}, info["label"])
        for index, info in enumerate(around[root.step - 1] if root else ())
    ]
    visitor.fill = lambda *_, **__: 0
    visitor.settle = lambda: None
    visitor.open = lambda address: True
    visitor.page.wait_for_timeout = lambda _: None
    return visitor, editor.typed, clicked


@pytest.mark.parametrize(
    ("around", "expected"),
    [
        ([[], [control("Save")]], ["Save"]),
        ([[control("Add", menu=True), control("Save")]], ["Save"]),  # that one opens a menu
        ([[control("Bold")], [control("Bold"), control("Post")]], ["Post"]),
        ([[control("Delete")], [control("Delete"), control("Log out")]], []),
        ([[]] * 9 + [[control("Save settings")]], []),  # too far away to be about this field
    ],
)
def test_a_big_text_field_without_a_form_is_saved(around, expected):
    visitor, typed, clicked = with_editor(*around)
    visitor.use_loose_texts("http://127.0.0.1:1/notes")
    assert (typed, clicked) == ([visitor.canary], expected)
    # It can be a chat or a comment, and that is there on more pages. So never send it twice.
    visitor.use_loose_texts("http://127.0.0.1:1/other")
    assert (typed, clicked) == ([visitor.canary], expected)


@pytest.mark.parametrize(
    "values",
    [
        {"empty": False},  # never replace what is there
        {"search": True},
        {"visible": False},
        {"form": 0},  # `use_forms` does that
        {"kind": "text"},  # and `use_loose_fields` that
    ],
)
def test_other_text_fields_are_left_alone(values):
    visitor, typed, clicked = with_editor([control("Save")], **values)
    visitor.use_loose_texts("http://127.0.0.1:1/notes")
    assert (typed, clicked) == ([], [])


def test_signing_up_never_leaves_our_name_in_an_editor():
    # After a sign-up, the next page can already be the app itself, and many editors keep a draft.
    visitor = page_with(fields=[field("note", "editor", empty=True) | {"index": 0}])
    visitor.taken, visitor.full_name, typed = set(), "unlatched test", []
    visitor.page.keyboard = SimpleNamespace(type=typed.append)
    visitor.fields = lambda root=None: [
        (field("note", "editor", empty=True) | {"index": 0}, SimpleNamespace(click=lambda: None))
    ]
    visitor.note_fields = lambda *_: None
    visitor.fill(None, visitor.full_name)
    assert typed == []
    visitor.fill(None, "canary")
    assert typed == ["canary"]


class Compared(browser.Visitor):
    """Our browser and that of a new visitor. Each address has what we see, and what they see.

    A page is only the words on it. With "password", it has a field for one.
    """

    def __init__(self, landed, pages):
        self.pages = {"/": ("Sign in", "Sign in"), **pages}
        self.base = "http://127.0.0.1:1"
        self.page = SimpleNamespace(
            number=0, wait_for_timeout=lambda _: None, evaluate=lambda _: True, frames=[]
        )
        self.open(landed)

    def click(self, control, sends=False):
        return False

    def new_context(self, **_):
        page = SimpleNamespace(url="", number=1, evaluate=lambda _: True, frames=[])
        return SimpleNamespace(new_page=lambda: page, close=lambda: None, route=lambda *_: None)

    def open(self, address, page=None):
        (page or self.page).url = self.base + address
        return True

    def look(self, page):
        address = page.url.removeprefix(self.base)
        return address, self.pages[address][page.number]

    def password_fields(self, page=None, in_frames=False):
        words = re.findall("(?:new )?password", self.look(page or self.page)[1])
        return [({"name": name}, None) for name in words]

    def find(self, pattern, page=None, visible=True):
        return pattern.search(self.look(page or self.page)[1])

    def logins(self, page):
        words = re.split(r"[.,] *", self.look(page)[1])
        return [label for label in words if browser.LOG_IN.search(label)]

    to_click, deadline = 9, float("inf")  # links and buttons on every page
    user, email, names = "me", "me@example.com", ()

    def controls(self, page=None):
        info = {"visible": True, "label": "Rooms", "menu": False, "href": None}
        return [(info, None)] * self.to_click

    def fields(self, page=None):
        return []


class Unsteady(Compared):
    """The same, but the app doesn't always answer. `ours` and `theirs` list what comes first."""

    def __init__(self, pages, ours=(), theirs=()):
        self.first, self.waited = (list(ours), list(theirs)), 0
        super().__init__("/", pages)
        self.first[0][:] = ours  # opening it here doesn't count

    def open(self, address, page=None):
        super().open(address, page)
        page = page or self.page
        page.wait_for_timeout = self.wait
        first = self.first[page.number]
        self.status = page.status = first.pop(0) if first else 200
        return bool(self.status)

    def wait(self, milliseconds):
        self.waited += milliseconds

    def look(self, page):
        address, words = super().look(page)
        return address, words if page.status == 200 else ""


LOGIN_PAGE, PRIVATE_PAGE = ("password", "password"), ("My rooms", "password")


@pytest.mark.parametrize("status", [0, 429, 500, 502, 504])
@pytest.mark.parametrize("times", [1, 2, 3, 99])
@pytest.mark.parametrize("whose", ["ours", "theirs"])
def test_an_app_that_fails_never_shows_that_we_are_in(status, times, whose):
    visitor = Unsteady({"/": LOGIN_PAGE}, **{whose: [status] * times})
    assert not visitor.logged_in()
    # The visitor has a login page without a password field: only a button to log in.
    visitor = Unsteady({"/": ("Sign in", "Sign in")}, **{whose: [status] * times})
    assert not visitor.logged_in()


@pytest.mark.parametrize(
    ("words", "answer"),
    [
        ("Demasiados intentos. Salir", None),  # this only leaves the page
        ("Hola. Cerrar sesión", True),
        ("Too many tries. Log out", True),
    ],
)
def test_a_way_to_leave_a_page_is_no_proof_that_we_are_in(words, answer):
    visitor = Compared("/", {"/": (words, "password")})
    visitor.to_click = 1
    assert visitor.logged_in() is answer


@pytest.mark.parametrize("status", [0, 429, 500])
@pytest.mark.parametrize("whose", ["ours", "theirs"])
def test_after_a_bad_moment_we_look_again(status, whose):
    visitor = Unsteady({"/": PRIVATE_PAGE}, **{whose: [status] * 2})
    assert visitor.logged_in() is True
    assert visitor.waited
    assert Unsteady({"/": PRIVATE_PAGE}, **{whose: [status] * 99}).logged_in() is None


def test_after_a_bad_moment_the_app_did_look_at_the_login():
    visitor = Unsteady({"/": LOGIN_PAGE}, ours=[500])
    opened = visitor.open

    def open_and_notice(*where):
        opened(*where)
        visitor.app_failed |= visitor.status != 200

    visitor.open = open_and_notice
    assert visitor.logged_in() is False
    assert not visitor.app_failed
    visitor.first[0][:] = [500] * 99
    assert visitor.logged_in() is None
    assert visitor.app_failed


@pytest.mark.parametrize(
    ("ours", "to_click", "answer"),
    [
        ("", 0, None),
        ("Loading", 0, None),
        ("Account locked. Try again later.", 0, None),
        ("Account locked. Try again later.", 1, None),
        ("Wrong login. Back", 1, None),
        ("Invalid credentials", 1, None),
        ("Too many attempts", 2, None),
        ("Something went wrong. Retry", 1, None),
        ("Unknown user", 1, None),
        ("Your account is disabled", 1, None),
        ("Login failed", 1, None),
        # No list of words is complete, so what it says doesn't matter.
        ("You are blocked. Home", 1, None),
        ("Banned", 2, None),
        ("Incorrect", 1, None),
        ("Not authorized", 1, None),
        ("Je bent geblokkeerd", 3, None),
        ("My rooms", 3, None),
        # On a page where you can do things, it is about something else.
        ("My rooms", 4, True),
        ("Queries blocked, accounts locked", 9, True),
        ("A long story. " * 30, 0, True),
        # Where you can log out, you are logged in.
        ("Too many notes. Log out", 1, True),
    ],
)
def test_a_page_that_only_says_something_is_no_proof(ours, to_click, answer):
    visitor = Unsteady({"/": (ours, "password")})
    visitor.to_click = to_click
    visitor.logins = lambda page: []  # these are words, and not a button
    assert visitor.logged_in() is answer


@pytest.mark.parametrize(
    ("ours", "ours_status", "theirs_status", "answer"),
    [
        ("Sorry", 403, 200, None),  # it only refuses us
        ("Sorry, Sign in", 403, 200, None),  # and then we don't know if the login was right
        ("My rooms", 403, 403, True),  # some apps make every page in the browser
        ("Not found", 404, 200, True),  # a visitor has to log in before the app says that
        ("My rooms, log out", 403, 200, True),
    ],
)
def test_a_page_that_is_refused_is_no_proof(ours, ours_status, theirs_status, answer):
    pages = {"/": (ours, "password, Sign in")}
    visitor = Unsteady(pages, [ours_status] * 9, [theirs_status] * 9)
    visitor.look = lambda page: Compared.look(visitor, page)
    assert visitor.logged_in() is answer


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [("Welcome", "Welcome"), ("Sign in. Tip: cats", "Sign in. Tip: dogs")],
)
def test_a_login_page_can_have_a_new_address_every_time(ours, theirs):
    visitor = Compared("/", {"/": (ours, theirs)})
    look = visitor.look
    visitor.look = lambda page: (f"/flow/{page.number}", look(page)[1])
    assert not visitor.logged_in()


def test_a_slow_page_gets_its_time():
    visitor = Unsteady({"/": ("Loading", "password")})
    visitor.to_click = 0
    wait = visitor.wait

    def answer_after_8_seconds(milliseconds):
        wait(milliseconds)
        if visitor.waited >= 8000:
            visitor.pages["/"], visitor.to_click = PRIVATE_PAGE, 9

    visitor.wait = answer_after_8_seconds
    assert visitor.logged_in() is True
    # But not for ever, and not for a message with a button.
    visitor = Unsteady({"/": ("Loading", "password")})
    visitor.to_click = 0
    assert visitor.logged_in() is None
    assert 10_000 <= visitor.waited < 30_000
    visitor = Unsteady({"/": ("Account locked", "password")})
    visitor.to_click = 1
    assert visitor.logged_in() is None
    assert visitor.waited < 5000


@pytest.mark.parametrize(("dynamic", "waits"), [(False, False), (True, True)])
def test_a_static_empty_page_does_not_wait_for_scripts_that_are_not_there(dynamic, waits):
    # After a refused login on `02-popup`, GET /login returns a plain-text 401 with no scripts.
    visitor = Unsteady({"/login": ("Unauthorized", "Unauthorized")}, ours=[401], theirs=[401])
    visitor.to_click = 0
    visitor.page.evaluate = lambda script: dynamic
    new_context = visitor.new_context

    def context_with_eval():
        ctx = new_context()
        new_page = ctx.new_page

        def page_with_eval():
            page = new_page()
            page.evaluate = lambda script: dynamic
            return page

        ctx.new_page = page_with_eval
        return ctx

    visitor.new_context = context_with_eval
    assert visitor.logged_in("/login") is False
    assert bool(visitor.waited) is waits
    if waits:
        assert visitor.waited >= 20_000


class Answers:
    """A page of the browser that gets these answers, one after another."""

    def __init__(self, *answers):
        self.answers, self.waits = list(answers), []

    def goto(self, address, wait_until):
        status, after = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if not status:
            raise OSError("net::ERR_EMPTY_RESPONSE")
        return SimpleNamespace(status=status, headers={"retry-after": after} if after else {})

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds / 1000)


@pytest.mark.parametrize(
    ("answers", "waits", "status"),
    [
        ([(200, "")], [], 200),
        ([(404, "")], [], 404),
        ([(0, "")], [], 0),
        ([(429, ""), (503, ""), (200, "")], [1, 1], 200),
        ([(429, "7"), (200, "")], [7], 200),
        ([(429, "0"), (200, "")], [1], 200),
        ([(429, "Wed, 21 Oct 2026 07:28:00 GMT"), (200, "")], [1], 200),
        # Waiting for a part of the time is of no use.
        ([(429, "3600"), (200, "")], [], 429),
        ([(429, "40")], [40], 429),
        ([(429, "")], [1] * 60, 429),
    ],
)
def test_waiting_until_the_app_wants_to_answer(answers, waits, status):
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.patience, visitor.page = "http://127.0.0.1:1", 60, Answers(*answers)
    visitor.settle = lambda page: None
    assert visitor.open("/") == bool(status)
    assert visitor.page.waits == waits
    assert visitor.status == status


@pytest.mark.parametrize(
    ("headers", "seconds"),
    [
        ({}, 0),
        ({"retry-after": "7"}, 7),
        ({"ratelimit-reset": "42"}, 42),
        ({"retry-after": "7", "ratelimit-reset": "42"}, 7),
        ({"retry-after": "soon"}, 0),
    ],
)
def test_an_app_can_say_how_long_to_wait(headers, seconds):
    assert browser.told_to_wait(headers) == seconds


class Files:
    """A page that is always there, with files that get these answers, one after another."""

    def __init__(self, files, after="", page=200):
        self.files, self.after, self.page = files, after, page
        self.waits, self.opened, self.time = [], 0, 0

    def goto(self, address, wait_until):
        self.opened += 1
        for path, answers in self.files.items():
            status = answers.pop(0) if len(answers) > 1 else answers[0]
            headers = {"retry-after": self.after} if self.after and status >= 400 else {}
            answer = answer_to("GET", status, headers)
            answer.url = answer.request.url = f"http://127.0.0.1:1{path}"
            self.visitor.on_response(answer)
        return SimpleNamespace(status=self.page, headers={})

    def wait_for_timeout(self, milliseconds):
        self.waits.append(milliseconds / 1000)


def opens(files, told=100, **values):
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.patience, visitor.waiting = "http://127.0.0.1:1", 60, set()
    visitor.places, visitor.told = {visitor.base}, [told]
    visitor.page = Files(files, **values)
    visitor.page.visitor, visitor.deadline = visitor, 0
    visitor.context = MagicMock()
    visitor.settle = lambda page: None
    return visitor


def test_a_page_without_its_files_is_opened_again():
    visitor = opens({"/app.js": [200, 429, 429, 200], "/api/me": [401]}, after="30")
    for _ in range(2):
        assert visitor.open("/")
        assert (visitor.status, visitor.app_failed) == (200, False)
    assert (visitor.page.waits, visitor.page.opened) == ([30, 30], 4)
    # This time was for the app, and not for what we do.
    assert visitor.deadline == 60


@pytest.mark.parametrize("status", [502, 503])
def test_a_page_waits_for_a_part_of_the_app_that_still_starts(status):
    visitor = opens({"/api/info": [status, status, status, 200]})
    assert visitor.open("/")
    assert visitor.page.waits == [1, 1, 1]


@pytest.mark.parametrize(
    ("status", "after", "waits"),
    [(503, "", 9), (429, "", 1), (429, "20", 1), (429, "3600", 0), (404, "", 0), (500, "", 0)],
)
def test_a_part_that_never_works_does_not_hold_us_up(status, after, waits):
    # Such as something that is turned off, or that asks another server.
    visitor = opens({"/app.js": [200], "/api/news": [status]}, after=after)
    for _ in range(5):
        assert visitor.open("/")
        assert (visitor.status, visitor.app_failed) == (200, False)
    assert len(visitor.page.waits) == waits


def test_a_page_that_never_gets_its_files_back_is_no_page_of_the_app():
    # What it shows now is an error, and that says nothing about who is logged in.
    visitor = opens({"/app.js": [200, 429]}, after="40")
    visitor.open("/")
    assert not visitor.is_down()
    visitor.open("/")
    assert visitor.is_down()
    assert (visitor.app_failed, visitor.too_many) == (True, True)
    # First the time that every app gets, and then the time for an app that says how long.
    assert visitor.page.waits == [40, 40, 40]
    assert visitor.told == [20]
    visitor.open("/")
    assert visitor.page.waits == [40, 40, 40]


def test_only_what_a_page_loads_from_the_app_itself_counts():
    visitor = opens({"/app.js": [200]})
    for method, url in [("POST", "http://127.0.0.1:1/visits"), ("GET", "http://other.test/a.js")]:
        answer = answer_to(method, 429, {"retry-after": "9"})
        answer.url = url
        visitor.on_response(answer)
    assert not visitor.refused


def loaded(visitor, path, headers, context=None, body=b"a file", page=False):
    """Let the page of this visitor, or of someone else, load a file."""
    answer = answer_to("GET", 200, headers)
    answer.url, answer.body = f"http://127.0.0.1:1{path}", lambda: body
    frame = SimpleNamespace(page=SimpleNamespace(context=context or visitor.context))
    answer.request = MagicMock(url=answer.url, method="GET", frame=frame, response=lambda: answer)
    answer.request.is_navigation_request = lambda: page
    visitor.on_response(answer)
    visitor.on_answer(answer.request)


def asks(visitor, path, handler=None, method="GET"):
    """Return the file that this visitor has already, or None if the request goes to the app."""
    route = MagicMock()
    route.request = SimpleNamespace(url=f"http://127.0.0.1:1{path}", method=method, headers={})
    (handler or visitor.use_kept_file)(route)
    assert route.continue_.called != route.fulfill.called
    return route.fulfill.call_args.kwargs["body"] if route.fulfill.called else None


OLD = "Mon, 05 Jan 2026 10:00:00 GMT"
PUBLIC = {"cache-control": "public, max-age=0", "last-modified": OLD}
LIMITED = {**PUBLIC, "ratelimit-remaining": "80"}


def test_files_for_everyone_are_loaded_once_if_the_app_counts_them():
    visitor = opens({})
    visitor.config = {"not_recorded": "hidden"}
    loaded(visitor, "/app.js", LIMITED)
    assert visitor.context.route.call_count == 1
    loaded(visitor, "/style.css", LIMITED)
    assert visitor.context.route.call_count == 1
    assert asks(visitor, "/app.js") == asks(visitor, "/style.css") == b"a file"
    assert asks(visitor, "/app.js", method="POST") is None
    assert asks(visitor, "/new.js") is None
    # The visitor to compare with can use them too, because that visit is never recorded.
    assert asks(visitor, "/app.js", handler=visitor.keep_out) == b"a file"


@pytest.mark.parametrize(
    "headers",
    [
        {"last-modified": OLD},
        {**PUBLIC, "cache-control": "private, max-age=60"},
        {**PUBLIC, "cache-control": "no-cache"},
        # Made during the run, so it can change again, or be something of ours.
        {**PUBLIC, "last-modified": "Tue, 05 Jan 2100 10:00:00 GMT"},
        {**PUBLIC, "last-modified": "yesterday"},
        {"cache-control": "public, max-age=0"},
    ],
)
def test_a_file_that_can_be_for_one_person_is_always_asked_for(headers):
    visitor = opens({})
    loaded(visitor, "/app.js", LIMITED)
    loaded(visitor, "/me.js", {**headers, "ratelimit-remaining": "80"})
    assert asks(visitor, "/me.js") is None


def test_a_page_is_never_kept():
    # Or the visitor to compare with gets our page, and then it looks as if we are not logged in.
    visitor = opens({})
    loaded(visitor, "/app.js", LIMITED)
    loaded(visitor, "/", LIMITED, page=True)
    assert asks(visitor, "/") is None


def test_a_file_that_is_not_in_the_recording_is_not_kept():
    # Otherwise we would never see that a visitor can open it, and call it a leak later.
    visitor = opens({})
    loaded(visitor, "/app.js", LIMITED)
    loaded(visitor, "/extra.js", LIMITED, context="the visitor to compare with")
    assert asks(visitor, "/extra.js") is None


def test_other_apps_keep_the_cache_of_the_browser():
    visitor = opens({})
    loaded(visitor, "/app.js", PUBLIC)
    loaded(visitor, "/api/me", {"ratelimit-remaining": "80"})  # it only counts what it works for
    assert not visitor.context.route.called


def test_all_visitors_together_have_one_limit_for_long_waits():
    config = {"address": "a", "places": [], "container_ports": {}, "canary": "c", "password": "p"}
    config |= {"given_logins": [], "common_logins": [], "only_given": False}
    visitor = browser.Visitor(MagicMock(), {**config, "network": "172.20.0.0/16"})
    visitor.kept = {"http://a/app.js": {}}
    guest = visitor.someone_else()
    assert guest.told is visitor.told
    # Everything that a new visitor opens has to be in the recording.
    assert not guest.kept
    visitor.start_over(None, "", [])
    assert not visitor.kept


@pytest.mark.parametrize("given", [True, False])
@pytest.mark.parametrize("got_page", [True, False])
def test_too_many_requests_is_a_reason_of_its_own(given, got_page):
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.common_logins, visitor.only_given = [], [], given
    visitor.use_filled_in_login = visitor.logged_in = lambda: False
    visitor.page = SimpleNamespace(url="http://127.0.0.1:1/", frames=[])
    visitor.find = lambda pattern, *_, **__: None
    visitor.fields = visitor.controls = lambda root=None: []

    def create():
        visitor.got_error, visitor.got_page, visitor.too_many = True, got_page, True

    visitor.create_account = create
    if given:
        visitor.given_logins = [("me", "secret")]
        visitor.log_in = lambda *_: create()
    answer = visitor.find_a_way_in()
    assert answer == {"ok": False, "why": "the app said that there were too many requests"}


class WithMenu(Unsteady):
    """The page is only a message, but has a button that opens a menu. `menus` is ours, theirs."""

    def __init__(self, menus):
        super().__init__({"/": ("Too many notes", "password")})
        self.menus, self.opened, self.deadline = menus, set(), time.monotonic() + 60

    def controls(self, page=None):
        number = (page or self.page).number
        info = {"visible": True, "label": "Menu", "menu": True, "href": None}
        return [(info, number)]

    def click(self, control, sends=False):
        self.opened.add(control)
        return True

    def find(self, pattern, page=None, visible=True):
        page = page or self.page
        if page.number in self.opened and pattern.search(self.menus[page.number]):
            return {}, None
        return super().find(pattern, page, visible)


@pytest.mark.parametrize(
    ("menus", "answer"),
    [
        (("Log out", "Help"), True),
        (("Help", "Help"), None),
        (("Log out", "Log out"), None),  # it is there for everyone
    ],
)
def test_a_small_page_can_have_its_logout_in_a_menu(menus, answer):
    visitor = WithMenu(menus)
    visitor.new_context = lambda: SimpleNamespace(
        new_page=lambda: SimpleNamespace(url="", number=1, keyboard=MagicMock()),
        close=lambda: None,
        route=lambda *_: None,
    )
    visitor.page.keyboard = MagicMock()
    assert visitor.logged_in() is answer


class WithLinks(Unsteady):
    """A very small page with these links. The other pages are ours, theirs."""

    def __init__(self, links, pages, ours="Rooms", **answers):
        self.places = {"http://127.0.0.1:1"}
        self.links, self.opened = links, []
        super().__init__({"/": (ours, "password"), **pages}, **answers)

    def controls(self, page=None):
        info = {"visible": True, "menu": False}
        return [
            ({**info, "label": label, "href": urljoin(self.base, address)}, None)
            for label, address in self.links.items()
        ]

    def open(self, address, page=None):
        address = address.removeprefix(self.base)
        self.opened.append(address)
        return super().open(address, page)


@pytest.mark.parametrize(
    ("page", "answer"),
    [
        (("Kitchen", "password"), True),
        (("Kitchen", "Sign in"), True),
        # Everyone sees this, or a login page, or we get the same message on every page.
        (("Help", "Help"), None),
        (("password", "password"), None),
        (("Rooms", "password"), None),
        # We still have to log in there, and only the words around that button are different.
        (("Unknown name, Log in", "Welcome, Log in"), None),
        # This page is different for a visitor, but doesn't ask to log in.
        (("Welcome back", "Welcome"), None),
        # Nothing is loaded.
        (("", "password"), None),
    ],
)
def test_a_link_to_a_private_page_proves_that_we_are_in(page, answer):
    visitor = WithLinks({"Kitchen": "/kitchen"}, {"/kitchen": page})
    assert visitor.logged_in() is answer
    if answer:  # the next step starts where it always did
        assert visitor.page.url == "http://127.0.0.1:1/"


@pytest.mark.parametrize("status", [0, 403, 404, 429, 500])
def test_a_link_that_does_not_work_proves_nothing(status):
    visitor = WithLinks({"Kitchen": "/kitchen"}, {"/kitchen": ("Kitchen", "password")})
    opened = visitor.open

    def open_and_fail(address, page=None):
        opened(address, page)
        if visitor.opened[-1] == "/kitchen" and not page:
            visitor.status = status
        return True

    visitor.open = open_and_fail
    assert visitor.logged_in() is None


@pytest.mark.parametrize(
    ("theirs", "ours", "answer"),
    [
        (401, "Kitchen", True),
        (403, "Kitchen", True),
        # The app blocks us, and says so on every page. Only a new visitor gets an error there.
        (401, "Rooms", None),
        (403, "Rooms", None),
        # These don't say that you have to log in.
        (0, "Kitchen", None),
        (200, "Kitchen", None),
        (404, "Kitchen", None),
        (429, "Kitchen", None),
        (500, "Kitchen", None),
    ],
)
def test_a_visitor_can_be_refused_without_a_login_page(theirs, ours, answer):
    visitor = WithLinks({"Kitchen": "/kitchen"}, {"/kitchen": (ours, "Unauthorized")})
    opened = visitor.open

    def open_and_refuse(address, page=None):
        opened(address, page)
        if visitor.opened[-1] == "/kitchen" and page:
            visitor.status = theirs
        return True

    visitor.open = open_and_refuse
    visitor.to_click = 1
    assert visitor.logged_in() is answer


@pytest.mark.parametrize(
    ("label", "address", "followed"),
    [
        ("Kitchen", "/a", True),
        ("Delete", "/a", False),
        ("Gone", "/delete/1", False),
        ("Bye", "/logout", False),
        ("Elsewhere", "https://app.example.com/a", False),
    ],
)
def test_we_never_follow_a_link_that_does_something(label, address, followed):
    visitor = WithLinks({label: address}, {address: ("Kitchen", "password")})
    assert visitor.logged_in() is (followed or None)
    assert (address in visitor.opened) is followed


@pytest.mark.parametrize("submit", [True, False])
def test_only_the_logout_itself_tries_buttons_without_a_name(submit):
    visitor = WithMenu(("Log out", "Help"))
    visitor.page.keyboard = MagicMock()
    info = {"visible": True, "label": "", "menu": False, "href": None, "submit": submit}
    visitor.controls = lambda page=None: [(info, 0)]
    assert not visitor.find_log_out()
    assert not visitor.opened
    assert visitor.find_log_out(nameless=True)


@pytest.mark.parametrize(
    ("hint", "clicked"),
    [
        ("show add", True),
        ("plus", True),
        ("create note", True),
        ("notitie toevoegen", True),
        # Unknown icon buttons or dangerous/logout hints are never clicked.
        ("", False),
        ("trash", False),
        ("delete item", False),
        ("add to trash", False),
        ("/delete", False),
        ("/logout", False),
        ("sign out", False),
        # A plus that is turned is a cross, and one clue for something else is enough.
        ("plus rotate 45", False),
        ("plus minus", False),
        ("add x", False),
        ("closeDialog plus", False),
    ],
)
def test_icon_only_add_button_is_clicked_only_when_safe_and_recognised(hint, clicked):
    pressed = []
    visitor = object.__new__(browser.Visitor)
    visitor.base, visitor.places = "http://127.0.0.1:1", {"http://127.0.0.1:1"}
    visitor.tried, visitor.made, visitor.deadline = set(), 0, float("inf")
    visitor.old_labels = set()
    visitor.page = SimpleNamespace(
        url="http://127.0.0.1:1/notes",
        locator=lambda _: SimpleNamespace(count=lambda: 0),
    )
    info = control("", submit=False) | {"hint": hint}
    visitor.controls = lambda root=None: [(info, "btn")]
    visitor.use_forms = visitor.use_loose_files = lambda *_, **__: None
    visitor.click = lambda c, sends=False: pressed.append(c) or True
    visitor.create_things("http://127.0.0.1:1/notes")
    assert bool(pressed) is clicked


def test_icon_only_logout_button_is_found_and_dangerous_icons_are_skipped():
    visitor = page_with(
        "/notes",
        controls=[
            control("", submit=True) | {"hint": "/delete"},
            control("", submit=True) | {"hint": "/logout"},
        ],
    )
    found = visitor.find(browser.LOG_OUT)
    assert found is not None and found[0]["hint"] == "/logout"
    # Even in nameless logout search, a button with a dangerous hint is never clicked.
    clicked = []
    visitor2 = WithMenu(("Log out", "Help"))
    visitor2.page.keyboard = MagicMock()
    danger = {"visible": True, "label": "", "hint": "trash", "menu": False, "href": None}
    visitor2.controls = lambda page=None: [(danger, "del")]
    visitor2.click = lambda c, sends=False: clicked.append(c) or True
    assert not visitor2.find_log_out(nameless=True)
    assert clicked == []


def icon(hint, href=None, menu=False):
    return control("", href=href, menu=menu) | {"hint": hint}


@pytest.mark.parametrize(
    ("hint", "clicked"),
    [
        ("user", True),
        ("user circle", True),
        ("open menu", True),
        ("user minus", False),
        ("userMinus", False),
        ("user x", False),
        ("user slash", False),
        ("user plus", False),
        ("remove user", False),
        ("close menu", False),
    ],
)
def test_only_an_icon_that_is_clearly_a_menu_is_opened_to_see_if_we_are_in(hint, clicked):
    visitor = WithMenu(("Log out", "Help"))
    visitor.page.keyboard = MagicMock()
    visitor.controls = lambda page=None: [(icon(hint), 0)]
    assert bool(visitor.find_log_out()) is clicked
    assert bool(visitor.opened) is clicked


def test_an_icon_that_seems_to_close_something_is_the_last_one_to_try():
    visitor, clicked = WithMenu(("Help", "Help")), []
    visitor.page.keyboard = MagicMock()
    icons = icon("close poll"), icon("trash"), icon("avatar"), icon("block user", menu=True)
    visitor.controls = lambda page=None: [(info, info["hint"]) for info in icons]
    visitor.click = lambda c, sends=False: clicked.append(c) or True
    assert not visitor.find_log_out(nameless=True)
    assert clicked == ["avatar", "block user", "close poll"]


def test_an_icon_only_counts_after_everything_with_words():
    link = control("Join", href="http://127.0.0.1:1/register")
    visitor = page_with(controls=[icon("register device"), icon("close login"), link])
    assert visitor.find(browser.SIGN_UP)[0] is link
    assert visitor.find(browser.LOG_IN) is None
    visitor.controls = lambda root=None: [(icon("register device"), None)]
    assert visitor.find(browser.SIGN_UP)
    assert not visitor.find(browser.SIGN_UP, icons=False)


@pytest.mark.parametrize("hint", ["close poll", "close", "dismiss", "later"])
def test_an_icon_is_never_clicked_to_close_a_message(hint):
    visitor, clicked = page_with(controls=[icon(hint)]), []
    visitor.click = lambda c, sends=False: clicked.append(c) or True
    visitor.clear_the_way()
    assert clicked == []


def with_menus(menus, links=()):
    """Return a visitor of a page with these menus, and what they clicked on.

    `menus`: a button, and the links that are only there after a click on it. A second click takes
    them away again. `links`: what is always there.
    """
    visitor, clicked = sees(control(""))
    visitor.canary, visitor.menu_links, opened = CANARY, (), []
    visitor.page.url = visitor.base + "/"

    def open_page(address):
        visitor.page.url, opened[:] = address, []
        return True

    def click(info, sends=False):
        clicked.append(info["label"] or info["hint"])
        opened.remove(info["place"]) if info["place"] in opened else opened.append(info["place"])
        return True

    def controls(root=None):
        shown = [info for info, _ in menus]
        shown += [link for info, new in menus if info["place"] in opened for link in new]
        return [(info, info) for info in [*shown, *links]]

    visitor.open, visitor.click, visitor.controls = open_page, click, controls
    return visitor, clicked


def opener(label, hint="", **values):
    return control(label) | {"menu": True, "hint": hint, "place": label + hint, **values}


def to(path, label=""):
    return control(label or path, href=f"http://127.0.0.1:1{path}") | {"place": path}


def test_the_parts_in_a_closed_main_menu_come_first():
    apps = opener("Open apps menu"), [to("/apps/files"), to("/apps/calendar")]
    mine = opener("me"), [to("/settings/look"), to("/users/me", "View profile"), to("/news")]
    visitor, clicked = with_menus([mine, apps], links=[to("/about")])
    first = visitor.open_menus()
    assert clicked == ["Open apps menu", "me"]
    paths = [link.removeprefix(visitor.base) for link in first]
    assert paths == ["/apps/files", "/apps/calendar", "/news"]
    # Settings are for later, but not lost.
    later = [link.removeprefix(visitor.base) for link in visitor.menu_links]
    assert later == ["/settings/look", "/users/me"]


@pytest.mark.parametrize(
    ("button", "pressed"),
    [
        (opener("Apps"), True),
        (control("Menu") | {"place": "nav"}, True),
        (control("", menu=False) | {"hint": "icon hamburger", "place": "nav"}, True),
        (control("") | {"hint": "three dots", "place": "nav"}, False),  # we don't know this icon
        (control("Vote") | {"place": "main"}, False),
        (opener("", "close menu"), False),
        (opener("Delete all"), False),
        (opener("", "menu trash"), False),
        (opener("Log out"), False),
        (opener("Add"), False),  # `press_add` does that
        (opener("Menu", visible=False), False),
        (opener("Menu", submit=True, form=0), False),
        (opener("Menu", href="http://127.0.0.1:1/menu"), False),  # this is a page
    ],
)
def test_only_a_button_that_opens_a_menu_is_pressed_to_find_pages(button, pressed):
    visitor, clicked = with_menus([(button, [to("/files")])])
    assert bool(visitor.open_menus()) is pressed
    assert bool(clicked) is pressed


def test_a_menu_behind_a_welcome_message_is_opened_too():
    visitor, clicked = with_menus([(opener("Menu"), [to("/files")]), (opener("Mine"), [])])
    click, controls = visitor.click, visitor.controls
    visitor.controls = lambda root=None: [
        (info, SimpleNamespace(evaluate=lambda _, info=info: click(info))) for info, _ in controls()
    ]
    visitor.click, visitor.settle = lambda button: False, lambda: None
    assert visitor.open_menus() == ["http://127.0.0.1:1/files"]
    assert clicked == ["Menu", "Mine"]


def test_a_menu_that_was_open_is_opened_again():
    visitor, clicked = with_menus([(opener("Menu"), [to("/files")])])
    visitor.click(visitor.controls()[0][0])  # some pages start with their menu open
    assert visitor.open_menus() == []
    assert visitor.links() == ["http://127.0.0.1:1/files"]


def test_a_list_with_a_menu_on_every_line_is_not_opened_line_by_line():
    row = opener("Actions") | {"place": "li"}
    others = [(opener(f"Menu {n}"), []) for n in "abcdefghijklmnop"]
    assert with_menus([(row, [])] * 9)[0].open_menus() == []
    visitor, clicked = with_menus([*[(row, [])] * 9, *others])
    visitor.open_menus()
    assert len(clicked) == 8
    assert clicked.count("Actions") <= 1


def test_send_button_and_links_refuse_dangerous_icon_hints():
    visitor = page_with(
        "/notes",
        controls=[
            control("", submit=True) | {"hint": "/delete", "index": 0},
            control("", submit=True) | {"hint": "/logout", "index": 1},
            control("", submit=True) | {"hint": "/note", "index": 2},
            control("", href="http://127.0.0.1:1/item/1") | {"hint": "trash", "index": 3},
            control("", href="http://127.0.0.1:1/item/2") | {"hint": "open", "index": 4},
        ],
    )
    visitor.old_labels, visitor.canary = set(), "c"
    visitor.in_setup = lambda: False
    visitor.controls = lambda root=None: [
        (info, info["hint"])
        for info in [
            control("", submit=True) | {"hint": "/delete", "index": 0},
            control("", submit=True) | {"hint": "/logout", "index": 1},
            control("", submit=True) | {"hint": "/note", "index": 2},
            control("", href="http://127.0.0.1:1/item/1") | {"hint": "trash", "index": 3},
            control("", href="http://127.0.0.1:1/item/2") | {"hint": "open", "index": 4},
        ]
    ]
    assert visitor.send_button(None) == "/note"
    assert visitor.links() == ["http://127.0.0.1:1/item/2"]


@pytest.mark.parametrize(
    "hint", ["/archive/new", "box archive", "lucide blocks", "trash", "/logout", "close"]
)
def test_the_words_on_a_button_count_more_than_its_icon(hint):
    save = control("Save", submit=True) | {"hint": hint, "index": 0}
    link = control("Documents", href="http://127.0.0.1:1/documents") | {"hint": hint, "index": 1}
    new = control("New note") | {"hint": hint, "index": 2}
    visitor = page_with("/notes", controls=[save, link, new])
    visitor.canary, visitor.in_setup = "c", lambda: False
    visitor.old_labels, visitor.tried, visitor.deadline = set(), set(), float("inf")
    visitor.made, clicked = 0, []
    visitor.controls = lambda root=None: [(info, info["label"]) for info in (save, link, new)]
    visitor.page.locator = lambda _: SimpleNamespace(count=lambda: 0)
    visitor.click = lambda c, sends=False: clicked.append(c) or True
    visitor.use_forms = visitor.use_loose_files = lambda *_, **__: None
    assert visitor.send_button(None) == "Save"
    assert visitor.links() == ["http://127.0.0.1:1/documents"]
    visitor.create_things(visitor.page.url)
    assert clicked == ["New note"]


@pytest.mark.parametrize(
    ("happens", "made"),
    [
        ("nothing", 0),  # such as a form without a button that we may press
        ("a question", 0),
        ("a request", 1),
        ("a message", 1),  # over a live connection
        ("another page", 1),  # the form sends with GET
    ],
)
def test_only_a_form_that_was_really_sent_counts(happens, made):
    visitor = page_with("/notes", fields=[field("title")])
    form = SimpleNamespace(count=lambda: 1, nth=lambda index: "form")
    nothing = SimpleNamespace(count=lambda: 0)
    visitor.page.locator = lambda selector: form if selector == "form" else nothing
    visitor.tried, visitor.deadline, visitor.canary, visitor.made = set(), float("inf"), "c", 0
    visitor.endless, visitor.waiting = set(), MagicMock()
    visitor.set_files = lambda root, picture: None
    visitor.fill = lambda root, text: 1
    visitor.open = lambda address: True
    visitor.wrote = True  # from an earlier form

    def send(root):
        if happens in ("a question", "a request"):
            method = "POST" if happens == "a request" else "GET"
            visitor.on_request(SimpleNamespace(url=visitor.base + "/notes", method=method))
        if happens == "a message":
            visitor.on_frame("text")
        if happens == "another page":
            visitor.page.url += "?title=c"
        return True

    visitor.send = send
    visitor.use_forms(visitor.page.url)
    assert visitor.made == made


@pytest.mark.parametrize(
    ("hint", "pressed"),
    [
        ("check /archive/new", True),
        ("box archive", True),
        ("blocks", True),
        ("clear all", True),
        ("trash", False),
        ("trash /archive/new", False),
        ("/notes/delete", False),
        ("prullenbak", False),
        ("Kontolöschung", False),
    ],
)
def test_only_an_icon_that_removes_something_is_no_button_for_our_form(hint, pressed):
    href = "http://127.0.0.1:1/documents"
    send = control("", submit=True) | {"hint": hint, "index": 0}
    link = icon(hint, href=href)
    visitor = page_with("/notes", controls=[send, link])
    visitor.old_labels, visitor.canary, visitor.in_setup = set(), "c", lambda: False
    visitor.controls = lambda root=None: [(send, "send"), (link, "link")]
    assert visitor.send_button(None) == ("send" if pressed else None)
    assert visitor.links() == ([href] if pressed else [])
    # Words on it, or the address of a link, still have to be harmless.
    send["label"], link["href"] = "Archive", "http://127.0.0.1:1/archive"
    assert visitor.send_button(None) is None
    assert visitor.links() == []


ABOUT_LOGINS = [
    "Sign in history",
    "Login settings",
    "Sign-in & security",
    "Login page",
    "Last login: today",
    "Log in as another user",
]


@pytest.mark.parametrize("label", ABOUT_LOGINS)
@pytest.mark.parametrize("landed", [None, "/"])
def test_a_link_about_logins_does_not_mean_that_we_are_out(label, landed):
    # This is a normal page, with enough to click on. A link proves that we are in.
    links = {name: "/kitchen" for name in ("Kitchen", "Garden", "Attic", "Hall", label)}
    pages = {"/": (f"Rooms, {label}", "Welcome, Log in")}
    # The menu with that link can be on every page.
    private = {"/kitchen": (f"Kitchen, {label}", "password, Log in")}
    assert WithLinks(links, pages | private).logged_in(landed) is True
    # Without any proof, we don't know. And that is not a "no".
    public = {"/kitchen": ("Kitchen", "Kitchen")}
    assert WithLinks(links, pages | public).logged_in(landed) is None


@pytest.mark.parametrize("landed", [None, "/"])
@pytest.mark.parametrize("to_click", [2, 9])
@pytest.mark.parametrize("ours", ["Welcome, Wrong password, Log in", "Welcome admin, Log in"])
def test_who_still_gets_the_same_login_button_is_out(ours, to_click, landed):
    visitor = Unsteady({"/": (ours, "Welcome, Log in")})
    visitor.to_click = to_click
    assert visitor.logged_in(landed) is False


@pytest.mark.parametrize("landed", [None, "/"])
@pytest.mark.parametrize(
    ("ours", "theirs", "expected"),
    [
        ("Willkommen, Falsches Passwort, Anmelden", "Willkommen, Anmelden", False),
        ("Meine Notizen", "Willkommen, Anmelden", True),
        ("Welkom, Fout wachtwoord, Inloggen", "Welkom, Inloggen", False),
        ("Bienvenue, Erreur, Se connecter", "Bienvenue, Se connecter", False),
        ("Bienvenido, Error, Iniciar sesión", "Bienvenido, Iniciar sesión", False),
    ],
)
def test_a_start_page_with_anmelden_is_recognised_when_out_or_in(ours, theirs, expected, landed):
    visitor = Unsteady({"/": (ours, theirs)})
    assert visitor.logged_in(landed) is expected


@pytest.mark.parametrize("landed", [None, "/"])
@pytest.mark.parametrize(
    ("ours", "theirs", "expected"),
    [
        # "Anmeldung zum Sommerfest" / "Aanmelden voor het zomerfeest" in the menu for everyone
        # must not block a working login, and a refused login must still be False.
        (
            "Meine Notizen, Anmeldung zum Sommerfest",
            "password, Anmeldung zum Sommerfest",
            True,
        ),
        (
            "Meine Notizen, Anmeldung zum Sommerfest",
            "Willkommen, Anmelden, Anmeldung zum Sommerfest",
            True,
        ),
        (
            "Falsches Passwort, Anmelden, Anmeldung zum Sommerfest",
            "Willkommen, Anmelden, Anmeldung zum Sommerfest",
            False,
        ),
        (
            "Mijn notities, Aanmelden voor het zomerfeest",
            "password, Aanmelden voor het zomerfeest",
            True,
        ),
        (
            "Fout wachtwoord, Inloggen, Aanmelden voor het zomerfeest",
            "Welkom, Inloggen, Aanmelden voor het zomerfeest",
            False,
        ),
    ],
)
def test_event_registration_menu_item_never_blocks_login(ours, theirs, expected, landed):
    visitor = Unsteady({"/": (ours, theirs)})
    assert visitor.logged_in(landed) is expected


@pytest.mark.parametrize("landed", [None, "/"])
def test_a_login_link_for_everyone_does_not_mean_that_we_are_out(landed):
    # "Login help" is at the bottom of every page. Only a visitor also gets "Log in".
    links = dict.fromkeys(("Kitchen", "Garden", "Attic", "Hall", "Login help"), "/kitchen")
    private = {"/kitchen": ("Kitchen, Login help", "password, Log in, Login help")}
    start = {"/": ("Rooms, Login help", "Welcome, Log in, Login help")}
    assert WithLinks(links, start | private).logged_in(landed) is True
    # After a refused login, we still get both.
    start = {"/": ("Unknown name, Log in, Login help", "Welcome, Log in, Login help")}
    assert WithLinks(links, start | private).logged_in(landed) is False


def test_a_refused_login_costs_no_extra_visits():
    # Most logins that we try are refused, and an app can block who asks too much.
    links = dict.fromkeys(("Kitchen", "Garden", "Attic", "Hall", "Log in"), "/kitchen")
    visitor = WithLinks(links, {"/": ("Welcome admin, Log in", "Welcome, Log in")})
    assert visitor.logged_in() is False
    assert visitor.opened == ["/", "/", "/"]  # the first one is of this stand-in


def test_who_can_only_log_in_is_out():
    visitor = Unsteady({"/sorry": ("That did not work, Log in again", "password, Sign in")})
    visitor.to_click = 1
    assert visitor.logged_in("/sorry") is False
    visitor.to_click = 2  # there is something else, and we don't know what that means
    assert visitor.logged_in("/sorry") is None


@pytest.mark.parametrize(
    ("name", "theirs", "answer"),
    [
        ("title", "password", True),  # a small setup page after the first login
        ("setup token", "password", None),  # we have to prove something first
        ("name", "name", None),  # the login form, in another language
    ],
)
def test_a_message_has_nothing_new_to_fill_in(name, theirs, answer):
    visitor = Unsteady({"/": ("Almost done", "password")})
    visitor.to_click = 1
    visitor.fields = lambda page=None: [
        ({"visible": True, "kind": "text", "name": theirs if page and page.number else name}, None)
    ]
    assert visitor.logged_in() is answer


def test_a_start_page_that_changes_is_not_a_no():
    # Nothing on it tells who we are. After the login we came back here, without the form.
    visitor = Unsteady({"/": ("Tip: cats", "Tip: dogs")})
    assert visitor.got_in() is False
    assert visitor.unclear
    # But if we got the login form again, then the login was refused.
    visitor = Unsteady({"/": ("Tip: cats", "Tip: dogs"), "/login": LOGIN_PAGE})
    visitor.page.url = visitor.base + "/login"
    assert visitor.got_in() is False
    assert not visitor.unclear


def test_an_error_page_of_the_browser_is_not_where_we_ended_up():
    # The connection was lost right after the login, but the start page shows the login form.
    lost = "chrome-error://chromewebdata/"
    visitor = Compared("/", {"/": LOGIN_PAGE, lost: ("This site can't be reached", "")})
    visitor.page.url = lost
    visitor.logged_in = lambda landed=None: None if landed else False
    assert visitor.got_in() is False
    assert not visitor.unclear


def test_an_app_that_keeps_failing_is_not_called_unclear():
    # Then there is a better reason to give.
    visitor = Compared("/", {"/": LOGIN_PAGE})
    visitor.app_failed, visitor.logged_in = True, lambda: None
    assert visitor.got_in() is False
    assert not visitor.unclear


def test_a_menu_that_leads_to_another_page_proves_nothing():
    visitor = WithMenu(("Log out", "Help"))
    visitor.pages["/other"] = ("Log out", "Log out")
    visitor.new_context = lambda: SimpleNamespace(
        new_page=lambda: SimpleNamespace(url="", number=1, keyboard=MagicMock()),
        close=lambda: None,
        route=lambda *_: None,
    )

    def leave_the_page(control, sends=False):
        if not control:
            visitor.page.url = visitor.base + "/other"
        return True

    visitor.click = leave_the_page
    visitor.page.keyboard = MagicMock()
    assert visitor.logged_in() is None


@pytest.mark.parametrize("works", [True, False])
def test_the_name_of_a_login_can_be_on_its_menu(works):
    visitor = FakePages(form("user", "password"))
    seen = []

    def got_in():
        seen.append(visitor.known_as())
        return works

    visitor.got_in = got_in
    assert visitor.log_in("admin", "admin") is works
    assert seen == [["admin"]]
    assert visitor.known_as() == (["admin"] if works else [])


@pytest.mark.parametrize(
    ("landed", "home", "there", "answer", "unclear"),
    [
        ("/desk", False, True, True, False),
        ("/desk", None, True, True, False),
        ("/desk", False, None, False, True),
        ("/desk", None, False, False, True),
        ("/desk", False, False, False, False),
        ("/", None, None, False, True),
        ("/", False, None, False, True),
        ("/", False, False, False, False),
        ("/", True, None, True, False),
    ],
)
def test_getting_in_remembers_that_we_could_not_tell(landed, home, there, answer, unclear):
    visitor = Compared(landed, {"/desk": ("My rooms", "")})
    visitor.logged_in = lambda landed=None: there if landed else home
    assert visitor.got_in() is answer
    assert visitor.unclear is unclear


@pytest.mark.parametrize(
    ("logged_in", "why"),
    [
        (False, None),
        (True, "the app still showed private pages after the logout button"),
        (None, "the app gave no normal page after the logout button"),
    ],
)
def test_a_logout_that_we_can_not_see_is_not_tested(logged_in, why):
    visitor = object.__new__(browser.Visitor)
    visitor.open = visitor.click = lambda *_: True
    visitor.base, visitor.places = "http://127.0.0.1:1", {"http://127.0.0.1:1"}
    visitor.waiting, visitor.endless = MagicMock(), set()
    # The app really gets the request to log out.
    logout = SimpleNamespace(url="http://127.0.0.1:1/logout", method="POST")
    visitor.click = lambda *_: visitor.on_request(logout) or True
    visitor.clear_the_way = lambda: None
    visitor.page = SimpleNamespace(locator=lambda _: "dialog")
    visitor.user, visitor.email, visitor.names = "me", "me@example.com", []
    visitor.find = lambda pattern, root=None: None if root == "dialog" else ({}, None)
    visitor.logged_in = lambda: logged_in
    answer = visitor.leave()
    assert (answer["ok"], answer.get("why")) == (not why, why)


def test_the_words_in_an_open_menu_are_not_those_of_the_menu():
    menu = control("Account Profile Log out", menu=True) | {"own": "Account"}
    link = control("Log out", href="http://127.0.0.1:1/logout")
    visitor = page_with(controls=[menu, link])
    assert visitor.find_log_out()[0] is link
    # But we still see that something in there is dangerous.
    menu = control("More Delete account", menu=True) | {"own": "More"}
    assert page_with(controls=[menu]).find(browser.DANGER) is None
    assert browser.DANGER.search(browser.name_of(menu))


@pytest.mark.parametrize(
    ("method", "path", "asked"),
    [
        ("GET", "/logout", True),
        ("POST", "/api/auth/signout", True),
        ("DELETE", "/api/session", True),
        ("DELETE", "/api/login", True),
        ("DELETE", "/api/tokens/current", True),
        ("DELETE", "/api/notes/1", False),
        ("DELETE", "/api/authors/1", False),
        ("GET", "/api/session", False),
        ("GET", "/icons/logout.svg", False),
    ],
)
def test_a_request_to_log_out_is_recognised(method, path, asked):
    visitor = page_with()
    visitor.waiting, visitor.endless = MagicMock(), set()
    visitor.on_request(SimpleNamespace(url=visitor.base + path, method=method))
    assert visitor.asked_out is asked


HIDDEN = "http://127.0.0.1:1/logout"


@pytest.mark.parametrize(
    ("hidden", "logged_in", "opened", "why"),
    [
        # The button did nothing, but the link behind it does.
        (HIDDEN, [True, False], [HIDDEN], None),
        (HIDDEN, [None, False], [HIDDEN], None),
        (HIDDEN, [True, True], [HIDDEN], "the app still showed private pages after the logout"),
        # The app never got a request to log out, so we can't say that it ignored one.
        (None, [True], [], "we could not log out"),
        ("http://127.0.0.1:1/home", [True, True], ["http://127.0.0.1:1/home"], "we could not log"),
        # It worked, so there is no reason to try again.
        (HIDDEN, [False], [], None),
    ],
)
def test_a_logout_button_that_does_nothing(hidden, logged_in, opened, why):
    visitor = page_with(controls=[control("Log out")])
    visitor.waiting, visitor.endless = MagicMock(), set()
    visitor.start = "http://127.0.0.1:1/"
    there = [(control("Log out"), None)]
    there += [(control("Log out", href=hidden, visible=False), None)] if hidden else []
    visitor.controls = lambda root=None: [] if root == "dialog" else there
    went = []

    def go(address):
        went.append(address)
        return visitor.on_request(SimpleNamespace(url=address, method="GET")) or True

    visitor.open, visitor.click = go, lambda *_: True
    visitor.clear_the_way = lambda: None
    visitor.page.locator = lambda _: "dialog"
    visitor.user, visitor.email, visitor.names = "me", "me@example.com", []
    visitor.logged_in = lambda: logged_in.pop(0)
    answer = visitor.leave()
    assert [address for address in went if address != visitor.start] == opened
    assert answer["ok"] is (why is None)
    assert (answer.get("why") or "").startswith(why or "")
    assert not logged_in


@pytest.mark.parametrize(
    ("landed", "pages", "home"),
    [
        # The start page is the same for everyone, but the next page is only for us.
        ("/desk", {"/desk": ("My rooms", "password")}, "/desk"),
        ("/desk", {"/desk": ("My rooms", "Sign in with a link")}, "/desk"),
        ("/desk", {"/desk": ("Log out", "Welcome")}, "/desk"),
        # Where you can log out, a password field is for something else.
        ("/desk", {"/desk": ("Log out, password", "password")}, "/desk"),
        ("/", {"/": ("Log out, password", "password")}, "/"),
        # But the app can want a new password before it shows anything.
        ("/change", {"/change": ("Log out, password, new password", "password")}, None),
        # Some pages always have a hidden button to log out.
        ("/login", {"/login": ("Log out, password, hello", "Log out, password")}, None),
        # The start page already shows enough.
        ("/desk", {"/": ("Log out", "Sign in"), "/desk": ("My rooms", "password")}, "/"),
        # We are still at the login page, or at a page that everyone can see.
        ("/login", {"/login": ("password", "password")}, None),
        ("/help", {"/help": ("Read more", "Read more")}, None),
        # A page about a wrong password can also be only for us.
        ("/sorry", {"/sorry": ("Back to log in", "password")}, None),
        ("/sorry", {"/sorry": ("Something went wrong", "Welcome")}, None),
    ],
)
def test_where_we_end_up_shows_if_we_got_in(landed, pages, home):
    visitor = Compared(landed, pages)
    assert visitor.got_in() == bool(home)
    assert visitor.home == (home or "/")


@pytest.mark.parametrize(
    ("address", "ours"),
    [
        ("http://localhost:3000/", True),
        ("http://127.0.0.1:8000/api?x=http://web:8000", True),
        ("http://web:8000/", False),
        ("http://localhost:9000/", False),
        ("http://localhost:3000.evil.example/", False),
        ("http://localhost:3000@evil.example/", False),
    ],
)
def test_only_our_proxy_sees_which_visit_is_not_recorded(address, ours):
    visitor = object.__new__(browser.Visitor)
    visitor.places = {"http://localhost:3000", "http://127.0.0.1:8000"}
    visitor.config = {"not_recorded": "hidden"}
    sent = {}
    request = SimpleNamespace(url=address, headers={"accept": "text/html"})
    visitor.keep_out(
        SimpleNamespace(request=request, continue_=lambda **values: sent.update(values))
    )
    expected = {"accept": "text/html", "X-Unlatched-Replay": "hidden"}
    assert sent == ({"headers": expected} if ours else {})


# --- Someone without an account ---------------------------------------------


def visitor_with(*others):
    """The first visitor, who already has an account. `others` come after, one at a time."""
    others = list(others)
    visitor = object.__new__(browser.Visitor)
    visitor.common_logins = [("admin", "admin"), ("admin", "changeme")]
    visitor.someone_else = lambda: others.pop(0)
    return visitor


looked = []  # who looked around in the app, by their sign-up page


def other(
    how=None,
    sign_up_page="/signup",
    login_page="/login",
    logins=(),
    accepts_all=False,
    saw_captcha=False,
):
    return SimpleNamespace(
        user="guest",
        password="made up",
        sign_up_page=sign_up_page,
        login_page=login_page,
        create_account=lambda: how,
        app_failed=False,
        too_many=False,
        judged=True,
        unclear=False,
        saw_captcha=saw_captcha,
        go_to_login=lambda: bool(login_page),
        log_in=lambda user, password: accepts_all or (user, password) in logins,
        look_around=lambda: looked.append(sign_up_page),
        time_left=lambda: True,
        context=SimpleNamespace(close=lambda: None),
    )


def test_second_account_reports_captcha_when_refused():
    answer = visitor_with(other(saw_captcha=True)).second_account()
    assert answer["no_sign_up"] == f"not tested: {browser.CAPTCHA}"


def test_a_second_account_looks_around():
    looked.clear()
    answer = visitor_with(other(how="created an account", sign_up_page="/join")).second_account()
    assert answer["ok"]
    assert answer["sign_up"] == "a second visitor could create an account"
    assert answer["sign_up_page"] == "/join"
    assert not answer["no_sign_up"]
    assert looked == ["/join"]


def test_without_a_second_account_nobody_looks_around():
    looked.clear()
    answer = visitor_with(other()).second_account()
    assert answer["ok"]
    assert not answer["sign_up"]
    assert answer["no_sign_up"] == "could not create a second account"
    assert looked == []


def test_the_second_account_only_opens_pages():
    visitor = object.__new__(browser.Visitor)
    visitor.page = SimpleNamespace(url="http://127.0.0.1:1/home")
    visitor.open = lambda address: True
    visitor.finish_setup = visitor.clear_the_way = lambda: None
    visitor.open_menus = list
    visits = []
    visitor.visit_pages = lambda queue, create, limit: visits.append((queue, create))
    visitor.look_around()
    assert visits == [(["http://127.0.0.1:1/home"], False)]


def test_the_second_account_opens_what_is_in_the_menus_too():
    visitor, clicked = with_menus([(opener("Apps"), [to("/plans"), to("/settings/look")])])
    visitor.home = visitor.page.url
    visitor.finish_setup = visitor.clear_the_way = lambda: None
    visits = []
    visitor.visit_pages = lambda queue, create, limit: visits.append((queue, create))
    visitor.look_around()
    assert clicked == ["Apps"]
    assert visits == [([visitor.home, "http://127.0.0.1:1/plans"], False)]
    # The settings come later, as for the first account.
    assert visitor.menu_links == ["http://127.0.0.1:1/settings/look"]


def test_a_visitor_opens_what_is_in_the_menus_last():
    # The start page has to stay as it is until we looked for the login, and the menus may not take
    # the time or the place of a page that has a normal link.
    menus = [(opener("Menu"), [to("/about"), to("/help"), to("/settings/look")])]
    visitor, clicked = with_menus(menus, links=[to("/help"), to("/news")])
    visitor.page.title = lambda: "Memo"
    visitor.find = lambda *_, **__: clicked.append("looked for a login")
    visits = []

    def visit(queue, create, limit, skip=()):
        clicked.append("pages")
        visits.append([link.removeprefix(visitor.base) for link in queue if link not in skip])
        return list(dict.fromkeys(queue))

    visitor.visit_pages = visit
    assert visitor.before()["ok"]
    assert clicked == ["looked for a login"] * 2 + ["pages", "Menu", "pages"]
    assert list(dict.fromkeys(visits[0])) == ["/help", "/news"]
    assert visits[1] == ["/about", "/settings/look"]


def test_pages_that_were_opened_before_can_be_skipped():
    visitor = Linked(["/a", "/b"])
    assert visitor.visit_pages(["http://a/b"], create=False, limit=9, skip=["http://a/a"]) == [
        "http://a/b"
    ]


def test_a_stranger_who_gets_nowhere():
    answer = visitor_with(other()).stranger()
    assert answer["ok"]
    assert not answer["login"]
    assert answer["tried"] == 2
    # Nothing about signing up, because that was tried before.
    assert "sign_up" not in answer


def test_a_stranger_with_a_well_known_login():
    known = other(logins=[("admin", "changeme")])
    answer = visitor_with(known, other()).stranger()
    assert answer["login"] == "admin / changeme"
    assert "sign_up" not in answer


def test_a_made_up_login_gets_a_second_try_if_the_app_failed():
    everyone = other(accepts_all=True)
    log_in, tries = everyone.log_in, []

    def fail_once(*login):
        tries.append(login)
        everyone.app_failed = len(tries) == 1
        return not everyone.app_failed and log_in(*login)

    everyone.log_in = fail_once
    answer = visitor_with(other(accepts_all=True), everyone).stranger()
    assert not answer["login"]
    assert answer["no_login"] == "every name and password works"


def test_an_app_that_accepts_every_login_has_no_well_known_one():
    # Some apps make an account for every new name. Then `admin` is nothing special.
    everyone = [other(accepts_all=True) for _ in range(2)]
    answer = visitor_with(*everyone).stranger()
    assert not answer["login"]
    assert answer["sign_up"] == "a made-up name and password got in"
    assert answer["no_login"] == "every name and password works"
    assert answer["no_sign_up"] == ""


def test_a_missing_page_is_not_the_same_as_being_refused():
    nothing = other(sign_up_page=None, login_page=None)
    assert visitor_with(nothing).second_account()["no_sign_up"] == "found no sign-up page"
    answer = visitor_with(nothing).stranger()
    assert answer["no_login"] == "not tested: found no login page"
    assert answer["tried"] == 0


UNCLEAR = "the app did not show if"


def unclear(guest, *answers):
    """Let nobody tell if a login or sign-up worked. True: it was unclear this time."""
    answers = list(answers)

    def look(*_):
        guest.unclear = answers.pop(0) or guest.unclear

    guest.log_in = guest.create_account = look
    return guest


def test_a_login_that_we_can_not_judge_is_not_refused():
    answer = visitor_with(unclear(other(), True, False)).stranger()
    assert answer["no_login"] == f"not tested: {UNCLEAR} admin / admin works"
    assert answer["tried"] == 1
    answer = visitor_with(unclear(other(), False, True)).stranger()
    assert answer["no_login"] == f"not tested: {UNCLEAR} admin / changeme works"
    answer = visitor_with(unclear(other(), True, True)).stranger()
    assert answer["no_login"] == f"not tested: {UNCLEAR} admin / admin works"
    assert answer["tried"] == 0
    # The other side: it did show that.
    answer = visitor_with(unclear(other(), False, False)).stranger()
    assert (answer["tried"], answer["no_login"]) == (2, "")


def test_a_later_login_that_works_is_still_found():
    guest = unclear(other(), True)
    first = guest.log_in
    guest.log_in = lambda user, password: password == "changeme" or first()
    answer = visitor_with(guest, other()).stranger()
    assert (answer["login"], answer["no_login"]) == ("admin / changeme", "")


def test_a_second_account_that_we_can_not_judge_is_not_refused():
    answer = visitor_with(unclear(other(), True)).second_account()
    assert answer["no_sign_up"] == f"not tested: {UNCLEAR} it made a second account"
    answer = visitor_with(unclear(other(), False)).second_account()
    assert answer["no_sign_up"] == "could not create a second account"


def test_a_made_up_login_that_we_can_not_judge_did_not_get_in():
    known = other(logins=[("admin", "admin")])
    answer = visitor_with(known, unclear(other(), True, True)).stranger()
    # This login did work, whatever the made-up one does.
    assert answer["login"] == "admin / admin"
    assert "sign_up" not in answer


@pytest.mark.parametrize(
    ("flag", "why"),
    [
        ("", "the app did not accept this --user and --password"),
        ("unclear", f"{UNCLEAR} this --user and --password works"),
        ("app_failed", f"{UNCLEAR} this --user and --password works"),
    ],
)
def test_our_own_login_that_we_can_not_judge_is_not_refused(flag, why):
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.only_given = [("me", "mine")], True

    def log_in(*_):
        setattr(visitor, flag or "nothing", True)

    visitor.log_in = log_in
    assert visitor.find_a_way_in() == {"ok": False, "why": why}


def failing(guest, *answers):
    """Let the app fail on some logins and sign-ups. True: it failed this time."""
    answers = list(answers)

    def fail(*_):
        guest.app_failed = answers.pop(0) or guest.app_failed

    guest.log_in = guest.create_account = fail
    return guest


def test_a_login_without_a_place_for_the_password_was_not_tried():
    # Such as an app that mails a link. "None of the 2 we tried works" would not be true.
    guest = other()
    pages = FakePages(form("user"))

    def log_in(*login):
        pages.forms = [form("user"), form("user")]
        assert not pages.log_in(*login)
        guest.unclear = pages.unclear

    guest.log_in = log_in
    answer = visitor_with(guest).stranger()
    assert answer["tried"] == 0
    assert answer["no_login"] == f"not tested: {UNCLEAR} admin / admin works"


def test_an_app_that_fails_did_not_refuse_a_login():
    answer = visitor_with(failing(other(), True, True)).stranger()
    assert answer["tried"] == 0
    assert answer["no_login"] == "not tested: the app answered with an error"
    # Only the ones that it looked at count, also after an error.
    answer = visitor_with(failing(other(), True, False)).stranger()
    assert (answer["tried"], answer["no_login"]) == (1, "")


def test_an_app_that_fails_did_not_refuse_a_second_account():
    answer = visitor_with(failing(other(), True)).second_account()
    assert answer["no_sign_up"] == "not tested: the app answered with an error"
    answer = visitor_with(failing(other(), False)).second_account()
    assert answer["no_sign_up"] == "could not create a second account"


def test_an_app_with_too_many_requests_is_not_an_app_with_an_error():
    guest = failing(other(), True, True)
    guest.too_many = True
    answer = visitor_with(guest).stranger()
    assert answer["no_login"] == "not tested: the app said that there were too many requests"
    guest = failing(other(), True)
    guest.too_many = True
    answer = visitor_with(guest).second_account()
    assert answer["no_sign_up"] == "not tested: the app said that there were too many requests"


def test_only_logins_that_the_app_judged_count():
    guest = other()

    def log_in(user, password):
        guest.judged = password == "changeme"

    guest.log_in = log_in
    answer = visitor_with(guest).stranger()
    assert (answer["tried"], answer["no_login"]) == (1, "")
    # It looked at none of them, and that is not the same as refusing them.
    guest = other()
    guest.log_in = lambda *_: setattr(guest, "judged", False)
    answer = visitor_with(guest).stranger()
    assert answer["tried"] == 0
    assert answer["no_login"] == f"not tested: {UNCLEAR} a well-known login works"


class LoginPage(FakePages):
    """A login page. `answers`: the status and the headers for each time that we send the form."""

    def __init__(self, *answers, field=None):
        super().__init__()
        self.answers, self.waits, self.sent_logins = list(answers), [], []
        self.user_field = field or {"kind": "text", "name": "username"}
        self.page.wait_for_timeout = lambda milliseconds: self.waits.append(milliseconds / 1000)
        self.places, self.asked, self.patience = {self.base}, set(), 60
        self.taken, self.deadline = set(), float("inf")

    def fields(self, root=None):
        info = {"visible": True, "value": "", "empty": True, "search": False}
        yield info | self.user_field, None
        yield info | {"kind": "password", "name": "password"}, None

    def fill(self, root, text, user=None, password=None):
        self.typed.append((user, password))

    def send(self, root, sign_up=False):
        status, after = self.answers.pop(0)
        self.sent_logins.append(self.typed[-1])
        if status:
            self.wrote = True
            self.gets("/login", status, after, self.body.format(*self.typed[-1]))
        for path, other in self.also:
            self.gets(path, other, "2", '{"page":"/admin","role":"admin"}')
        return True

    def gets(self, path, status, after, body):
        answer = answer_to("POST", status, {"retry-after": after} if after else {})
        answer.request.url, answer.request.headers = self.base + path, {}
        answer.request.post_data_buffer = body.encode()
        self.on_response(answer)

    def got_in(self):
        return bool(self.sent_logins) and not self.answers and self.gets_in

    gets_in = False
    body = "username={}&password={}"  # how the page sends the login
    also = ()  # other things that the page sends right after it


EMAIL = {"kind": "email", "name": "email"}


@pytest.mark.parametrize(
    ("status", "field", "user", "judged"),
    [
        (401, None, "admin", True),
        (403, None, "admin", True),
        (200, None, "admin", True),  # a page that says "wrong password"
        (303, None, "admin", True),
        (0, None, "admin", False),  # the browser itself did not want to send it
        (400, None, "admin", False),  # this can be about its shape
        (422, None, "admin", False),
        # Only for email addresses, so the app may never have looked at the password.
        (303, EMAIL, "admin", False),
        (200, {"kind": "text", "name": "loginEmail E-mail"}, "admin", False),
        (303, EMAIL, "admin@example.com", True),
        (200, {"kind": "text", "name": "login Username or email"}, "admin", True),
        (401, EMAIL, "admin", True),  # but this one clearly did
    ],
)
def test_a_login_is_judged_by_what_the_app_did_with_it(status, field, user, judged):
    visitor = LoginPage((status, ""), field=field)
    assert not visitor.log_in(user, "admin")
    assert visitor.judged is judged


@pytest.mark.parametrize(
    ("answers", "waits", "too_many"),
    [
        ([(429, "27"), (401, "")], [27], False),
        ([(429, ""), (401, "")], [1], False),
        ([(429, "27"), (429, "27")], [27], True),  # only once more
        ([(429, "3600")], [], True),  # waiting for a part of the time is of no use
        ([(401, "")], [], False),
        ([(500, "")], [], False),
    ],
)
def test_a_login_waits_until_the_app_wants_to_look_at_it(answers, waits, too_many):
    failed = answers[-1][0] in (429, 500)
    visitor = LoginPage(*answers)
    assert not visitor.log_in("admin", "admin")
    assert visitor.waits == waits
    assert visitor.sent_logins == [("admin", "admin")] * len(answers)
    assert (visitor.app_failed, visitor.app_failed and visitor.too_many) == (failed, too_many)
    assert visitor.judged is (not failed)


def test_a_login_that_works_after_waiting_is_found():
    visitor = LoginPage((429, "5"), (303, ""))
    visitor.gets_in = True
    assert visitor.log_in("admin", "admin")


HASHED = "login=21232f297a57a5a743894a0e4a801fc3"  # then we can't see that it has our login


@pytest.mark.parametrize("body", [LoginPage.body, HASHED])
def test_a_login_that_works_is_found_if_something_else_is_too_busy(body):
    # Such as a start page that sends statistics.
    visitor = LoginPage((303, ""))
    visitor.gets_in, visitor.also, visitor.body = True, [("/api/stats", 429)], body
    # Whoever is in finds no login page anymore.
    visitor.go_to_login = lambda: not visitor.sent_logins
    assert visitor.log_in("admin", "admin")
    assert visitor.waits == []


def test_a_login_that_we_can_not_see_is_tried_again_only_if_we_are_out():
    visitor = LoginPage((429, "5"), (401, ""))
    visitor.body = HASHED
    assert not visitor.log_in("admin", "admin")
    assert visitor.waits == [5]
    assert visitor.judged


@pytest.mark.parametrize(
    ("status", "also", "body", "judged"),
    [
        # Many pages ask for a new token first, and that says nothing about our login.
        (422, 401, LoginPage.body, False),
        (422, 401, '{{"user":"{}","password":"{}"}}', False),
        (422, 401, '{{"variables":{{"input":["{}","{}"]}}}}', False),
        (422, 401, HASHED, False),
        (401, 422, LoginPage.body, True),
        (401, 429, LoginPage.body, True),
        (401, 500, LoginPage.body, True),
        # Without the login itself, we don't know which one this was about.
        (200, 500, HASHED, False),
        (401, 401, HASHED, True),
    ],
)
def test_only_the_answer_to_the_login_itself_judges_it(status, also, body, judged):
    visitor = LoginPage((status, ""))
    visitor.also, visitor.body = [("/api/token/refresh", also)], body
    assert not visitor.log_in("admin", "admin")
    assert visitor.judged is judged
    assert visitor.app_failed is (not judged and also == 500)
    assert visitor.waits == []


@pytest.mark.parametrize(
    ("address", "body", "headers", "found"),
    [
        ("/login", b"username=me&password=a+b%26c", {}, True),
        ("/login", b'{"a":{"b":["me","a b&c"]}}', {}, True),
        ("/login", b"--x\r\n\r\nme\r\n--x\r\n\r\na b&c\r\n--x--", {}, True),
        ("/login?u=me&p=a%20b%26c", None, {}, True),
        ("/session", None, {"authorization": "Basic bWU6YSBiJmM="}, True),
        ("/login", b"username=me&password=other", {}, False),
        ("/login", b"username=you&password=a+b%26c", {}, False),
        ("/login", None, {"authorization": "Basic ?"}, False),
        ("/login", b"[" * 50_000, {}, False),
    ],
)
def test_the_request_with_the_login_is_recognised(address, body, headers, found):
    request = SimpleNamespace(url=f"http://a{address}", post_data_buffer=body, headers=headers)
    assert browser.has_login(request, "me", "a b&c") is found
    assert not browser.has_login(request, "a b&c", "a b&c")


def test_a_sign_up_waits_until_the_app_wants_to_look_at_it():
    visitor = LoginPage((429, "5"), (303, ""))
    opened = []
    visitor.go_to_sign_up = lambda: opened.append(1) or True
    visitor.has_captcha = lambda: False
    visitor.setup_code, visitor.user = "", "guest"
    visitor.look = lambda _: (visitor.page.url, len(visitor.sent_logins))
    visitor.lines = list
    visitor.fill_and_send = lambda root: visitor.fill(root, "guest") or visitor.send(root)
    visitor.is_sign_up, visitor.time_left = (lambda: False), (lambda: True)
    visitor.starts_setup = lambda: False
    visitor.find = lambda *_, **__: None
    visitor.let_in = lambda **_: visitor.got_in()
    visitor.gets_in = True
    assert visitor.sign_up()
    assert (visitor.waits, len(opened), visitor.app_failed) == ([5], 2, False)
    # It worked, and only something else is too busy. Then a second time could end our session.
    visitor.answers, visitor.also, opened[:] = [(303, "")], [("/api/stats", 429)], []
    assert visitor.sign_up()
    assert (visitor.waits, len(opened)) == ([5], 1)


@pytest.mark.parametrize(
    ("method", "page", "status", "failed"),
    [
        ("POST", False, 500, True),
        ("POST", False, 429, True),
        ("GET", True, 503, True),  # then there is no form to send
        ("POST", False, 401, False),
        ("POST", False, 200, False),
        ("GET", True, 404, False),
        ("GET", False, 500, False),  # a picture, for example
    ],
)
def test_noticing_that_the_app_failed(method, page, status, failed):
    visitor = object.__new__(browser.Visitor)
    visitor.on_response(answer_to(method, status, page=page))
    assert visitor.app_failed == failed


def test_running_out_of_time_is_not_a_result():
    slow = other()
    slow.time_left = lambda: False
    assert visitor_with(slow).stranger()["no_login"] == "not tested: it took too long"


def test_what_a_stranger_comes_across_is_in_the_report_too(monkeypatch):
    # The browser only tells what the first visitor knows.
    looks_up(monkeypatch, {"notes": "172.20.0.3"})
    monkeypatch.setattr(browser.Visitor, "new_context", lambda self: SimpleNamespace(new_page=str))
    config = {"address": "localhost:3000", "canary": "c", "password": "ours", "only_given": False}
    config |= {"places": [], "container_ports": {}, "network": "172.20.0.0/16"}
    first = browser.Visitor(None, {**config, "given_logins": [], "common_logins": []})
    guest = first.someone_else()
    guest.on_answer = lambda request: None
    for asked in ("http://notes:8000/a", "https://localhost:3000/b", "https://cdn.example.org/c"):
        guest.on_failure(request_to(asked))
    assert first.not_reached == {"http://notes:8000/a"}
    assert first.not_loaded == {"https://localhost:3000/b"}
    assert first.contacted == {"cdn.example.org"}


def test_a_page_can_send_something_before_we_click_anything(monkeypatch):
    # Such as statistics. An error in here comes out at a later step, or nobody ever sees it.
    monkeypatch.setattr(browser.Visitor, "new_context", lambda self: SimpleNamespace(new_page=str))
    config = {"address": "a", "canary": "c", "password": "ours", "only_given": False}
    config |= {"places": [], "container_ports": {}, "network": "172.20.0.0/16"}
    visitor = browser.Visitor(None, {**config, "given_logins": [], "common_logins": []})
    visitor.noting = True
    visitor.on_response(answer_to("POST", 429))
    assert visitor.sent == [("http://a/", 429)]
    # What comes after that in the same function is not skipped.
    assert (visitor.statuses, visitor.too_many) == ((429,), True)
    # The next visitor starts with nothing.
    assert visitor.someone_else().sent == []


def test_a_stranger_never_uses_our_own_name_or_password(monkeypatch):
    # With our password, it could end up in our account and look like someone new.
    monkeypatch.setattr(browser.Visitor, "new_context", lambda self: SimpleNamespace(new_page=str))
    config = {"address": "a", "canary": "c", "password": "ours", "only_given": False}
    config["places"], config["container_ports"] = [], {}
    config["network"] = "172.20.0.0/16"
    first = browser.Visitor(None, {**config, "given_logins": [], "common_logins": []})
    first.names, first.setup_code = ["owner"], "c0de-1234"
    guest = first.someone_else()
    assert guest.setup_code == ""
    assert guest.password != first.password
    assert not {guest.user, guest.email, guest.full_name} & guest.taken
    assert guest.taken == {first.user, first.email, first.full_name, "owner"}


# --- Logins from the compose file -------------------------------------------


def project(**services):
    return {"services": {name: {"environment": env} for name, env in services.items()}}


def test_a_login_in_the_compose_file_is_found():
    found = logins_from_compose(project(web={"ADMIN_USER": "boss", "ADMIN_PASSWORD": "a$$b"}))
    assert found == [("boss", "a$b")]


@pytest.mark.parametrize("name", ["USERNAME", "APP_USER_NAME", "SUPERUSER_NAME", "ADMIN_EMAIL"])
def test_different_names_for_the_user_are_understood(name):
    assert logins_from_compose(project(web={name: "me", "PASSWORD": "x"})) == [("me", "x")]


def test_admin_is_tried_when_there_is_only_a_password():
    assert logins_from_compose(project(web={"ADMIN_PASSWORD": "x"})) == [("admin", "x")]


def test_a_database_login_is_not_a_login_for_the_app():
    env = {"POSTGRES_USER": "db", "POSTGRES_PASSWORD": "x", "APP_DB_PASSWORD": "y"}
    assert logins_from_compose(project(db=env, web={"PORT": "80"}, empty=None)) == []


# --- Downloading the library ------------------------------------------------


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A tiny package on a local web server."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as wheel:
        wheel.writestr("playwright/driver/node", "a program")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(content.getvalue())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/a.whl", content.getvalue()
    server.shutdown()


def test_the_library_is_unpacked_and_can_run(package):
    url, content = package
    folder = download_packages({url: hashlib.sha256(content).hexdigest()})
    program = folder / "playwright" / "driver" / "node"
    assert program.read_text() == "a program"
    assert program.stat().st_mode & 0o100


def test_a_changed_library_is_refused(package):
    with pytest.raises(SandboxError, match="not the file we expected"):
        download_packages({package[0]: "0" * 64})
    assert not automatic.packages_dir().exists()


def test_another_run_can_finish_the_download_first(package, monkeypatch):
    url, content = package
    packages = {url: hashlib.sha256(content).hexdigest()}
    get = httpx.get

    def get_while_another_run_finishes(*args, **kwargs):
        monkeypatch.setattr(httpx, "get", get)
        (download_packages(packages) / "from the other run").touch()
        return get(*args, **kwargs)

    monkeypatch.setattr(httpx, "get", get_while_another_run_finishes)
    folder = download_packages(packages)
    # The other run can already be using its folder, so that one has to stay.
    assert (folder / "from the other run").exists()
    assert (folder / "playwright" / "driver" / "node").read_text() == "a program"
    assert list(folder.parent.iterdir()) == [folder]  # our own download is removed


def test_a_library_that_can_not_be_saved_is_an_error(package, monkeypatch):
    def rename(self, target):
        raise PermissionError(errno.EACCES, "Permission denied")

    url, content = package
    monkeypatch.setattr(Path, "rename", rename)
    with pytest.raises(PermissionError):
        download_packages({url: hashlib.sha256(content).hexdigest()})
    assert not automatic.packages_dir().exists()


# --- The whole run ----------------------------------------------------------


class SignUps(LoginPage):
    """A sign-up page that says something else after each time that we send it."""

    def __init__(self, *answers):
        super().__init__(*answers)
        self.setup_code, self.user, self.email = "", "guest", "guest@example.com"
        self.has_captcha = lambda: False
        self.go_to_sign_up = lambda: True
        self.look = lambda _: ("/signup", f"Message {len(self.sent_logins)}")
        self.lines = list
        self.is_sign_up, self.starts_setup = (lambda: True), (lambda: False)
        self.wait_for_restart = lambda: None
        self.find = lambda *_, **__: None
        self.log_in = lambda *_: self.logins_tried.append(1)
        self.logins_tried = []

    def fill_and_send(self, root):
        self.fill(root, "guest", password=self.password)
        self.send(root)


@pytest.mark.parametrize("status", [201, 400, 200])
def test_a_sign_up_that_got_an_answer_is_not_sent_again(status):
    # The page shows a message each time, so it is never the same as before.
    visitor = SignUps(*[(status, "")] * 20)
    assert visitor.create_account() is None
    assert len(visitor.sent_logins) == 1
    # If it worked, we only have to log in now.
    assert visitor.logins_tried


@pytest.mark.parametrize("status", [500, 0])
def test_a_sign_up_without_an_answer_is_sent_once_more_later(status):
    # Such as an app that was not ready, or a page that needs a moment before its button works.
    visitor = SignUps(*[(status, "")] * 20)
    assert visitor.create_account() is None
    assert len(visitor.sent_logins) == 2


def test_the_next_step_of_a_sign_up_is_still_sent():
    visitor = SignUps(*[(200, "")] * 3)
    visitor.is_sign_up = lambda: bool(visitor.answers)
    fields = visitor.fields
    # The second step has another field next to it.
    visitor.fields = lambda root=None: [
        *fields(root),
        *[({"visible": True, "search": False, "kind": "text", "name": "team"}, None)]
        * len(visitor.sent_logins),
    ]
    visitor.gets_in = True
    assert visitor.create_account() == "created an account"
    assert len(visitor.sent_logins) == 3


def test_both_apps_are_the_same_apart_from_the_switch():
    # Otherwise a difference between the results could come from something else.
    leaky, tight = ((APPS / name / "server.py").read_bytes() for name in ("leaky", "tight"))
    assert leaky == tight


def compared_with_earlier(report):
    old = load_report(EARLIER)
    return compare(old, report.findings, report.pages, report.closed, report.images)


@pytest.mark.docker
def test_every_bug_in_leaky_is_found(state_dir):
    person = FakePerson(interactive=False)
    report = run_app(LEAKY, person)
    found = {finding.title: (finding.verdict.name, finding.paths) for finding in report.findings}

    verdict, paths = found.pop("Anyone can read this without logging in")
    assert verdict == "CONFIRMED"
    assert "/api/notes" in paths
    assert any(re.fullmatch(r"/files/\w+\.txt", path) for path in paths)
    assert any(re.fullmatch(r"/files/\w+\.png", path) for path in paths)
    assert found.pop("Anyone can list the uploaded files") == ("CONFIRMED", ["/files/"])
    verdict, paths = found.pop("You stay logged in after logging out")
    assert verdict == "CONFIRMED"
    assert "/notes" in paths
    assert found.pop("Answers without a login") == ("REVIEW", ["/api/settings"])
    assert found.pop("Shows a list of files") == ("REVIEW", ["/static/"])
    login = found.pop("Anyone can log in with a well-known name and password")
    assert login == ("CONFIRMED", ["/"])
    assert found.pop("Strangers can create an account") == ("REVIEW", ["/signup"])
    verdict, paths = found.pop("Other accounts can open your private pages")
    assert verdict == "CONFIRMED"
    assert paths
    assert all(re.fullmatch(r"/notes/\d+", path) for path in paths)
    source = found.pop("Anyone can read the source code or settings")
    assert source == ("CONFIRMED", ["/.git/config"])
    assert found.pop("Anyone can see numbers about the server") == ("REVIEW", ["/metrics"])
    assert found == {}
    assert report.login_by_header == "not accepted"
    assert list(state_dir.iterdir()) == []

    # Another run made up other ids, names and canaries, and that is not a difference.
    compared = compared_with_earlier(report)
    assert (compared.new, compared.gone, compared.not_tested) == ([], [], [])
    assert len(compared.same) == len(report.findings)


@pytest.mark.docker
def test_settings_of_the_user_do_not_change_the_result(tmp_path, monkeypatch):
    download_packages()  # not through the proxy below
    # Docker gives this proxy to each container that `docker run` starts. It doesn't exist.
    proxies = {"httpProxy": "http://192.0.2.1:3128", "httpsProxy": "http://192.0.2.1:3128"}
    config = tmp_path / "docker"
    config.mkdir()
    (config / "config.json").write_text(json.dumps({"proxies": {"default": proxies}}))
    monkeypatch.setenv("DOCKER_CONFIG", str(config))
    for name in PROXY_SETTINGS[:-2]:
        monkeypatch.setenv(name, "http://192.0.2.1:3128")
    report = run_app(LEAKY, FakePerson(interactive=False))
    assert len(report.findings) == 10
    assert not report.uploads_failed


@pytest.mark.docker
def test_nothing_is_found_in_tight():
    report = run_app(TIGHT, FakePerson(interactive=False))
    assert report.findings == []
    # Silence only means something if the tests really happened.
    assert report.canary_seen
    assert report.verdicts[Verdict.PROTECTED] >= 5
    assert "the old session stopped working" in report.logout
    assert report.logins == "none of the 4 we tried works"
    # It greets whoever the header names, but that is all.
    assert report.login_by_header == "not accepted"
    assert report.sign_up == "could not create a second account"
    assert report.other_accounts == "not tested: could not create a second account"
    assert report.well_known_addresses == "none of the 13 answered"
    assert report.contacted == Contacted(services={}, pages=[])

    # Compared with the app with bugs, everything that we could test is solved.
    compared = compared_with_earlier(report)
    assert (compared.new, compared.same) == ([], [])
    assert len(compared.gone) == 9
    # Nobody could make a second account here, so this one is not called solved.
    [left] = compared.not_tested
    assert left.title == "Other accounts can open your private pages"


@pytest.mark.docker
def test_nobody_else_can_use_the_app_until_the_test_is_done(state_dir, monkeypatch):
    # Another program on this computer, that asks for a page the whole time and makes an account.
    answers, done, port = set(), Event(), sandbox.free_port()
    monkeypatch.setattr(sandbox, "free_port", lambda **_: port)
    url, account = f"http://127.0.0.1:{port}", {"name": "stranger", "password": "made-up"}
    form = {**account, "repeat": "made-up", "terms": "on"}

    def ask():
        while not done.wait(0.05):
            with contextlib.suppress(httpx.TransportError):  # the proxy has to start first
                answers.add(httpx.get(f"{url}/notes", trust_env=False).status_code)
                answers.add(httpx.post(f"{url}/signup", data=form, trust_env=False).status_code)

    stranger, let_in = Thread(target=ask, daemon=True), sandbox.let_people_in

    def test_is_done(*args):
        done.set()
        stranger.join()
        return let_in(*args)

    monkeypatch.setattr(sandbox, "let_people_in", test_is_done)
    stranger.start()
    try:
        report = run_app(TIGHT, FakePerson(interactive=False), Options(keep=True))
        assert report.findings == []
        assert answers == {403}
        # The commands of the report have to work after the test.
        assert "Log in" in httpx.get(url, trust_env=False).text
        # Our own browser was the first one, so it is the owner.
        assert "already has an owner" in httpx.post(f"{url}/signup", data=form).text
    finally:
        done.set()
        for run in state_dir.iterdir():
            sandbox.cleanup(run.name)


def send_endless(port, head):
    """Send this and then up to 400 MB. Return how much went out before we were stopped."""
    sent = 0
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(head.replace("\n", "\r\n").encode())
        with contextlib.suppress(OSError):
            while sent < 400_000_000:
                client.sendall(b"186a0\r\n" + b"x" * 100_000 + b"\r\n")  # 100,000 in hexadecimal
                sent += 100_000
    return sent


@pytest.mark.docker
def test_an_endless_upload_that_we_refuse_does_not_stop_the_proxy(tiny):
    run_id, url = tiny
    port = int(url.rpartition(":")[2])
    chunked = "Transfer-Encoding: chunked\n\n"
    for head in (
        f"POST / HTTP/1.1\nHost: evil.example\n{chunked}",
        f"POST / HTTP/1.1\nHost: localhost\nOrigin: https://evil.example\n{chunked}",
        f"POST /__unlatched__/canary.txt HTTP/1.1\nHost: localhost\n{chunked}",
    ):
        assert send_endless(port, head) < 100_000_000
    status = docker("exec", container(run_id, "unlatched-proxy"), "cat", "/proc/1/status")
    # The most memory that it ever used, in KB.
    assert int(re.search(r"VmHWM:\s+(\d+)", status)[1]) < 300_000
    assert "hello from tiny" in httpx.get(url).text


@pytest.mark.docker
def test_an_app_that_only_speaks_https_is_tested_completely(state_dir):
    person = FakePerson(interactive=False)
    try:
        app = APPS / "tight" / "https.yml"
        report = run_app(app, person, Options(keep=True))
        assert "uses https://localhost:8443 as its own address" in person.screen
        assert report.https
        # All its links have the full address, with https.
        assert report.not_loaded == []
        assert report.findings == []
        assert report.canary_seen
        assert report.verdicts[Verdict.PROTECTED] >= 5
        assert ("/settings", "protected") in {(p.path, p.result) for p in report.pages}
        assert "the old session stopped working" in report.logout
        assert report.login_by_header == "not accepted"
        assert report.sign_up == "could not create a second account"
        assert report.well_known_addresses == "none of the 13 answered"
        # People can open the sandbox without HTTPS.
        [url] = re.findall(r"keeps running on (http://127\.0\.0\.1:\d+)", person.screen)
        assert "Log in" in httpx.get(url, trust_env=False).text
    finally:
        for run in state_dir.iterdir():
            sandbox.cleanup(run.name)


@pytest.mark.docker
def test_accounts_that_can_not_see_each_other_are_fine():
    report = run_app(APPS / "tight" / "open-sign-up.yml", FakePerson(interactive=False))
    assert [f.title for f in report.findings] == ["Strangers can create an account"]
    # Silence only means something if there were private pages to open.
    assert re.match(r"could not open any of the [1-9]\d* private pages", report.other_accounts)
    assert "the old session stopped working" in report.logout


@pytest.mark.docker
def test_an_app_that_believes_who_you_say_you_are_is_found(state_dir):
    try:
        app, person = APPS / "tight" / "trusting.yml", FakePerson(interactive=False)
        report = run_app(app, person, Options(keep=True))
        [finding] = report.findings
        assert finding.title == "Anyone can say that they are you"
        assert finding.verdict == Verdict.CONFIRMED
        assert report.login_by_header == "works with Remote-User"
        assert any(re.fullmatch(r"/notes/\d+", path) for path in finding.paths)
        assert "the old session stopped working" in report.logout
        # The command must work without anything from our session.
        assert "Cookie" not in finding.curl
        answer = subprocess.run(
            shlex.split(finding.curl), capture_output=True, text=True, timeout=30, check=True
        )
        assert re.search(r"unlatched-[0-9a-f]{8}", answer.stdout)
    finally:
        for run in state_dir.iterdir():
            sandbox.cleanup(run.name)


@pytest.mark.docker
@pytest.mark.parametrize(
    ("plans", "title", "verdict"),
    [
        ("shared", "Every account can see what the others make", "REVIEW"),
        ("leaky", "Other accounts can open your private pages", "CONFIRMED"),
    ],
)
def test_the_second_account_looks_in_closed_menus_too(plans, title, verdict):
    # Both accounts have to see the same parts. Or something that the app shares on purpose looks
    # like something that you can only open if you know its address.
    report = run_app(APPS / "crowded" / f"{plans}-plans.yml", FakePerson(interactive=False))
    found = {finding.title: finding for finding in report.findings}
    assert {title: finding.verdict.name for title, finding in found.items()} == {
        "Strangers can create an account": "REVIEW",
        title: verdict,
    }
    # Visitors can open that menu too, so what they find there is no finding.
    assert "/about" in {page.path for page in report.pages}
    pages = {re.search(r"page=(\w+)", path)[1] for path in found[title].paths}
    assert pages == ({"plan", "plans"} if plans == "shared" else {"plan"})


@pytest.mark.docker
def test_an_app_that_shares_on_purpose_is_never_confirmed():
    report = run_app(APPS / "tight" / "shared.yml", FakePerson(interactive=False))
    found = {finding.title: finding.verdict.name for finding in report.findings}
    assert found == {
        "Strangers can create an account": "REVIEW",
        "Every account can see what the others make": "REVIEW",
    }


@pytest.mark.docker
def test_an_app_that_is_hard_to_use_is_tested_completely():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "awkward" / "docker-compose.yml", person)
    assert "created an account" in person.screen
    assert "uploaded 0 files" not in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []


@pytest.fixture(scope="module")
def crowded():
    """The app with all its pages on one address. It has no bugs, and it can't save files."""
    return run_app(APPS / "crowded" / "docker-compose.yml", FakePerson(interactive=False))


@pytest.mark.docker
def test_files_that_the_app_refused_were_not_uploaded(crowded):
    assert crowded.uploads_failed
    assert crowded.findings == []


@pytest.mark.docker
def test_a_logout_that_is_only_in_a_menu_is_found(crowded):
    assert "the old session stopped working" in crowded.logout


@pytest.mark.docker
def test_logins_that_are_no_email_address_were_not_judged(crowded):
    # It only looked at the password of `admin@example.com`.
    assert crowded.logins == "the only one that we could try does not work"


@pytest.mark.docker
def test_all_pages_of_an_app_with_one_address_are_tested(crowded):
    closed = " ".join(page.path for page in crowded.pages if page.result == "protected")
    for word in ("notes", "rooms", "tags"):
        assert f"page={word}" in closed
    assert not crowded.pages_left


@pytest.mark.docker
def test_a_page_that_is_only_in_a_closed_menu_is_tested(crowded):
    # Its link is only made when you open that menu.
    assert any("page=plans" in page.path for page in crowded.pages if page.result == "protected")


@pytest.mark.docker
def test_leaks_in_an_app_with_one_address_are_found():
    # The same app with a few bugs. Our text is only on the page with the tags because of its own
    # button there, and not because of the one with the same word on every page.
    report = run_app(APPS / "crowded" / "open.yml", FakePerson(interactive=False))
    assert not report.uploads_failed
    assert {(f.title, f.verdict.name) for f in report.findings} == {
        ("Anyone can read this without logging in", "CONFIRMED"),
        ("You stay logged in after logging out", "CONFIRMED"),
        ("Anyone can log in with a well-known name and password", "CONFIRMED"),
    }


@pytest.mark.docker
def test_an_app_that_needs_a_setup_first_is_tested_completely():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "setup" / "docker-compose.yml", person)
    assert "created an account" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []


@pytest.mark.docker
@pytest.mark.parametrize(
    ("wait", "expected"),
    [
        (1000, {"ok": True, "how": "created an account and logged in"}),
        (600_000, {"ok": False, "why": browser.NOTHING_SENT}),
    ],
)
def test_a_setup_that_sends_its_form_a_moment_later(run_id, tmp_path, wait, expected):
    shutil.copy(APPS / "setup" / "server.py", tmp_path)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    service["environment"] = {"WAIT": str(wait)}
    app.write_text(json.dumps({"services": {"lists": service}}))
    port = int(start(run_id, app, entry=("lists", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("enter") == expected
        silent = [step for step in visitor.steps if step.get("silent")]
    assert bool(silent) is not expected["ok"]


@pytest.mark.docker
def test_an_app_made_of_web_components_is_tested_completely():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "parts" / "docker-compose.yml", person)
    assert "created an account" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []


@pytest.mark.docker
@pytest.mark.parametrize("plans, open_table", [("docker-compose", True), ("locked", False)])
def test_data_behind_a_public_key_is_only_found_if_it_is_open(plans, open_table):
    report = run_app(APPS / "keyed" / f"{plans}.yml", FakePerson(interactive=False))
    found = {finding.title: finding for finding in report.findings}
    assert report.canary_seen
    assert ("Anyone can read this without logging in" in found) == open_table
    assert "You stay logged in after logging out" not in found
    if open_table:
        assert "-H 'apikey: " in found["Anyone can read this without logging in"].curl
        assert "sec-ch-ua" not in found["Anyone can read this without logging in"].curl
    else:
        assert "could not open any of the" in report.other_accounts


@pytest.mark.docker
def test_a_setup_that_asks_for_a_code_from_a_file_is_tested_completely(monkeypatch):
    found = []

    def find(run_id):
        found.append(find_setup_code(run_id))
        return found[-1]

    monkeypatch.setattr("unlatched.run.find_setup_code", find)
    person = FakePerson(interactive=False)
    report = run_app(APPS / "setup" / "secret.yml", person)
    assert "created an account" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []
    # This app has the code in one of its addresses, but it may never be in a report.
    assert ("/ready/<setup-code>", "protected") in {(p.path, p.result) for p in report.pages}
    code = found[0].code
    assert len(code) > 20
    for text in (person.screen, to_text(report), to_markdown(report), to_json(report)):
        assert code not in text


# To get in, you only need a name. The app has no password anywhere.
ONLY_A_NAME = """
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

LISTS = {}
LONG = "<p>Keep a list of everything that you still have to do this week.</p>" * 6
START = LONG + "<a href=/join>Sign up</a>"
JOIN = "<form method=post><input name=name placeholder='Your name'><button>Sign up</button></form>"
LINKS = "<a href=/list>My list</a> <a href=/logout>Log out</a>"
INSIDE = LONG + '<form method=post action=/add><input name=item><button>Add</button></form>'


class Handler(BaseHTTPRequestHandler):
    def do_GET(self, item=None):
        who = self.headers.get("Cookie", "").partition("who=")[2]
        if self.path == "/logout":
            LISTS.pop(who, None)
            self.answer(to="/", cookie="who=; Max-Age=0")
        elif who in LISTS:
            LISTS[who] += item or []
            self.answer("<h1>Your list</h1>" + INSIDE + " ".join(LISTS[who]) + LINKS)
        elif self.path == "/join" and item:
            LISTS[new := secrets.token_hex(16)] = []
            self.answer(to="/", cookie=f"who={new}; HttpOnly")
        elif self.path in ("/", "/join"):
            self.answer(START if self.path == "/" else JOIN)
        else:
            self.answer(to="/")

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.do_GET([value for values in form.values() for value in values])

    def answer(self, page="", to=None, cookie=None):
        data = f"<title>To do</title>{page}".encode()
        self.send_response(303 if to else 200)
        for name, value in {"Location": to, "Set-Cookie": cookie}.items():
            if value:
                self.send_header(name, value)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
"""


def only_a_name(folder, inside=None):
    server = ONLY_A_NAME
    if inside:
        server = server.replace("\nclass Handler", f"\nINSIDE = {inside!r}\n\n\nclass Handler", 1)
    (folder / "server.py").write_text(server)
    compose = (APPS / "awkward" / "docker-compose.yml").read_text()
    (folder / "docker-compose.yml").write_text(compose)
    return folder / "docker-compose.yml"


@pytest.mark.docker
def test_an_app_that_only_wants_a_name_is_tested_completely(tmp_path):
    person = FakePerson(interactive=False)
    report = run_app(only_a_name(tmp_path), person)
    assert "created an account" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert [(f.title, f.verdict.name) for f in report.findings] == [
        ("Strangers can create an account", "REVIEW")
    ]


@pytest.mark.docker
@pytest.mark.parametrize(
    "field",
    [
        "<form method=post action=/add><input name=item></form>",
        """<header><input id=item></header><script>
        item.onkeydown = async event => {
          if (event.key !== "Enter") return;
          await fetch("/add", {method: "POST", body: new URLSearchParams({item: item.value})});
          location.reload();
        }</script>""",
    ],
)
def test_a_list_without_a_button_is_tested_completely(tmp_path, field):
    # Enter would press the only button of the last form, and that loses the list.
    inside = "<p>What do you still have to do?</p>" * 9 + "<button>Menu</button>" + field
    delete = "<form action=/logout><input name=sure><button>Delete list</button></form>"
    person = FakePerson(interactive=False)
    report = run_app(only_a_name(tmp_path, inside=inside + delete), person)
    assert "sent 1 form," in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert [f.title for f in report.findings] == ["Strangers can create an account"]


SAVE_TEXT = """<div><div class=tools><button aria-haspopup=menu>Add</button></div>
<button onclick="save()">Save</button></div></section><script>
const save = async () => {
  await fetch("/add", {method: "POST", body: new URLSearchParams({item: note.value ||
    note.innerText})});
  location.reload();
}</script>"""


@pytest.mark.docker
@pytest.mark.parametrize(
    ("editor", "saved"),
    [
        ("<textarea id=note placeholder='Any news?'></textarea>", True),
        ("<div id=note contenteditable=true style='height: 50px'></div>", True),
        # Never replace what someone wrote, and never search for something in big letters.
        ("<textarea id=note>What we agreed on</textarea>", False),
        ("<div id=note contenteditable=true>What we agreed on</div>", False),
        ("<textarea id=note placeholder='Search in all lists'></textarea>", False),
    ],
)
def test_a_big_text_field_outside_a_form_is_tested_completely(tmp_path, editor, saved):
    inside = "<p>What do you still have to do?</p>" * 9 + f"<section><div>{editor}</div>"
    person = FakePerson(interactive=False)
    report = run_app(only_a_name(tmp_path, inside=inside + SAVE_TEXT), person)
    assert report.canary_seen is saved
    assert "the old session stopped working" in report.logout


@pytest.mark.docker
def test_an_app_that_first_wants_a_click_in_an_email_did_not_let_us_in(tmp_path):
    waiting = (
        "<h1>Check your mail</h1><p>We sent you a link.</p>" + "<p>It can take a while.</p>" * 9
    )
    with pytest.raises(SandboxError, match="verify your email address"):
        run_app(only_a_name(tmp_path, inside=waiting), FakePerson(interactive=False))


# After each wrong login and each refused sign-up, the app is too busy for the next two pages.
BUSY = """
left = []


class Handler(Handler):
    def do_GET(self):
        if not left:
            return super().do_GET()
        left.pop()
        self.send_response(429)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        if self.path == "/login" or (self.path == "/signup" and USERS):
            left[:] = [1, 1]
        super().do_POST()

    def log_in(self, name):
        left.clear()
        super().log_in(name)


server = ThreadingHTTPServer("""


@pytest.mark.docker
def test_an_app_that_is_busy_does_not_let_strangers_in(tmp_path):
    before, start_server, after = (
        (TIGHT.parent / "server.py").read_text().partition("server = ThreadingHTTPServer(")
    )
    assert start_server
    (tmp_path / "server.py").write_text(before + BUSY + after)
    (tmp_path / "docker-compose.yml").write_text(TIGHT.read_text())
    report = run_app(tmp_path / "docker-compose.yml", FakePerson(interactive=False))
    assert report.findings == []
    assert "every name" not in report.logins


# Everyone can sign up and `admin` / `admin` works, but those accounts get a very small page. Its
# menu is only made when you open it.
SMALL = """
USERS["admin"] = "admin"
SMALL_PAGE = '''<p>No backups yet. Status: unknown. Too many rules. Try again later.</p>
<button onclick="menu.innerHTML = '<a href=/logout>Log out</a>'">Menu</button><p id=menu></p>'''


class Handler(Handler):
    def do_GET(self):
        # The sign-up page suggests the name "owner", so that is the first account.
        if self.path != "/logout" and self.user() not in (None, "owner"):
            self.answer(SMALL_PAGE)
        else:
            super().do_GET()


server = ThreadingHTTPServer("""


@pytest.mark.docker
def test_a_stranger_with_a_very_small_page_is_noticed(tmp_path):
    server = (TIGHT.parent / "server.py").read_text()
    before, start_server, after = server.partition("server = ThreadingHTTPServer(")
    assert start_server
    (tmp_path / "server.py").write_text(before + SMALL + after)
    # The first account can be made, although `admin` is there already.
    settings = (TIGHT.parent / "open-sign-up.yml").read_text()
    (tmp_path / "docker-compose.yml").write_text(settings)
    report = run_app(tmp_path / "docker-compose.yml", FakePerson(interactive=False))
    assert report.canary_seen
    assert {(f.title, f.verdict.name) for f in report.findings} == {
        ("Anyone can log in with a well-known name and password", "CONFIRMED"),
        ("Strangers can create an account", "REVIEW"),
    }


@pytest.mark.docker
def test_an_app_that_hides_if_you_are_logged_in_is_tested_completely():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "lobby" / "docker-compose.yml", person)
    assert (
        "logged in with the well-known login admin/admin, and chose a new password" in person.screen
    )
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    # Nobody else gets in with that login anymore, so it is not a finding.
    assert report.logins == "none of the 4 we tried works"
    assert report.findings == []


@pytest.mark.docker
def test_an_app_that_only_gives_errors_is_not_an_app_without_a_login():
    with pytest.raises(SandboxError, match="every page that we opened gave an error: 400"):
        run_app(APPS / "lobby" / "other-name.yml", FakePerson(interactive=False))


@pytest.mark.docker
def test_a_login_page_can_have_an_error_as_its_status():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "lobby" / "closed.yml", person)
    assert "admin/admin, and chose a new password" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []


@pytest.mark.docker
@pytest.mark.parametrize("kind", ["page", "dialog"])
def test_an_app_that_wants_something_after_the_login_is_tested_completely(kind):
    person = FakePerson(interactive=False)
    report = run_app(APPS / "lobby" / f"house-{kind}.yml", person)
    assert "admin/admin, and chose a new password" in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.logins == "none of the 4 we tried works"
    assert report.findings == []


@pytest.mark.docker
def test_an_app_that_only_works_on_its_own_address_is_tested_completely(state_dir):
    person = FakePerson(interactive=False)
    try:
        report = run_app(APPS / "homebound" / "docker-compose.yml", person, Options(keep=True))
        assert "uses http://localhost:3000 as its own address" in person.screen
        assert "Only use the commands" in person.screen
        assert "created an account" in person.screen
        assert report.canary_seen
        assert "the old session stopped working" in report.logout
        assert ("/account", "protected") in {(p.path, p.result) for p in report.pages}
        [finding] = report.findings
        assert finding.verdict == Verdict.CONFIRMED
        assert all(path.startswith("/plans/") for path in finding.paths)
        # The command must work here, where nothing of ours is on port 3000.
        answer = subprocess.run(
            shlex.split(finding.curl), capture_output=True, text=True, timeout=30, check=True
        )
        assert re.search(r"<h1>unlatched-[0-9a-f]{8}</h1>", answer.stdout)
    finally:
        for run in state_dir.iterdir():
            sandbox.cleanup(run.name)


@pytest.mark.docker
def test_an_app_with_an_api_on_another_port_is_tested_completely(state_dir):
    person = FakePerson(interactive=False)
    try:
        options = Options(service="web", keep=True)
        report = run_app(APPS / "apart" / "docker-compose.yml", person, options)
        assert "pages also use http://localhost:8000" in person.screen
        assert "uses http://localhost:3000 as its own address" in person.screen
        assert "created an account" in person.screen
        assert report.canary_seen
        assert "the old session stopped working" in report.logout
        # Everything that matters is in the other part.
        api = "http://localhost:8000"
        results = {(p.path, p.result) for p in report.pages}
        assert {(f"{api}/me", "protected"), (f"{api}/recipes/0", "protected")} <= results
        # The pages don't use these two, so they only get a quick look.
        assert report.well_known_only_ports == ["monitor on port 9090", "quiet on port 9100"]
        assert report.untested_ports == []
        # Four containers with 13 addresses each, so nothing is asked twice.
        assert report.well_known_addresses == "1 of the 52 are open"
        assert ("http://localhost:9100/metrics", "protected") in results
        [finding, numbers] = report.findings
        assert finding.verdict == Verdict.CONFIRMED
        assert all(path.startswith(f"{api}/print/") for path in finding.paths)
        assert numbers.verdict == Verdict.REVIEW
        assert numbers.paths == ["http://localhost:9090/metrics"]
        shown = [
            subprocess.run(
                shlex.split(each.curl), capture_output=True, text=True, timeout=30, check=True
            ).stdout
            for each in report.findings
        ]
        assert re.search(r"<h1>unlatched-[0-9a-f]{8}</h1>", shown[0])
        assert re.search(r"^# (HELP|TYPE) \w", shown[1], re.MULTILINE)
        # On this machine, port 8000 can be the live app. We only open one port, and not that one.
        [folder] = state_dir.iterdir()
        ports = docker("ps", "--filter", f"label={LABEL}={folder.name}", "--format", "{{.Ports}}")
        [ours] = re.findall(r"\S+->", ports)
        assert re.fullmatch(r"127\.0\.0\.1:\d+->", ours)
        assert ours not in ("127.0.0.1:3000->", "127.0.0.1:8000->")
    finally:
        for run in state_dir.iterdir():
            sandbox.cleanup(run.name)


@pytest.mark.docker
def test_a_wrong_login_is_a_failure_and_not_a_clean_result(state_dir):
    with pytest.raises(SandboxError, match="did not accept"):
        run_app(TIGHT, FakePerson(interactive=False), Options(login=("nobody", "wrong")))
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_a_part_that_stopped_is_shown_when_the_browser_cannot_get_in(tmp_path):
    # An app without its database often can't let anyone in, so that is what the user has to know.
    path = tmp_path / "docker-compose.yml"
    image = "python:3-alpine"
    web = {"image": image, "command": ["python3", "-m", "http.server", "80"], "expose": ["80"]}
    db = {"image": image, "command": ["sh", "-c", "echo no password was given; exit 1"]}
    path.write_text(json.dumps({"services": {"web": web, "db": db}}))
    person = FakePerson(interactive=False)
    with pytest.raises(SandboxError, match="could not get in"):
        run_app(path, person)
    assert "db stopped with an error" in person.screen
    assert "no password was given" in person.screen


@pytest.mark.docker
def test_a_person_takes_over_when_the_browser_cannot_get_in(monkeypatch):
    stopped = []
    close = AutomaticBrowser.close
    monkeypatch.setattr(AutomaticBrowser, "close", lambda self: (close(self), stopped.append(1)))

    def look(url):
        # An open page could keep asking for things, and that would end up in this recording.
        assert stopped
        httpx.get(url)

    # yes: start. The other steps are left out on purpose, so go on anyway.
    person = FakePerson(steps=[look])
    report = run_app(TIGHT, person, Options(login=("nobody", "wrong")))
    assert "could not get in" in person.screen
    assert person.steps == []
    assert address(person)
    assert "your own browser" in report.opened_by


@pytest.mark.docker
def test_the_browser_only_reaches_the_app(run_id):
    url = start(run_id, TIGHT, entry=("notes", 8000))
    script = (
        "import socket, sys\n"
        "for host, port in ((sys.argv[1], int(sys.argv[2])), ('1.1.1.1', 443)):\n"
        "    try: socket.create_connection((host, port), 2); print('reached', host)\n"
        "    except OSError: pass\n"
        "socket.create_connection(('unlatched-proxy', 8080), 2); print('proxy')\n"
    )
    gateway = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    port = int(url.rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        output = docker("exec", visitor.name, "python3", "-c", script, gateway, "22")
    assert output == "proxy"


# Everyone can sign up, and each page tries to reach this container without our proxy in between.
# It isn't called `web`, because the browser only opens that name with HTTPS.
CURIOUS = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Curious(BaseHTTPRequestHandler):
    def do_GET(self):
        ours = [value for name, value in self.headers.items() if name.lower().startswith("x-unl")]
        visitor = "account" if "in=1" in self.headers.get("Cookie", "") else "visitor"
        print(visitor, self.headers["Host"], self.path, "SEEN" if ours else "", flush=True)
        away = self.path == "/away"
        self.send_response(303 if away or self.command == "POST" else 200)
        self.send_header("Location", "http://shop:8000/direct" if away else "/")
        if self.command == "POST":
            self.send_header("Set-Cookie", "in=1")
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        page = "<img src='http://shop:8000/picture'><iframe src='/away'></iframe>"
        form = "<input type=password name=a><input type=password name=b><button>Sign up</button>"
        form = f"<form method=post>{form}</form>"
        page += "<a href=/x>Log out</a>" if visitor == "account" else form
        self.wfile.write(page.encode())

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.do_GET()

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("", 8000), Curious).serve_forever()
"""


@pytest.mark.docker
def test_the_app_never_sees_how_we_hide_a_visit(run_id, tmp_path):
    (tmp_path / "server.py").write_text(CURIOUS)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    app.write_text(json.dumps({"services": {"shop": service}}))
    port = int(start(run_id, app, entry=("shop", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("before")["ok"]
        before = time.time()
        assert visitor.do("enter")["how"] == "created an account"
    log = sandbox.app_logs(run_id, lines=1000)
    assert "SEEN" not in log
    # The visits really happened, and tried to get out.
    after = log.partition("account ")[2]
    assert f"visitor 127.0.0.1:{port} / " in after
    assert f"visitor 127.0.0.1:{port} /away" in after
    # Our proxy stops the redirect, and the browser itself can't reach this container.
    assert "shop:8000" not in log
    assert "http://shop:8000/picture" in visitor.not_reached
    # And the visit that is not ours is not in the recording.
    requests = load_recording(sandbox.recording_file(run_id))
    sent = [e for e in requests if e.started > before]
    signed_up = next(e.started for e in sent if e.method == "POST")
    assert not [e for e in sent if e.started > signed_up and e.path == "/" and not e.sent_cookies]


# A list for everyone, without a login. OTHERS has more pages, and MORE is on every page.
OPEN_LIST = """
import secrets
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

ITEMS, MORE, OTHERS, APART = {}, "", {}, False
ADD = "<form method=post action=/items><input name=item><button>Add</button></form>"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        who = self.headers.get("Cookie", "who=new").partition("=")[2] if APART else ""
        status, page = OTHERS.get(self.path, (200, ""))
        if self.path == "/list":
            page = "".join(f"<li>{escape(item)}</li>" for item in ITEMS.get(who, []))
        elif self.path == "/":
            page = ADD
        elif not page:
            status = 404
        links = "<a href=/>Home</a> <a href=/list>Everything</a> "
        self.answer(status, f"<title>Things</title><h1>Things to buy</h1>{links}{MORE}{page}")

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.startswith("/import/"):
            self.answer(400, "We can't read this file")
            return
        form = parse_qs(body.decode())
        who = secrets.token_hex(8) if APART else ""
        ITEMS.setdefault(who, []).extend(form.get("item", []))
        self.answer(303, "", [("Location", "/list"), ("Set-Cookie", f"who={who}")])

    def answer(self, status, page, headers=()):
        self.send_response(status)
        for name, value in [*headers, ("Content-Type", "text/html")]:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(page.encode())))
        self.end_headers()
        self.wfile.write(page.encode())


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
"""
# Every page has a field to import something, and the app never takes our files there.
IMPORT = """<input type=file id=import accept=".docx,application/zip"><script>
document.getElementById("import").onchange = event => {
  const body = new FormData();
  body.append("file", event.target.files[0]);
  fetch("/import/" + Date.now(), {method: "POST", body});
};
</script>"""
LOGIN_FORM = "<form><input name=user><input type=password name=password><button>Go</button></form>"
LOCK = "<form><label>New password for this app <input type=password name=new></label></form>"
ICON = "<button><i class='fa fa-user'></i></button>"


@pytest.mark.docker
@pytest.mark.parametrize(
    ("changes", "is_open", "password_page"),
    [
        ({}, True, ""),
        ({"MORE": "<a href=/lock>Settings</a>", "OTHERS": {"/lock": (200, LOCK)}}, True, "/lock"),
        # There is a login, but no page leads to it. What we say has to be true then too.
        ({"OTHERS": {"/hidden-door": (200, LOGIN_FORM)}}, True, ""),
        # Here we may not say that everyone can see everything.
        ({"MORE": ICON}, False, ""),
        ({"APART": True}, False, ""),
        ({"MORE": "<a href=/safe>Safe</a>", "OTHERS": {"/safe": (403, "No")}}, False, ""),
        ({"MORE": "<a href=/door>Door</a>", "OTHERS": {"/door": (200, LOGIN_FORM)}}, False, ""),
        # No page leads to this login either, but we try this address ourselves.
        ({"OTHERS": {"/login": (200, LOGIN_FORM)}}, False, ""),
    ],
)
def test_an_app_without_a_login(run_id, tmp_path, changes, is_open, password_page):
    server = OPEN_LIST
    for name, value in changes.items():
        server = server.replace("\n\n\nclass", f"\n{name} = {value!r}\n\n\nclass", 1)
    (tmp_path / "server.py").write_text(server)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    app.write_text(json.dumps({"services": {"things": service}}))
    port = int(start(run_id, app, entry=("things", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("before")["ok"]
        answer = visitor.do("enter")
        found_login = "/login" in changes.get("OTHERS", {})
        why = "could not create an account or log in" if found_login else NO_LOGIN["why"]
        assert answer["why"] == why
        if "no_login" not in answer:  # before that, it already came across something
            assert not is_open
            return
        assert visitor.do("use", seconds=90)["made"]
        assert visitor.do("pause")["ok"]
        answer = visitor.do("visit")
    page = "/list" if is_open else ""
    found = {"open": is_open, "page": page, "password_page": password_page}
    assert answer == {"ok": True, **found}


@pytest.mark.docker
def test_a_field_that_is_on_every_page_and_takes_no_file(run_id, tmp_path):
    pages = {f"/{name}": (200, f"<h2>All about {name}</h2>") for name in ("tea", "rice", "corn")}
    links = "".join(f"<a href={page}>{page}</a> " for page in pages)
    server = OPEN_LIST
    for name, value in {"MORE": links + IMPORT, "OTHERS": pages}.items():
        server = server.replace("\n\n\nclass", f"\n{name} = {value!r}\n\n\nclass", 1)
    (tmp_path / "server.py").write_text(server)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    app.write_text(json.dumps({"services": {"things": service}}))
    port = int(start(run_id, app, entry=("things", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("before")["ok"] and visitor.do("enter")["no_login"]
        answer = visitor.do("use", seconds=90)
    paths = [e.path for e in load_recording(sandbox.recording_file(run_id))]
    assert set(pages) <= {*paths}
    # Once, and once more after we made something.
    assert 1 <= len([path for path in paths if path.startswith("/import/")]) <= 2
    assert answer["failed_uploads"]


# A page that tries to go around our proxy, by every name and address of its own container.
AROUND = """
import socket
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NAME = socket.gethostname()
HOSTS = ["shop", NAME, socket.gethostbyname(NAME)]
PAGE = '''<h1>Shop</h1><script>
for (const host of HOSTS) {
  const at = `http://${host}:8000/around/`;
  fetch(at + "fetch", {mode: "no-cors"}).catch(() => 0);
  document.body.append(Object.assign(new Image(), {src: at + "picture"}));
  document.body.append(Object.assign(document.createElement("iframe"), {src: at + "frame"}));
  window.open(at + "window");
  new WebSocket(at.replace("http", "ws") + "socket");
  const code = `fetch("${at}worker", {mode: "no-cors"}).catch(() => 0)`;
  new Worker(URL.createObjectURL(new Blob([code])));
  // A video call goes to an address in numbers, and with UDP.
  const call = new RTCPeerConnection({iceServers: [{urls: `stun:${host}:9000`}]});
  call.createDataChannel("x");
  call.createOffer().then(offer => call.setLocalDescription(offer));
}
fetch("/normal");
</script>'''.replace("HOSTS", str(HOSTS))

class Around(BaseHTTPRequestHandler):
    def do_GET(self):
        print("GOT", self.path, flush=True)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(PAGE.encode() if self.path == "/" else b"hello")

    def log_message(self, *args):
        pass

def listen():
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(("", 9000))
    while server.recv(4096):
        print("GOT /around/call", flush=True)

Thread(target=listen, daemon=True).start()
print("HOSTS", *HOSTS, flush=True)
ThreadingHTTPServer(("", 8000), Around).serve_forever()
"""


@pytest.mark.docker
def test_pages_can_not_go_around_our_proxy(run_id, tmp_path):
    (tmp_path / "server.py").write_text(AROUND)
    app = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["python3", "/server.py"]}
    service |= {"ports": ["8000:8000"], "volumes": ["./server.py:/server.py:ro"]}
    app.write_text(json.dumps({"services": {"shop": service}}))
    port = int(start(run_id, app, entry=("shop", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("before")["ok"]
    log = sandbox.app_logs(run_id, lines=1000)
    assert "GOT /normal" in log
    assert "/around/" not in log
    [hosts] = re.findall("HOSTS (.+)", log)
    assert len(set(hosts.split())) == 3
    for host in hosts.split():
        seen = {a.rpartition("/")[2] for a in visitor.not_reached if f"//{host}:8000/" in a}
        assert seen >= {"fetch", "picture", "frame", "window", "socket", "worker"}
    assert visitor.contacted == set()


@pytest.mark.docker
def test_a_page_that_goes_around_our_proxy_is_not_a_clean_result(tmp_path):
    # `tight`, but everyone can read all notes at an address that only containers can reach.
    server = (TIGHT.parent / "server.py").read_text()
    for old, new in (
        (
            '        if path == "/about":\n',
            '        if path == "/open/notes":\n            self.answer(str(NOTES))\n'
            '        elif path == "/about":\n',
        ),
        ("            self.page(NOTES_PAGE)\n", "            self.page(NOTES_PAGE + OPEN)\n"),
        ("class Handler(", "OPEN = \"<img src='http://notes:8000/open/notes'>\"\n\nclass Handler("),
    ):
        assert server.count(old) == 1
        server = server.replace(old, new)
    (tmp_path / "server.py").write_text(server)
    (tmp_path / "docker-compose.yml").write_text(TIGHT.read_text())
    report = run_app(tmp_path / "docker-compose.yml", FakePerson(interactive=False))
    assert report.not_reached == ["http://notes:8000/open/notes"]
    assert report.incomplete
    assert "http://notes:8000/open/notes" in to_text(report)


# One page in the real browser, without an app or a network. Then we do some steps, and look at what
# those leave in `result`.
ON_PAGE = """
import json, sys, time
sys.path.insert(0, "/unlatched")
import browser
from playwright.sync_api import sync_playwright

config, html, steps = json.loads(sys.stdin.read())
sent = []

def app(route):
    request = route.request
    if request.method == "POST":
        sent.append([request.url.rpartition("/")[2], request.post_data])
    route.fulfill(content_type="text/html", body=html)

with sync_playwright() as playwright:
    visitor = browser.Visitor(playwright.chromium.launch(args=browser.ARGUMENTS), config)
    visitor.context.route("**/*", app)
    visitor.deadline = time.monotonic() + 60
    visitor.open("/")
    page, body = visitor.page, visitor.page.locator("body")
    result = {}
    exec(steps)
    print(json.dumps(result))
"""


def on_page(html, steps):
    config = {
        **{"address": "127.0.0.1:1", "places": [], "container_ports": {}, "canary": CANARY},
        **{"password": "Secret-1", "given_logins": [], "common_logins": [], "only_given": False},
        **{"network": "172.20.0.0/16", "not_recorded": ""},
    }
    done = subprocess.run(
        [
            *("docker", "run", "--rm", "--interactive", "--network", "none"),
            *("--volume", f"{automatic.SCRIPT}:/unlatched/browser.py:ro"),
            *("--volume", f"{download_packages()}:/unlatched/packages:ro"),
            *("--env", "PYTHONPATH=/unlatched/packages", "--env", "PYTHONDONTWRITEBYTECODE=1"),
            *(automatic.IMAGE, "python3", "-c", ON_PAGE),
        ],
        input=json.dumps([config, html, steps]),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.docker
def test_readonly_means_nothing_for_a_box_to_tick():
    page = """<form><input name=a readonly><input name=b type=checkbox readonly>
<input name=c type=radio readonly><input name=d type=checkbox disabled><input name=e>
<textarea name=f readonly></textarea></form>"""
    steps = 'result["usable"] = [i["name"] for i, _ in visitor.fields() if i["visible"]]'
    assert on_page(page, steps)["usable"] == ["b", "c", "e"]


# Web components. The words of the first two are on the page around them, and those of <x-delete>
# are only inside.
COMPONENTS = """<script>
const part = (name, html) => customElements.define(name, class extends HTMLElement {
  constructor() { super(); this.attachShadow({mode: "open"}).innerHTML = html }
});
part("x-button", "<style>b { color: red }</style><button><slot></slot></button>");
part("x-field", "<label><slot></slot> <input></label>");
part("x-delete", "<b>Delete</b>");
part("x-page", "<h1>My lists</h1><p hidden>Nobody sees this</p><div><slot></slot></div>");
part("x-row", "<x-field>Item</x-field><x-button>Add</x-button>");
part("x-danger", "<x-field>Item</x-field><x-button>Delete list</x-button>");
part("x-error", "<p role=alert>That name is taken</p>");
const pressed = [];
addEventListener("click", event => {
  const button = event.composedPath().find(e => e.localName === "button");
  if (button) pressed.push(button.getRootNode().host?.innerText || button.id || "?");
});
addEventListener("keydown", event => pressed.push(event.key));
</script>"""
FORM = "<form onsubmit='return false'><input name=title>{}</form>"


@pytest.mark.docker
@pytest.mark.parametrize(
    ("buttons", "pressed"),
    [
        ("<x-button>Delete account</x-button>", []),
        ("<x-button>Delete account</x-button><x-button>Save</x-button>", ["Save"]),
        ("<button id=inside><x-delete></x-delete></button>", []),
        ("<x-button><i class='bi bi-trash'></i></x-button>", []),
        ("<x-button label=Delete></x-button>", []),
        ("<button id=icon><x-icon icon='mdi:trash-can'></x-icon></button>", []),
        # Without any words or clue, it is still the button of our form.
        ("<x-button id=plain></x-button>", ["?"]),
    ],
)
def test_the_words_on_a_web_component_are_read_before_we_press_it(buttons, pressed):
    steps = """
visitor.fill(page.locator("form"), "a text")
visitor.send(page.locator("form"))
result["pressed"] = page.evaluate("pressed")
visitor.open("/?again")
visitor.find_log_out(nameless=True)
result["to log out"] = page.evaluate("pressed")
"""
    found = on_page(COMPONENTS + FORM.format(buttons), steps)
    assert found["pressed"] == pressed
    assert "Delete" not in str(found["to log out"])


@pytest.mark.docker
def test_the_words_and_fields_of_web_components_are_read():
    page = "<x-page><x-field>Email</x-field><x-button>Create my home</x-button></x-page>"
    steps = """
result["text"] = visitor.look(page)[1]
result["lines"] = visitor.lines()
result["errors"] = page.evaluate(browser.READ_ERRORS, True)
result["buttons"] = [info["label"] for info, _ in visitor.controls()]
result["fields"] = [info["label"] for info, _ in visitor.fields()]
result["said"] = visitor.label(page.locator("button"))
"""
    assert on_page(COMPONENTS + page + "<x-error></x-error>", steps) == {
        "text": "My lists Email Create my home That name is taken",
        "lines": ["My lists", "Email Create my home", "That name is taken"],
        "errors": ["That name is taken"],
        "buttons": ["Create my home"],
        "fields": ["Email"],
        "said": "Create my home",
    }


# A page with a field for a file, and one for a text. What it sends goes to /files and /texts.
SENDS = """<script>
const send = (path, body) => fetch(path, {method: "POST", body}).then(() => location.reload());
const pick = field => send("/files", field.files[0]);
</script>"""
LOOSE_FILE = "<input type=file onchange='pick(this)'>"
LOOSE_TEXT = "<div><input placeholder=Title id=text><button onclick='send(`/texts`, text.value)'>"
LOOSE_TEXT += "Save</button></div>"
FILE_FORM = """<form onsubmit='event.preventDefault(); send("/files", file.files[0])'>
<input type=file id=file><button>Send</button></form>"""
TEXT_FORM = "<form action=/texts method=post><input name=title><button>Save</button></form>"


@pytest.mark.docker
@pytest.mark.parametrize(
    ("page", "takes", "files", "accepted"),
    [
        (LOOSE_FILE + LOOSE_TEXT, "after a text", 4, 2),
        (FILE_FORM + TEXT_FORM, "after a text", 4, 2),
        # Once more, and not again and again.
        (LOOSE_FILE + LOOSE_TEXT, "never", 4, 0),
        # Here is no reason to try it again.
        (LOOSE_FILE + LOOSE_TEXT, "always", 2, 2),
        (FILE_FORM + TEXT_FORM, "always", 2, 2),
        (LOOSE_FILE, "after a text", 2, 0),
        (FILE_FORM, "never", 2, 0),
        # The text was already there when we chose the file, so that is not what the app misses.
        (TEXT_FORM + FILE_FORM, "never", 2, 0),
    ],
)
def test_a_file_is_tried_again_after_we_made_something(page, takes, files, accepted):
    steps = """
got = []

def answer(route):
    if route.request.method == "GET":
        return route.fulfill(content_type="text/html", body=html)
    got.append(route.request.url.rpartition("/")[2])
    takes = {"always": True, "never": False, "after a text": "texts" in got}[TAKES]
    route.fulfill(status=200 if takes or got[-1] == "texts" else 409, body="")

visitor.context.route("**/*", answer)
visitor.canary_file = lambda picture: {
    "name": "a.png", "mimeType": "image/png", "buffer": b"picture" if picture else b"text"
}
visitor.create_things(page.url)
result["files"], result["accepted"] = got.count("files"), visitor.accepted
"""
    found = on_page(SENDS + page, steps.replace("TAKES", repr(takes)))
    assert found == {"files": files, "accepted": accepted}


# A form that only sends something if CHECK is true. CHOOSE is a list that a page makes itself.
CHECKED_FORM = """<form><input name=title placeholder=Title>FIELD<button>Save</button></form>
<script>
const form = document.querySelector("form");
form.onsubmit = event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(form));
  if (CHECK) fetch("/saved", {method: "POST", body: JSON.stringify(data)});
};
</script>"""
CHOOSE = """<BOX role=combobox id=kind placeholder=Kind></BOX>
<input type=hidden name=kind id=chosen><ul role=listbox id=list></ul><script>
const kinds = KINDS;
const open = () => {
  const text = kind.value || "";
  list.innerHTML = "";
  if (text.length < LEAST) return;
  const found = kinds.filter(name => name.toLowerCase().includes(text.toLowerCase()));
  if (CREATES && text && !found.length) found.push(`Create "${text}"`);
  for (const name of found) {
    const item = document.createElement("li");
    item.role = "option"; item.textContent = name;
    item.onclick = () => { chosen.value = name; kind.value = name; list.innerHTML = "" };
    list.append(item);
  }
};
kind.onclick = kind.oninput = open;
</script>"""


def choose(box="input", kinds=("Animals", "Plants"), least=0, creates="false"):
    if box == "button":
        page = CHOOSE.replace("<BOX", "<button type=button").replace("</BOX>", "Kind</button>")
    else:
        page = CHOOSE.replace("<BOX", "<input").replace("</BOX>", "")
    page = page.replace("KINDS", json.dumps(kinds)).replace("LEAST", str(least))
    return page.replace("CREATES", creates)


OURS, IS_NUMBER, HAS_KIND = {"title": CANARY}, "/^[0-9]+$/.test(data.many)", "data.kind"


@pytest.mark.docker
@pytest.mark.parametrize(
    ("field", "check", "sent"),
    [
        # A number, because the words or the field itself ask for one.
        ("<input name=many placeholder=Amount>", IS_NUMBER, [OURS | {"many": "1"}]),
        ("<input name=many placeholder='Anzahl'>", IS_NUMBER, [OURS | {"many": "1"}]),
        ("<input name=many inputmode=decimal>", IS_NUMBER, [OURS | {"many": "1"}]),
        ("<input name=many pattern='[0-9]+'>", IS_NUMBER, [OURS | {"many": "1"}]),
        ("<input name=many type=number min=10 max=20>", IS_NUMBER, [OURS | {"many": "10"}]),
        ("<input name=many type=number max=0>", IS_NUMBER, [OURS | {"many": "0"}]),
        # Something from a list.
        (
            "<input name=kind list=all><datalist id=all><option>Animals<option>Plants</datalist>",
            "data.kind === 'Animals'",
            [OURS | {"kind": "Animals"}],
        ),
        (choose(), HAS_KIND, [OURS | {"kind": "Animals"}]),
        (choose("button"), HAS_KIND, [OURS | {"kind": "Animals"}]),
        # Some lists only show something after the first letter, or can make something new.
        (choose(least=1), HAS_KIND, [OURS | {"kind": "Animals"}]),
        (choose(creates="true"), HAS_KIND, [OURS | {"kind": f'Create "{CANARY}"'}]),
        (choose(kinds=["Delete all kinds", "Plants"]), HAS_KIND, [OURS | {"kind": "Plants"}]),
        (choose(kinds=["Delete all kinds"]), HAS_KIND, []),
        (choose(kinds=[]), HAS_KIND, []),
        # A form that works is sent as it was, and only once.
        ("<input name=many placeholder='Price list'>", "true", [OURS | {"many": CANARY}]),
        (choose(), "true", [OURS | {"kind": ""}]),
        # Something else is wrong here.
        ("<input name=other>", "false", []),
    ],
)
def test_a_form_that_needs_a_number_or_a_choice(field, check, sent):
    page = CHECKED_FORM.replace("FIELD", field).replace("CHECK", check)
    steps = """
visitor.create_things(page.url)
result["sent"] = [json.loads(body) for path, body in sent if path == "saved"]
"""
    assert on_page(page, steps)["sent"] == sent


@pytest.mark.docker
@pytest.mark.parametrize(("status", "times"), [(422, 2), (200, 1), (500, 1)])
def test_a_form_that_the_app_refuses_is_sent_once_more(status, times):
    page = CHECKED_FORM.replace("FIELD", "<input name=many placeholder=Amount>")
    steps = """
def answer(route):
    if route.request.method == "GET":
        return route.fulfill(content_type="text/html", body=html)
    sent.append(json.loads(route.request.post_data)["many"])
    route.fulfill(status=STATUS, body="")

visitor.context.route("**/*", answer)
visitor.create_things(page.url)
result["sent"] = sent
"""
    found = on_page(page.replace("CHECK", "true"), steps.replace("STATUS", str(status)))
    assert found["sent"] == [CANARY, "1"][:times]


@pytest.mark.docker
@pytest.mark.parametrize(
    ("title", "page", "pressed"),
    [
        ("Setup", "<button type=button id=go>Get started</button>", ["go"]),
        ("Setup", "<button type=button id=go>Create my home</button>", ["go"]),
        (
            "Setup",
            "<button id=copy>Import</button><button id=no>Reset</button><button id=go>Go</button>",
            ["go"],
        ),
        # Nothing here that surely goes on to a new account.
        ("Setup", "<button type=button>Upload a copy</button>", None),
        ("Setup", "<button type=button>Restore</button><button type=button>Theme</button>", None),
        ("Setup", "<button type=button>Delete all and start</button>", None),
        # The same for the button of a form, if there was nothing to fill in. "Neustart": restart.
        ("Setup", "<form onsubmit='return false'><button>Neustart</button></form>", None),
        ("Setup", "<form onsubmit='return false'><button id=go>Begin</button></form>", ["go"]),
        ("Setup", "<form onsubmit='return false'><input><button id=go>Neustart</button>", ["go"]),
        ("Setup", "<a href=/other>Create my home</a>", None),
        ("Setup", "<a href=/login>Log in</a><button type=button>Create a map</button>", None),
        ("Setup", "<input type=password><button type=button id=go>Create</button>", ["go"]),
        ("Setup", "<h1>Log in</h1><input type=password><button type=button>Go</button>", None),
        # A normal page without a login. Nobody asks us to set it up.
        ("My notes", "<button type=button>Create</button>", None),
    ],
)
def test_a_setup_can_start_with_only_a_button(title, page, pressed):
    steps = """
result["starts"] = visitor.go_to_sign_up()
if result["starts"]:
    visitor.fill_and_send(body)
result["pressed"] = page.evaluate("pressed")
"""
    found = on_page(f"<title>{title}</title>{COMPONENTS}{page}", steps)
    assert found == {"starts": pressed is not None, "pressed": pressed or []}


@pytest.mark.docker
@pytest.mark.parametrize(
    ("page", "after", "says"),
    [
        # A message without any sign that it is an error, next to labels that do have one.
        (
            "<label class=is-invalid>Email <b>(required)</b><input></label><p id=said></p>",
            "said.textContent = 'Your address is not allowed'",
            ["Your address is not allowed"],
        ),
        # A real error goes before other new texts.
        (
            "<p id=said></p><p id=other></p>",
            "other.textContent = 'Version 2'; said.role = 'alert'; said.textContent = 'Too short'",
            ["Too short"],
        ),
        # The second time, the same error is not new. But it is still the reason.
        ("<p role=alert>Too short</p>", "", ["Too short"]),
        ("<form><input required></form>", "", ["Please fill out this field."]),
    ],
)
def test_the_help_file_gets_the_message_and_not_the_labels(page, after, says):
    steps = f"""
notes = []
visitor.note, visitor.noting = lambda **step: notes.append(step), True
before, visitor.sent = visitor.lines(), []
page.evaluate({after!r})
visitor.note_answer("Send", before)
result["says"] = notes[0]["says"]
"""
    assert on_page(page, steps) == {"says": says}


TOUR = """<ul id=list></ul><input id=item><button id=add>Add</button>
<button id=page>Close</button><div role=dialog style="position: fixed; inset: 0; background: #eee">
{}</div><script>
add.onclick = () => fetch("/add", {{method: "POST", body: item.value}});
for (const button of document.querySelectorAll("[role=dialog] button"))
  button.onclick = () => button.parentElement.remove();
</script>"""


@pytest.mark.docker
@pytest.mark.parametrize(
    ("dialog", "pressed", "saved"),
    [
        ("Welcome to your list! <button id=x aria-label='Close tour'>x</button>", "x", True),
        ("Here you add things. <button id=n>Next</button><button id=s>Skip</button>", "s", True),
        # This asks something, or does something. It is no introduction.
        ("Your name? <input name=who><button id=x>Close</button>", None, False),
        ("Your trial is over. <button id=x>Close account</button>", None, False),
        # Some apps show a whole page in a dialog, and this is what you can do there.
        ("Your lists <button id=n>New list</button><button id=x>Close</button>", None, False),
        ("Files <input type=file hidden><button id=x>Close</button>", None, False),
    ],
)
def test_an_introduction_on_top_of_a_page_is_closed(dialog, pressed, saved):
    steps = """
sent.clear()
visitor.open = lambda address: None  # it opens the page again when it is done
visitor.close_tour()
result["pressed"] = page.evaluate("pressed")
visitor.use_loose_fields(page.url)
result["saved"] = sent == [["add", visitor.canary]]
"""
    found = on_page(COMPONENTS + TOUR.format(dialog), steps)
    assert found == {"pressed": [pressed] if pressed else [], "saved": saved}


@pytest.mark.docker
@pytest.mark.parametrize(
    ("page", "found"),
    [
        # A login page, on an app with "setup" in its name. The real sign-up is behind the link.
        ("<input name=user>{}<button>Log in</button></form><a href=#join>Sign up</a>", "join"),
        ("<input name=user>{}<button>Log in</button></form>", None),
        # The first page of a setup, with one password and more fields than a login has.
        ("<input name=first>{}<button>Next</button></form>", ""),
        ("<input name=first>{}<button type=button>Next</button></form>", ""),
        # An earlier account can log in, but this form still makes a new one.
        ("<input name=first>{}<button>Save</button><a href=#in>Log in</a></form>", ""),
    ],
)
def test_a_login_page_on_an_app_called_setup_is_no_sign_up(page, found):
    form = "<form onsubmit='return false'><input name=email>" + page.format("<input type=password>")
    steps = """
result["found"] = page.url.partition("#")[2] if visitor.go_to_sign_up() else None
"""
    assert on_page(f"<title>Setup manager</title>{form}", steps) == {"found": found}


SIGN_UP_BY_SCRIPT = """<a href='#/join'>Create an account</a>
<p id=said></p><input name=email><p id=more></p><button type=button id=go>Continue</button><script>
let step = 0;
go.onclick = () => {{ step += 1; said.textContent = "Message " + "x".repeat(step); {} }};
</script>"""


@pytest.mark.docker
@pytest.mark.parametrize(
    ("script", "pressed"),
    [
        # The page refuses it and says so, but it sends nothing.
        ("", 1),
        # The next step has the same field, and wants something new in it.
        ("const at = document.querySelector('input'); at.value = ''; step === 3 && at.remove()", 8),
        # Or it has no field, and only something to read.
        ("document.querySelector('input')?.remove(); if (step === 4) go.remove()", 4),
        # It was sent, and the app can say something else now.
        ("fetch('/join', {method: 'POST', body: 'x'}); if (step === 3) go.remove()", 3),
    ],
)
def test_a_sign_up_that_only_the_page_refuses_is_not_repeated(script, pressed):
    steps = """
visitor.logged_in = lambda landed=None: False
visitor.sign_up()
result["pressed"] = page.evaluate("pressed.length")
visitor.sign_up()  # this opens the page again, so it starts with 0
result["later"] = page.evaluate("pressed.length")
"""
    found = on_page(COMPONENTS + SIGN_UP_BY_SCRIPT.format(script), steps)
    assert found == {"pressed": pressed, "later": pressed if script else 0}


@pytest.mark.docker
@pytest.mark.parametrize(
    ("page", "loose", "pressed"),
    [
        ("<x-row></x-row>", [True], ["Add"]),
        # Enter can do the same as the button next to the field.
        ("<x-danger></x-danger>", [True], []),
        ("<form><x-field>Item</x-field><button id=save>Save</button></form>", [False], []),
    ],
)
def test_a_field_in_a_web_component_knows_what_is_around_it(page, loose, pressed):
    steps = """
result["loose"] = [browser.is_loose(info) for info, _ in visitor.fields()]
visitor.open = lambda address: None  # it opens the page again when it is done
visitor.use_loose_fields(page.url)
result["pressed"] = page.evaluate("pressed")
"""
    assert on_page(COMPONENTS + page, steps) == {"loose": loose, "pressed": pressed}


@pytest.mark.docker
def test_a_long_page_with_web_components_is_read_quickly():
    line = "<p><a href=/{0}><x-delete></x-delete> {0}</a><x-button>Open {0}</x-button></p>"
    page = "<x-page>" + "".join(line.format(number) for number in range(1000)) + "</x-page>"
    steps = """
started = time.monotonic()
result["controls"] = len(visitor.controls())
visitor.look(page)
result["seconds"] = time.monotonic() - started
"""
    found = on_page(COMPONENTS + page, steps)
    assert found["controls"] == 2000
    assert found["seconds"] < 5


@pytest.mark.docker
def test_a_browser_that_takes_too_long_is_removed(run_id):
    port = int(start(run_id, TIGHT, entry=("notes", 8000)).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        # By address, because another container could have the name of the proxy.
        assert ipaddress.ip_address(visitor.config["proxy"])
        assert not visitor.do("before", timeout=0.5)["ok"]
        assert docker("ps", "--all", "--quiet", "--filter", f"name=^{visitor.name}$") == ""
        assert not visitor.do("first look")["ok"]


@pytest.mark.docker
def test_servers_that_a_page_loads_something_from_are_noticed(run_id):
    port = int(start(run_id).rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        assert visitor.do("before")["ok"]
        assert visitor.contacted == {"cdn.example.com"}
        # The browser asks our DNS server too, and that is not a question of the app.
        file = sandbox.lookups_file(run_id)
        eventually(lambda: "cdn.example.com" in file.read_text(), timeout=5)
        assert "cdn.example.com" not in str(load_lookups(file, run_id, set()))


@pytest.mark.docker
def test_ctrl_c_while_the_browser_works_cleans_up(state_dir):
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "unlatched.cli", str(TIGHT), "--yes"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    run = eventually(lambda: [p.name for p in state_dir.glob("*")])[0]
    try:
        name = f"unlatched-{run}-browser"
        eventually(lambda: docker("ps", "-q", "--filter", f"name={name}"))
        time.sleep(1)
        process.send_signal(signal.SIGINT)
        assert process.wait(40) == 2
        assert docker_objects(run) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        sandbox.cleanup(run)


UPLOAD_LATER = """<form onsubmit="save(event)"><input name=title><input name=f type=file>
<button>Save</button></form><script>
const send = (address, body) => fetch(address, {method: "POST", body});
async function save(event) {
  event.preventDefault();
  const form = new FormData(document.forms[0]), file = form.get("f");
  await send("/text", JSON.stringify({title: form.get("title"), text: await file.text()}));
  if (SENDS) {
    form.delete("title");
    await send("/file", form);
  }
}
</script>"""


@pytest.mark.docker
@pytest.mark.parametrize("sends", [True, False])
def test_a_picture_that_the_page_sends_after_our_text_is_an_upload(sends):
    steps = """
content = {True: b"\\x89PNG a picture", False: visitor.canary.encode()}
visitor.canary_file = lambda picture: {
    "name": "a.png", "mimeType": "image/png", "buffer": content[picture]
}
visitor.use_forms(page.url)
result["sent"] = [address for address, _ in sent]
result["counts"] = [visitor.uploads, visitor.accepted, visitor.failed_uploads]
"""
    found = on_page(UPLOAD_LATER.replace("SENDS", str(sends).lower()), steps)
    # First the text file, and then the picture. Here we can read what was sent, and then the text
    # file proves nothing: it has only our text in it.
    once = ["text", "file"] if sends else ["text"]
    assert found == {"sent": [*once, *once], "counts": [1, 1, 0] if sends else [0, 0, 0]}
