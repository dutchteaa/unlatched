"""The automatic browser. Runs inside its own container, so it can't import the rest of unlatched.

It reads one command per line from stdin, such as {"do": "before"}, and answers with one line of
JSON. It has never seen the app before, so everything here is a guess based on words and fields that
most apps share. It only ever talks to the sandbox.
"""

import base64
import ipaddress
import json
import re
import secrets
import socket
import sys
import threading
import time
from collections import Counter
from contextlib import suppress
from email.utils import parsedate_to_datetime
from functools import cache
from urllib.parse import parse_qsl, quote, unquote, unquote_plus, urljoin, urlsplit
from urllib.request import ProxyHandler, build_opener

MAX_PLACES = 300  # that we remember of each kind, because a page can ask for endless ones
STARTED = time.time()
MAX_KEPT = 50 * 1024 * 1024  # bytes of files that we don't ask for on each page
MAX_SILENCE = 3  # seconds to wait for a form that sent nothing yet
LONG_WAITS = 120  # seconds for all visitors together, only if the app itself says how long to wait


def words(text: str) -> str:
    """Return a pattern for whole words, for all words that are not English.

    Without the ends, "thema" is also in "mathematics". An id has other ends than a sentence, such
    as in "altes_passwort" and "altesPasswort". Leave out words that are English too.

    German and Dutch also glue words together: "Kontolöschung". So a part that no English word has
    in it, such as "lösch", is not in here but next to it, and may be anywhere.
    """
    letter, new_word = r"[^\W\d_]", r"(?-i:(?<=[a-z])(?=[A-Z]))"
    return rf"(?:(?<!{letter})|{new_word})(?:{text})(?:(?!{letter})|{new_word})"


LOG_IN = re.compile(
    r"\b(log|sign)[ -]?(in|on)\b"
    r"|\b(inlog(gen)?|anmelden|einlog(gen)?)\b"
    r"|\b((se )?connecter|connexion|iniciar[ _-]?sesi[óo]n|entrar|identificarse)\b",
    re.I,
)
SIGN_UP = re.compile(
    r"\bsign[ -]?up\b|\bregist(er|ration|reren|ratie|rieren|rierung|rar(se|te)|ro)\b"
    r"|\b(create|cr[ée]er|crear)\b.{0,12}\b(account|user|compte|cuenta|usuario)\b"
    r"|\b(account\s+aanmaken|aanmaken\b.{0,12}\baccount|inschrijven)\b"
    r"|\b((benutzer)?konto\s+(erstellen|anlegen)|(erstellen|anlegen)\b.{0,12}\bkonto)\b"
    r"|\b(s['’]?inscrire|inscription|nouveau\s+compte|nueva\s+cuenta|nieuwe?\s+(account|gebruiker))\b"
    r"|\b(get started|set ?up|install(ation|eren|ieren)?|instalar|instalaci[óo]n)\b"
    r"|\beinricht(en|ung)\b",
    re.I,
)
# Only for who is in. "Salir" is not in here, because it can also mean to leave a page.
SURE_LOG_OUT = re.compile(
    r"(?<![a-z])(log|sign)[ _-]?(out|off)(?![a-z])"
    r"|(?<![a-z])(uitloggen|log[ _-]?uit|afmelden|abmelden|ausloggen|log[ _-]?aus)(?![a-z])"
    r"|(?<![a-z])((se[ _-])?d[ée]connect(er|ion)|d[ée]connexion)(?![a-z])"
    r"|(?<![a-z])((cerrar|finalizar|terminar)[ _-]?((la|mi|tu|su) )?sesi[óo]n|desconectar)(?![a-z])"
    r"|(?<![a-z])(fermer|terminer|quitter)[ _-]?((la|ma|votre|cette) )?session(?![a-z])"
    r"|(?<![a-z])(sitzung beenden|sessie be[ëe]indigen)(?![a-z])",
    re.I,
)
LOG_OUT = re.compile(rf"{SURE_LOG_OUT.pattern}|(?<![a-z])salir(?![a-z])", re.I)
# In the other languages, only if this is the whole text: "Konto auflösen" is no menu.
MENU = re.compile(
    r"account|profile|user|avatar|menu|settings|men[üú]"
    r"|^\W*((mijn|meine?|mon|mes|mis?) )?(profiel|instellingen|gebruiker|profil|einstellungen"
    r"|konto|benutzer|compte|param[èe]tres|r[ée]glages|utilisateur|cuenta|perfil"
    r"|configuraci[óo]n|ajustes|usuario)\W*$",
    re.I,
)
# A button for the menu of the whole app.
MAIN_MENU = re.compile(r"\b(menu|hamburger|navigation|drawer|bars)\b|\bmen[üú]\b", re.I)
# Losing the account or the test data would end the test. These words surely remove something.
# Watch words that mean something else in another language: no "leer" (Spanish: read), no "mull"
# (English), no "wissen" (German: knowledge) and no "Entfernung" (German: distance).
REMOVES = re.compile(
    r"delete|remove|destroy|erase|trash|uninstall|purge"
    r"|verwijder|weggooi|vernietig|l[öo]sch|entfern(?!ung)|(?<=[a-z])entfernung|zerst[öo]r"
    r"|supprim|eliminaci[óo]n|"
    + words(
        r"prullenbak|de-?install?e\w*|leegmak\w*"
        r"|papierkorb|m[üu]ll(eimer|tonne)|leeren|verwerf\w*"
        r"|effac(er|ez|ement)|d[ée]trui\w*|corbeille|d[ée]sinstall\w*|vider|purger|enlev\w*|jeter"
        r"|eliminar\w*|elimina|borrar?|destruir|destruye|papelera|desinstal\w*|vaciar|vac[ií]a"
        r"|quitar|suprimir|descartar?"
    ),
    re.I,
)
# Never open a link with these, and never press them to send a form that we filled in. The other
# languages have only the words above here: "Opslaan en afsluiten" and "Enregistrer et quitter" save
# something, and if we don't press those, a leak stays hidden.
UNSAFE = re.compile(
    rf"{REMOVES.pattern}|reset|deactivate|disable|revoke|clear"
    r"|shut ?down|restart|reboot|leave|archive|block|close\b.{0,12}\baccount"
    # Also ends ours. This is no way to log out, because "Cerrar otras sesiones" keeps it.
    r"|\b(cerrar|finalizar|terminar|fermer|terminer|quitter)\b.{0,20}\b(sesiones|sessions)\b",
    re.I,
)
# Never click on a button with these if it is not the one of our form. No "herstellen", because that
# is German for "make".
DANGER = re.compile(
    rf"{UNSAFE.pattern}|entfern"
    r"|opschon|ontkoppel|loskoppel|uitschakel|herstart|blokke"
    r"|zur[üu]cksetz|deaktivier|widerruf|ausschalt|neustart|archivier"
    # Not "Ankündigung" (an announcement), "Verkündigung" or "entsperren" (to unlock).
    r"|(?<!an)(?<!ver)kündig|(?<!ent)sperr(en|ung)"
    r"|r[ée]initialis|d[ée]sactiv|"
    + words(
        r"wis|wissen|deactiveer|deactiveren|intrekken|afsluit\w*|verlaat|verlaten|archiveer"
        r"|archiveren|opheffen|opzeggen|terugzetten|account\s+sluiten|sluit\w*\b.{0,12}\baccount"
        r"|müll|herunterfahr\w*|neu start\w*|verlass\w*|sperr\w*|kundig\w*|trenn\w*"
        r"|konto\s+schlie[ßs]\w*|schlie[ßs]\w*\b.{0,12}\bkonto"
        r"|r[ée]voqu\w*|[ée]teindre|arr[êe]ter|red[ée]marr\w*|quitter|bloquer|cl[ôo]tur\w*"
        r"|r[ée]sili(er|ez|ation)|retirer|d[ée]sabonn\w*|fermer\b.{0,12}\bcompte"
        r"|restablec\w*|reinici\w*|inhabilit\w*|revocar|limpiar|apagar|abandonar|archivar"
        r"|bloquear|dar de baja|desvincul\w*|anular|cerrar\b.{0,12}\bcuenta"
    ),
    re.I,
)
OTHER_LOGIN = re.compile(
    r"google|github|gitlab|facebook|apple|microsoft|sso|openid|oauth|saml", re.I
)
# That also matches "Microsoft Office" and "Espresso". This is only true if it is about a login: a
# name with nothing else, a word such as "with" before it, or a word that is only used for logins.
LOGIN_WITH = re.compile(
    rf"^\W*((?:{OTHER_LOGIN.pattern}|entra|azure|id)\W*)+$"
    rf"|\b(with|via|using|met|mit|avec|con|über)\b.{{0,20}}\b({OTHER_LOGIN.pattern})\b"
    r"|(?<![a-z])(sso(?![a-z])|openid|oauth|saml)",
    re.I,
)
LOGIN_ADDRESS = re.compile(
    r"(?<![a-z])(auth|connect|oidc|openid|oauth2?|saml2?|sso)(?![a-z])", re.I
)
# In the other languages, only a clear pattern counts: "Maak een lijst", but not "Maak lijst leeg",
# and "Neue Notiz", but not "Neu aufsetzen" (set up again).
ADD = re.compile(
    r"^\W*(new|add|create|compose|write|upload|start)\b|^\W*\+\W*$|\b(add|new)$"
    r"|^\W*(nieuw[ae]?|(maak|schrijf) een|neue[rs]?|nouve(?:au|lle)|ajouter|cr[ée]er|r[ée]diger"
    r"|[ée]crire|t[ée]l[ée]verser|nuev[oa]|a[ñn]adir|agregar|crear(?! de nuevo)|escribir"
    r"|redactar)\b"
    r"|^\W*(neu|subir)\W*$"
    # Not "Index neu erstellen", which makes it again.
    r"|(?<! neu )\b(toevoegen|aanmaken|schrijven|uploaden|hinzuf[üu]gen|erstellen|anlegen"
    r"|verfassen|schreiben|hochladen)\W*$",
    re.I,
)
# Clues on icon-only buttons (id, svg title, icon class). Unknown icons are never clicked.
ICON_ADD = re.compile(
    r"\b(new|add|plus|create|compose|write|upload"
    r"|nieuw[ae]?|toevoegen|aanmaken|uploaden"
    r"|neue[rs]?|hinzuf[üu]gen|erstellen|anlegen|hochladen"
    r"|nouve(?:au|lle)|ajouter|cr[ée]er|t[ée]l[ée]verser"
    r"|nuev[oa]|a[ñn]adir|agregar|crear)\b",
    re.I,
)
# One of these next to it, and the icon does something else: "user minus" removes someone, and a
# plus that is turned ("plus rotate 45") closes something.
OTHER_ICON = re.compile(
    r"\b(close|minus|rotate|x|xmark|times|cross|cancel|slash|ban|kick|mute|stop|kill|end|reject"
    r"|deny|decline|unlink|unfollow|check|lock|unlock)\b",
    re.I,
)
SEND = re.compile(
    r"\b(save|create|add|submit|post|publish|send|upload|continue|next|finish|done|ok|install"
    r"|set ?up|register|sign ?up|log ?in|sign ?in|start|confirm|go"
    r"|opslaan|bewaren|aanmaken|toevoegen|versturen|verzenden|plaatsen|publiceren|uploaden"
    r"|doorgaan|verder|volgende|voltooien|klaar|installeren|instellen|registreren|inloggen"
    r"|aanmelden|starten|bevestigen"
    r"|speichern|erstellen|anlegen|hinzuf[üu]gen|absenden|senden|ver[öo]ffentlichen|hochladen"
    r"|weiter|fortfahren|fertig(stellen)?|abschlie[ßs]en|installieren|einrichten|registrieren"
    r"|anmelden|einloggen|best[äa]tigen"
    r"|enregistrer|sauvegarder|cr[ée]er|ajouter|envoyer|soumettre|publier|t[ée]l[ée]verser"
    r"|continuer|suivant|terminer(?!.{0,20}\bses)|fini|inscrire|connecter|d[ée]marrer|confirmer|valider"
    r"|guardar|crear|a[ñn]adir|agregar|enviar|publicar|subir|continuar|siguiente"
    r"|finalizar(?!.{0,20}\bses)|listo|instalar|registrarse|iniciar|entrar|confirmar|aceptar)\b",
    re.I,
)
NEXT = re.compile(
    r"\b(next|continue|proceed|finish|complete"
    r"|volgende|doorgaan|verder|voltooien|afronden"
    r"|weiter|fortfahren|n[äa]chste[rs]?|fertig(stellen)?|abschlie[ßs]en"
    # Not "Finalizar sesión", which logs out.
    r"|suivant|continuer|poursuivre|terminer(?!.{0,20}\bses)|achever"
    r"|siguiente|continuar|proseguir|finalizar(?!.{0,20}\bses)|completar)\b",
    re.I,
)
SETUP = re.compile(
    r"\b(set ?up|install(ation|er|eren|ieren)?|instalar|instalaci[óo]n|wizard|first run"
    # Not "assistant", because that is also something to chat with.
    r"|onboarding|installatie|instellen|eerste keer|einricht(en|ung)|ersteinrichtung"
    r"|premi[èe]re (utilisation|connexion)|configuraci[óo]n inicial)\b",
    re.I,
)
# A setup can also put back what another copy of the app had. Then the logins of that one count.
RESTORES = re.compile(
    r"restor|recover|migrat|\b(import|upload)\b"
    r"|terugzetten|importe(er|ren)|wiederherstell|importier|restaur(er|ar|aci)|r[ée]cup[ée]r|importar|"
    + words(r"herstel(len)?|importer|migrer|migrar"),
    re.I,
)
GO_AWAY = re.compile(
    r"^\W*(skip(?! to\b)|ignore|got it|not now|maybe later|later|no thanks|dismiss"
    r"|close(?!.{0,15}\b(account|sessions?)\b)"
    r"|overslaan|niet nu|nee bedankt|[üu]berspringen|nicht jetzt|nein danke"
    r"|passer(?=\W*$| l['’]| cette\b)|pas maintenant|non merci"
    r"|omitir|saltar(?! al?\b)|ahora no|no gracias)\b"
    # Only without anything after it: "Cerrar todas las sesiones" logs out, and "Fermer le projet"
    # is not about a message either.
    r"|^\W*(sluiten|schlie[ßs]en|fermer|cerrar|negeren|ignorieren|ignorer|ignorar"
    r"|begrepen|verstanden|compris|entendido|sp[äa]ter|plus tard|m[áa]s tarde)\W*$",
    re.I,
)
NOT_AWAY = re.compile(f"{DANGER.pattern}|{LOG_OUT.pattern}", re.I)
# In the other languages, only if this is the whole text: "Opslaan en terug" saves something.
NOT_SEND = re.compile(
    r"cancel|back|show|hide|forgot|help|language|theme"
    r"|^\W*(annuleer|annuleren|terug|toon|tonen|weergeven|verberg|verbergen|vergeten|hulp|taal"
    r"|abbrechen|zur[üu]ck|anzeigen|ausblenden|vergessen|hilfe|sprache"
    r"|annuler|retour|afficher|montrer|masquer|oubli[ée]e?|langue|th[èe]me"
    r"|cancelar|volver|atr[áa]s|mostrar|ocultar|ayuda|idioma|thema|tema"
    r"|(thema|design) (wijzigen|[äa]ndern|wechseln)|changer (de |le )?th[èe]me"
    r"|cambiar (de |el )?tema)\W*$"
    # "Back to the login", but not "Volver a enviar" (send it again).
    r"|^\W*(terug naar|zur[üu]ck zu[mr]?|retour (à|aux?)|volver al)\b.*",
    re.I,
)
# A field for the code that some apps want in their setup, but not for a postal code.
# Leave out Spanish "clave", which also means password.
CODE = re.compile(
    # The last part of a longer word: "Einrichtungsschlüssel". No English word has these in it.
    r"secret|token|code|sleutel|schl[üu]ssel|" + words(r"geheim\w*|cl[ée]|jeton|c[óo]digo"),
    re.I,
)
API_KEY = re.compile(r"api[ _-]?key|(?<![a-z])key(?![a-z])", re.I)  # of another service
OTHER_CODE = re.compile(
    r"post|zip|country|\barea|phone|currency|language|promo|coupon|"
    + words(
        r"plz|land(es)?code|telefoon\w*|valuta|taal|korting\w*|vorwahl|telefon\w*|w[äa]hrung"
        r"|sprache|gutschein\w*|rabatt\w*|code (du )?pays|t[ée]l[ée]phone|langue|réduction"
        r"|pa[íi]s|tel[ée]fono|moneda|idioma|descuento|cup[óo]n"
    ),
    re.I,
)
# Other names for the field with a code from an email. That is not the code of a setup.
MAILED_CODE = re.compile(
    r"(?<![a-z])(otp|pin)(?![a-z])|\bdigits?\b|cijfers|ziffern|chiffres|d[íi]gitos", re.I
)
# How forms that change a password name their fields.
OLD_PASSWORD = re.compile(
    r"current|existing|old"
    r"|(huidige?|bestaande?|oude?)wachtwoord|(aktuelles|bisheriges|altes)(passwort|kennwort)"
    r"|motdepasse(actuel|existant)|ancienmotdepasse|"
    + words(
        r"huidige?|bestaande?|oude?|aktuelle[sn]?|bisherige[sn]?|alte[sn]?|passwort[ _-]?alt"
        r"|actuel|existant|ancien|(contrase[ñn]a|password|clave)[ _-]?(actual|anterior|antigua)"
    ),
    re.I,
)
NEW_PASSWORD = re.compile(
    r"new|confirm|repeat|again"
    r"|bevestig|herhaal|herhal(en|ing)|wiederhol|best(ä|ae?)tig"
    r"|nieuwe?wachtwoord|neues(passwort|kennwort)|nouveaumotdepasse|nuevacontrase[ñn]a|"
    + words(r"nieuwe?|neue?[sn]?|nouveau|nouvel|r[ée]p[ée]te[rz]|nuev[oa]|repetir|repit[ae]"),
    re.I,
)
# First step of a two-step login asks for an email or name, not a search or a newsletter.
LOGIN_FIELD = re.compile(
    r"mail|user|login|account|identifier"
    r"|gebruiker|benutzer|utilisateur|usuario|identifiant|konto|cuenta|correo|" + words("compte"),
    re.I,
)
NOT_LOGIN_FORM = re.compile(
    r"newsletter|subscrib|mailing|updates|contact|comment|feedback"
    r"|nieuwsbrief|abonner|abonnier|kontakt|kommentar|bolet[íi]n|suscrib|comentario",
    re.I,
)
# What to fill in, and which boxes to tick.
TERMS = re.compile(
    r"agree|terms|accept|privacy|consent"
    r"|voorwaarden|toestemming|bedingungen|zustimm|datenschutz|"
    + words(
        r"akkoord|einverstanden|conditions (d|g[ée]n)\w*|confidentialit[ée]|acepto|aceptar"
        r"|t[ée]rminos|condiciones|privacidad"
    ),
    re.I,
)
WEB_ADDRESS = re.compile(
    # Some fields only have an example as their name.
    r"\burl\b|website|link|webseite|https?://|" + words(r"site web|sitio web|enlace"),
    re.I,
)
USER_NAME = re.compile(
    r"user|login|nick|gebruiker|benutzer|utilisateur|usuario|" + words(r"identifiant|pseudo"), re.I
)
ANY_NAME = re.compile(rf"{USER_NAME.pattern}|name|mail|naam|" + words(r"nom|nombre|correo"), re.I)
# An app with accounts often has one of these, also if we can't find its login.
ACCOUNT = re.compile(
    words(
        r"accounts?|profiles?|users?|avatar|profiel|gebruikers?|profil|konto|benutzer"
        r"|compte|utilisateurs?|cuenta|perfil|usuarios?"
    ),
    re.I,
)
# These want a number, also if they are normal text fields.
AMOUNT = re.compile(
    words(
        r"amounts?|quantity|qty|prices?|costs?|servings|portions"
        r"|aantal|hoeveelheid|bedrag|prijs|porties|anzahl|menge|betrag|preis|portionen"
        r"|quantit[ée]|montant|prix|cantidad|importe|precio|raciones|porciones"
    ),
    re.I,
)
# Also used in JavaScript, so keep it simple. "Such as" is no search field.
SEARCH = r"^(search|filter)|^(zoek\w*|suchen?|recherche[rz]?|chercher|buscar?|filtrer|filtrar)\b"

LOGIN_PATHS = ("/login", "/signin", "/auth/login", "/user/login", "/admin", "/account/login")
SIGNUP_PATHS = ("/signup", "/register", "/setup", "/install", "/auth/register", "/auth/signup")
OTHER_PICTURES = re.compile(r"image/|\.(jpe?g|gif|webp|svg|avif|heic|bmp|ico)\b", re.I)

CONTROLS = (
    "a, button, summary, input[type=submit], input[type=button], [role=button], "
    "[role=menuitem], [role=link], [role=tab], [aria-haspopup], [data-bs-toggle], [data-toggle]"
)
FIELDS = "input, textarea, select, [contenteditable=true], [contenteditable='']"
LISTS = "[role=combobox]:not(input), button[aria-haspopup=listbox]"  # to choose from
DIALOGS = "[role=dialog]:visible, dialog[open]"

REFUSED = "could not create a second account"
APP_FAILED = "not tested: the app answered with an error"
TOO_MANY = "not tested: the app said that there were too many requests"
UNCLEAR = "the app did not show if"  # and then what we tried
VERIFY_EMAIL = "the app wants to verify your email address, and no email can arrive in the sandbox"
CAPTCHA = "the sign-up page has a captcha"
NO_LOGIN = "found no login or sign-up page"
ONLY_ERRORS = "the app only answered with errors"
NOTHING_SENT = "the page sent nothing after we filled in its form"
EVERY_PAGE_FAILED = "every page that we opened gave an error"  # and then its status
TOO_MANY_REQUESTS = "the app said that there were too many requests"

VERIFY_EMAIL_TEXT = re.compile(
    r"\bverif(y|ied|ication)\b.{0,30}\b(e-?mail|inbox|address|link|account)\b"
    r"|\b(confirmation|activation)\s+(link|e-?mail)\b"
    r"|\b(e-?mail|address)\b.{0,20}\b(verif(y|ied|ication)|unverified|not verified)\b"
    r"|\bcheck your (inbox|(e-?)?mail)\b"
    r"|\bsent\b.{0,30}\b(sign[ -]?in|log[ -]?in|magic|verif\w*|confirm\w*|activat\w*)\s+link\b"
    r"|\bverifieer\b.{0,25}\be-?mail"
    r"|\b(bevestigingslink|bevestigingsmail)\b"
    r"|\bcontroleer\b.{0,25}\b(inbox|(e-?)?mail|postvak)\b"
    r"|\be-?mail(-adresse)?\b.{0,20}\b(verifizier|nicht best[äa]tigt)"
    r"|\b(best[äa]tigungslink|best[äa]tigungs-?e-?mail|postfach pr[üu]fen)\b"
    r"|\bv[ée]rifi(er|ez)\b.{0,25}\b(e-?mail|courriel|bo[îi]te)\b"
    r"|\blien de (confirmation|v[ée]rification|activation)\b"
    r"|\b(verifica(r)?|revisa)\b.{0,25}\b(correo|bandeja)\b"
    r"|\benlace de (confirmaci[óo]n|verificaci[óo]n|activaci[óo]n)\b",
    re.I,
)
# "We could not verify your account. Check your user name and password." is a refused login.
NOT_VERIFIED = re.compile(
    r"\b(could|can)( ?not|n?['’]t) (be )?verif|\b(unable|failed) to verify\b", re.I
)
PASSWORD_WORD = re.compile(
    r"password|wachtwoord|passwort|kennwort|mot de passe|contrase[ñn]a", re.I
)
CAPTCHA_FIELD = re.compile(
    r"captcha|turnstile|altcha|not a robot|are you (a )?(human|robot)"
    r"|\b\d+\s*[+\-×*]\s*\d+\s*=?\s*\?",
    re.I,
)

# Many apps are made of web components: parts of a page with a small page of their own inside, the
# shadow root. A button in there can show words from outside it, and `innerText` has neither those
# nor what is inside. So put the words of such parts together in the way a person sees them.
TEXT_OF = """
const roots = [document];
for (const root of roots)  // this list grows on the way
  for (const e of root.querySelectorAll('*')) if (e.shadowRoot) roots.push(e.shadowRoot);
const deep = selector => roots.flatMap(root => [...root.querySelectorAll(selector)]);
const outer = e => e.parentElement || e.getRootNode().host;
// Everything that has such a part in it, or words from outside.
const mixed = new Set();
const mix = e => {
  for (; e && !mixed.has(e); e = e.assignedSlot || outer(e)) mixed.add(e);
};
for (const root of roots.slice(1)) {
  mix(root.host);
  for (const slot of root.querySelectorAll('slot')) if (slot.assignedNodes().length) mix(slot);
}
const shown = e => e.shadowRoot ? [...e.shadowRoot.childNodes]
  : e.localName === 'slot' && e.assignedNodes().length ? e.assignedNodes() : [...e.childNodes];
const join = e => !mixed.has(e) ? e.innerText || '' : shown(e).map(part => {
  if (part.nodeType === Node.TEXT_NODE)
    return getComputedStyle(e).visibility === 'visible' ? part.data.replace(/\\s+/g, ' ') : '';
  const display = part.nodeType === Node.ELEMENT_NODE ? getComputedStyle(part).display : 'none';
  if (display === 'none') return '';
  return /^(inline|contents)/.test(display) ? join(part) : `\\n${join(part)}\\n`;
}).join('');
const textOf = e => !mixed.has(e) ? e.innerText || ''
  : join(e).replace(/\\s*\\n\\s*/g, '\\n').trim();
const below = e => !mixed.has(e) ? [...e.querySelectorAll('*')]
  : shown(e).filter(part => part.nodeType === Node.ELEMENT_NODE).flatMap(e => [e, ...below(e)]);
// Such a part often has its name on the outside, as in <x-button label="Delete">.
const outside = (e, ...names) => names.map(name => e.getRootNode().host?.getAttribute(name))
  .filter(Boolean).join(' ');
"""
READ_TEXT = "e => {" + TEXT_OF + "return textOf(e); }"
READ_LABEL = (
    "e => {"
    + TEXT_OF
    + """
  return (e.getAttribute('aria-label') || textOf(e) || e.value || e.title
    || outside(e, 'aria-label', 'label', 'title')).trim();
}"""
)
# Which form an element is in: null for none, and -1 for one that is hidden in a part of the page.
FORM_OF = """
const formOf = e => {
  let form = e.form;
  for (let at = e; at && !form; at = at.getRootNode().host) form = at.closest('form');
  return form ? [...document.forms].indexOf(form) : null;
};
"""
VISIBLE = """
const visible = e => {
  const box = e.getBoundingClientRect();
  // Inside a closed <details>, an element still has a size. checkVisibility knows better.
  return box.width > 0 && box.height > 0 && e.checkVisibility({visibilityProperty: true});
};
"""
# Links with the full address of an app that speaks HTTPS. Our proxy does that, and we use http.
USE_HTTP = """
for (const [name, elements] of [["href", "a[href]"], ["action", "form[action]:not([action=''])"]]) {
  for (const e of deep(elements)) {
    const address = URL.parse(e.getAttribute(name), document.baseURI);
    if (address && address.protocol === "https:" && hosts.includes(address.host)) {
      e.setAttribute(name, address.href.replace("https:", "http:"));
    }
  }
}
"""
READ_CONTROLS = (
    "(els, hosts) => {"
    + TEXT_OF
    + USE_HTTP
    + FORM_OF
    + VISIBLE
    + """
  const iconNames = n => (n.getAttribute('class') || '').split(/\\s+/)
    .map(c => c.match(/^(?:fa|fas|far|fal|fab|bi|mdi|ti|ri|lucide|feather|heroicon|icon)[-_](.+)/i))
    .filter(Boolean).map(m => m[1]);
  // The name comes first. In the text, an icon can be a word: "note_addNew" is "note_add New".
  const nameOf = (e, text) => [...new Set([e.getAttribute('aria-label'), e.title,
    text.replace(/^([a-z_]{3,})(?=[A-Z])/, '$1 ')])].filter(Boolean).join(' ').trim().slice(0, 200);
  // Some menus are around their own links. When they are open, those words are not of the menu.
  const ownText = e => {
    const inside = new Set(below(e));
    return els.filter(other => inside.has(other))
      .reduce((text, other) => text.replace(textOf(other), ''), textOf(e));
  };
  // Where it is in the page, without the numbers that an app makes up.
  const placeOf = e => e && e !== document.body
    ? `${e.tagName}#${/\\d/.test(e.id) ? '' : e.id}<${placeOf(outer(e))}` : '';
  return els.map((e, index) => {
    const parts = below(e), first = selector => parts.find(part => part.matches(selector));
    const use = first('use');
    const useHref = use ? (use.getAttribute('href') || use.getAttribute('xlink:href') || '') : '';
    const formAction = e.type === 'submit' && e.form
      ? (URL.parse(e.form.getAttribute('action') || '', document.baseURI)?.pathname || '')
      : '';
    const icons = [e, ...parts.filter(part => part.matches('i, svg, span'))]
      .flatMap(iconNames);
    // An icon can be such a part itself: <x-icon name="trash">.
    const own = parts.filter(part => part.localName.includes('-'))
      .flatMap(part => [part.getAttribute('icon'), part.getAttribute('name')]);
    const hint = [
      first('svg title')?.textContent,
      first('img[alt]')?.alt,
      e.id, e.name, e.getAttribute('data-action'), e.getAttribute('data-testid'),
      useHref.replace(/^#/, ''), ...icons, ...own, outside(e, 'id', 'icon'), formAction,
    ].filter(Boolean).join(' ').replace(/[-_]+/g, ' ').trim().slice(0, 200);
    const label = nameOf(e, textOf(e) || e.value || '')
      || outside(e, 'aria-label', 'label', 'title').trim().slice(0, 200);
    const menu = e.matches('summary, [aria-haspopup], [data-bs-toggle], [data-toggle]');
    return {
      index, visible: visible(e) && !e.disabled, href: e.tagName === 'A' ? e.href : null,
      submit: e.type === 'submit',
      form: formOf(e),
      menu, label, own: menu ? nameOf(e, ownText(e)) : label,
      hint, place: placeOf(e), box: e.getAttribute('role') === 'checkbox',
    };
  });
}"""
)
# What is around a field in a shadow root, the closest first, as places in the list of all elements.
# XPath can't look out of such a part. The form or dialog that it is in, if there is one, is `form`.
AROUND = (
    "(all, field) => {"
    + TEXT_OF
    + """
  // A part with only this field in it is the field itself, such as <x-input>.
  let at = field;
  for (let root; (root = at.getRootNode()).host; at = root.host)
    if (roots.filter(other => root === other || root.contains(other.host)).flatMap(
      other => [...other.querySelectorAll('button, input, textarea, select, a')]).length > 1) break;
  const near = [];
  while ((at = outer(at)) && !at.matches('body, main')) near.push(at);
  const form = near.find(e => e.matches('form, dialog, [role=dialog]'));
  return {near: near.slice(0, 6).map(e => all.indexOf(e)), form: all.indexOf(form)};
}"""
)
READ_FIELDS = (
    "(els, hosts) => {"
    + TEXT_OF
    + USE_HTTP
    + FORM_OF
    + VISIBLE
    + """
  return els.map((e, index) => ({
    // For a box to tick, "readonly" does nothing: everyone can still tick it.
    index, visible: visible(e) && !e.disabled
      && (!e.readOnly || e.type === 'checkbox' || e.type === 'radio'),
    kind: e.isContentEditable ? 'editor' : e.tagName === 'INPUT' ? e.type
      : e.getAttribute('role') === 'checkbox' ? 'checkbox' : e.tagName.toLowerCase(),
    value: e.type === 'password' ? '' : e.value || '',
    empty: e.isContentEditable ? !e.innerText.trim() : !e.value,
    required: !!e.required, checked: !!e.checked || e.getAttribute('aria-checked') === 'true',
    accept: e.accept || '',
    // What it is about, if it has no label of its own.
    beside: e.labels?.length || e.getAttribute('aria-label') || !outer(e) ? ''
      : textOf(outer(e)).slice(0, 200),
    short: e.maxLength > 0 && e.maxLength <= 8,
    form: formOf(e),
    search: e.type === 'search' || e.getAttribute('role') === 'searchbox' || e.name === 'q'
      || /"""
    + SEARCH
    + """/i.test(e.placeholder || e.getAttribute('aria-placeholder')
        || outside(e, 'placeholder')),
    name: [e.name, e.id, e.placeholder, e.autocomplete, e.getAttribute('aria-label'),
      e.getAttribute('aria-placeholder'),
      e.labels && e.labels[0] && textOf(e.labels[0]),
      outside(e, 'name', 'id', 'label', 'aria-label', 'placeholder')].filter(Boolean).join(' '),
    label: ((e.labels && e.labels[0] && textOf(e.labels[0])) || e.getAttribute('aria-label')
      || e.placeholder || outside(e, 'label', 'aria-label', 'placeholder') || e.name || '').trim(),
    options: e.tagName === 'SELECT' ? [...e.options].map(o => o.value) : [],
    // Only for a form that the app did not take.
    wrong: e.validity?.valid === false, least: e.min || '', most: e.max || '',
    numeric: /^(numeric|decimal)$/.test(e.inputMode)
      || /^\\^?\\(?(\\\\d|\\[0-9)/.test(e.pattern || ''),
    choices: e.list ? [...e.list.options].map(o => o.value).filter(Boolean) : [],
    suggests: e.getAttribute('role') === 'combobox' || e.getAttribute('aria-haspopup') === 'listbox'
      || /^(list|both)$/.test(e.getAttribute('aria-autocomplete')),
  }));
}"""
)

# What a page says about the form that we just sent. The browser itself also has messages, such as
# "Please fill out this field", which only count when nothing was sent: after a refused submit, a
# re-rendered form has empty required fields too, and those would hide the real message.
READ_ERRORS = (
    "(sent) => {"
    + TEXT_OF
    + VISIBLE
    + """
  const named = deep(
    "[role=alert], [aria-live=assertive], [class*=error i], [class*=invalid i], [class*=alert i]");
  // Only the innermost ones, because a whole page can have such a name too.
  const texts = named.filter(e => visible(e) && !named.some(o => e !== o && e.contains(o)))
    .map(textOf);
  const wrong = sent ? [] : deep("input, textarea, select")
    .filter(e => visible(e) && !e.checkValidity()).map(e => e.validationMessage);
  return [...new Set([...texts, ...wrong].map(text => (text || '').trim()).filter(Boolean))];
}"""
)

# Also a field in a web component. The page around it only knows the component.
LEAVE_FIELD = """() => {
  let at = document.activeElement;
  while (at?.shadowRoot?.activeElement) at = at.shadowRoot.activeElement;
  at?.blur();
}"""

# Tell if a page has `upgrade-insecure-requests` in it. In a header, our proxy takes that out.
READ_POLICY = """() => [
  ...document.querySelectorAll("meta[http-equiv=content-security-policy i]")
].some(e => /upgrade-insecure-requests/i.test(e.content))"""

# Visible captcha widget on a sign-up page. We never try to solve one.
HAS_CAPTCHA = (
    "() => {"
    + TEXT_OF
    + VISIBLE
    + """
  const sel = [
    "[class*=captcha i]", "[id*=captcha i]", "[data-sitekey]", "altcha-widget",
    "iframe[src*=captcha i]", "iframe[src*=turnstile i]",
    "img[src*=captcha i]", "img[alt*=captcha i]",
  ].join(", ");
  return deep(sel).some(e => visible(e));
}"""
)


# This container is on the network of the app, but a page may not use that. The browser of the user
# can't do that either, and what goes around our proxy is not in the recording.
ONLY_LOCALHOST = "MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1"
ARGUMENTS = [
    "--disable-dev-shm-usage",
    f"--host-resolver-rules={ONLY_LOCALHOST}",
    # The rules above are only about names. A video call can go straight to an address in numbers.
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
]


def told_to_wait(headers: dict) -> int:
    """Return how long an app that is too busy wants us to wait, or 0 if it doesn't say."""
    after = headers.get("retry-after") or headers.get("ratelimit-reset", "")
    return max(int(after), 1) if after.isdecimal() else 0


def only_takes_email(info: dict) -> bool:
    """Tell if this field is for an email address, and not for a name either."""
    name = re.sub("login", "", info["name"], flags=re.I)
    return info["kind"] == "email" or ("mail" in name.lower() and not USER_NAME.search(name))


def values_in(request) -> list[str]:
    """Return every value in a request: in its address, or sent as a form, JSON or a header."""
    values = [value for _, value in parse_qsl(urlsplit(request.url).query)]
    kind, _, login = request.headers.get("authorization", "").partition(" ")
    if kind.lower() == "basic":
        with suppress(ValueError):
            values += base64.b64decode(login).decode().split(":", 1)
    body = (request.post_data_buffer or b"")[:100_000].decode(errors="replace")
    try:
        parts = [json.loads(body)]
    except (ValueError, RecursionError):
        # Without a name before it, each value is on its own line, as in a form with files.
        return [*values, *(value for _, value in parse_qsl(body)), *body.splitlines()]
    while parts:
        part = parts.pop()
        if isinstance(part, str):
            values.append(part)
        elif isinstance(part, dict | list):
            parts += part.values() if isinstance(part, dict) else part
    return values


def has_login(request, user: str | None, password: str) -> bool:
    """Tell if this name and password are in here. Without a name, only look for the password."""
    values = values_in(request)
    # With `admin` / `admin`, one of them can be something else, such as a role.
    return not Counter(filter(None, [user, password])) - Counter(values)


def for_everyone(answer) -> bool:
    """Tell if this file came with the app, and the app says that it is the same for everyone."""
    life = answer.headers.get("cache-control", "").lower()
    if answer.status != 200 or "public" not in life or re.search(r"private|no-(store|cache)", life):
        return False
    with suppress(TypeError, ValueError):  # no date, or a strange one
        return parsedate_to_datetime(answer.headers.get("last-modified")).timestamp() < STARTED
    return False


def on_http(address: str) -> str:
    """Return the same address without HTTPS."""
    return re.sub(r"^(http|ws)s:", r"\1:", address, flags=re.I)


@cache  # we ask this for every link on every page
def shape(address: str) -> str:
    """Return the same text for pages that only differ in a number or a search word."""
    url = urlsplit(address)
    names = sorted(part.partition("=")[0] for part in url.query.split("&"))
    # A word such as `bad-facade` only looks like a hexadecimal number.
    page = re.sub(
        r"[0-9a-f-]{8,}|\d+",
        lambda found: "N" if re.search(r"\d", found[0]) else found[0],
        f"{url.path}#{url.fragment}",
    )
    return f"{url.netloc}{page}?{'&'.join(names)}"


@cache
def page_of(address: str, names: bool = True) -> str:
    """Return the same text for addresses that show the same page of the app.

    Without `names`, also if one of them has more settings for that page, such as `&size=20`.

    Some apps have all their pages on one address, such as `/?page=users`. So there, a plain word is
    another page. A number, a code or a search word is not.
    """
    # The names of what only shows the same page in another way: a search, an order or a language.
    same = (
        # And what does something with it, such as `&action=ban`: better not open all of those.
        r"^(action|do|op|cmd|task|q|s|by|dir|direction|asc|desc|lang|language|locale|theme|next|return|redirect|from|ref)$"
        r"|query|search|zoek|suche|recherche|buscar|term|keyword|filter|sort|order|token|nonce|csrf"
    )
    words = []
    for part in urlsplit(address).query.split("&"):
        name, _, value = part.partition("=")
        is_word = re.fullmatch(r"[a-z]+([._/-][a-z]+)*", unquote_plus(value), re.I)
        if is_word and not re.search(same, name, re.I):
            words.append(part)
    page = shape(address)
    return "&".join([page if names else page.partition("?")[0], *sorted(words)])


def name_of(info: dict) -> str:
    """Return the words on a button or link.

    Only one without words has to be judged by the clues in its code, such as its id or its icon. A
    button "Save" with a picture of an archive saves.
    """
    return info["label"] or info.get("hint", "")


def is_other_login(info: dict) -> bool:
    """Tell if this control with a name such as Google is for a login. An icon has no more words."""
    path = urlsplit(info["href"] or "").path
    about_login = LOGIN_WITH.search(info["label"]) or LOGIN_ADDRESS.search(unquote(path))
    return not info["label"] or bool(about_login)


def fitting(accept: str) -> tuple[bool, ...]:
    """Tell which of our files fit in a field: False for the text, and True for the picture."""
    kinds = {kind.strip().lower() for kind in accept.split(",")} - {""} or {"*/*"}
    ours = {False: {"text/*", "text/plain", ".txt"}, True: {"image/*", "image/png", ".png"}}
    return tuple(picture for picture, names in ours.items() if kinds & {"*/*", *names})


def files_for(accept: str) -> tuple[bool, ...]:
    """Return what `fitting` does, or else the file that looks the most like it.

    An app can take more than it says.
    """
    return fitting(accept) or (bool(OTHER_PICTURES.search(accept)),)


def is_loose(info: dict) -> bool:
    """Tell if this is a text field that is not in a form, and not for searching."""
    return (
        info["visible"] and not info["search"] and info["kind"] == "text" and info["form"] is None
    )


def opens_menu(info: dict) -> bool:
    """Tell if this button only opens a menu, so that we may press it to see what is in there."""
    label = info["label"]
    if not info["visible"] or info["href"] or (info["submit"] and info.get("form") is not None):
        return False
    says_menu = MAIN_MENU.search(label) if label else icon_says(MAIN_MENU, info)
    other = DANGER.search(name_of(info)) or LOG_OUT.search(name_of(info)) or says_other(info)
    return bool(info["menu"] or says_menu) and not (other or adds_something(info))


def is_dangerous(info: dict) -> bool:
    """Tell if we may not press the button of a form that we filled in, or open a link.

    Without words on it, only a clue that something is removed counts. "Archive" can also be the
    place where the form saves something, and then a leak would stay hidden.
    """
    return bool(UNSAFE.search(info["label"]) or REMOVES.search(name_of(info)))


def adds_something(info: dict) -> bool:
    """Tell if this is a button to make something, and one that we may press."""
    label, name = info["label"], name_of(info)
    # Only click an icon-only button when a safe clue says it adds or creates something.
    is_add = ADD.search(label) if label else icon_says(ICON_ADD, info)
    return bool(info["visible"] and is_add) and not (DANGER.search(name) or LOG_OUT.search(name))


def says_other(info: dict) -> bool:
    """Tell if this is an icon with a clue that it closes, removes or refuses something."""
    clues = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", info.get("hint", ""))  # such as "closePoll"
    return not info["label"] and bool(OTHER_ICON.search(clues))


def icon_says(pattern, info: dict) -> bool:
    """Tell if this is an icon with a clue for this, and with none for something else."""
    hint = "" if info["label"] else info.get("hint", "")
    return bool(pattern.search(hint)) and not (says_other(info) or DANGER.search(hint))


def forward(port: int, target: tuple[str, int]) -> None:
    """Make this port on localhost, in this container, lead to our proxy.

    The app then sees the same address as when a person opens it, so redirects and cookies work.
    """

    def copy(source, destination):
        with suppress(OSError):
            while data := source.recv(65536):
                destination.sendall(data)
        with suppress(OSError):
            destination.shutdown(socket.SHUT_WR)

    def serve():
        while True:
            client, _ = server.accept()
            try:
                upstream = socket.create_connection(target)
            except OSError:
                client.close()
                continue
            for pair in ((client, upstream), (upstream, client)):
                threading.Thread(target=copy, args=pair, daemon=True).start()

    server = socket.create_server(("127.0.0.1", port), backlog=100)
    threading.Thread(target=serve, daemon=True).start()


def forward_all(address: str, places: list[str], proxy: tuple[str, int]) -> None:
    """Do that for the address that we open, and for the other parts of the app."""

    def port(host: str) -> int:
        return urlsplit(f"http://{host}").port or 80

    forward(port(address), proxy)
    for other in {port(host) for host in places} - {port(address)}:
        with suppress(OSError):  # most apps never use these
            forward(other, proxy)


def why_failed(guest) -> str:
    return TOO_MANY if guest.too_many else APP_FAILED


class Visitor:
    def __init__(self, browser, config: dict):
        self.browser = browser
        self.config = config
        self.base = f"http://{config['address']}"
        self.places = {self.base, *(f"http://{host}" for host in config["places"])}
        self.container_ports = config["container_ports"]
        self.canary = config["canary"]
        self.password = config["password"]
        self.user = "unlatched"
        self.email = "unlatched@example.com"
        self.full_name = "unlatched test"
        self.setup_code = ""  # what the app saved in a file, for whoever does its setup
        self.taken = set()  # names that someone before us used
        self.given_logins = config["given_logins"]  # from --user, or from the compose file
        self.common_logins = config["common_logins"]
        self.only_given = config["only_given"]
        self.patience = 60  # seconds in the whole run to wait for an app that is busy or restarts
        self.told = [LONG_WAITS]  # what is left of that
        self.waiting = set()  # requests without an answer yet
        self.endless = set()  # addresses that never finish, such as live updates
        self.contacted = set()  # other servers that the pages load something from
        self.asked = set()  # other addresses of the app that the pages ask for
        self.missing = set()  # the same, but these are not in the compose file
        self.not_loaded = set()  # the same, but with https://, which doesn't work in the sandbox
        self.not_reached = set()  # addresses of containers that the pages load something from
        self.network = ipaddress.ip_network(config["network"])  # of all containers of the app
        self.last_change = 0.0
        self.context = self.new_context()
        self.page = self.context.new_page()
        self.old_labels = set()  # buttons that were there before we opened a dialog
        self.names = []  # account names that we may have signed up with
        self.sent = []  # the addresses that got the last form, and their status
        self.uploads = self.failed_uploads = 0  # files that we chose, and that we could not choose
        self.made = 0
        self.tried = set()

    deadline = 0.0
    places = frozenset()
    told = (0,)
    # A page that is there can still miss its files, because the app allows only so many requests or
    # still starts. These are the shapes of their addresses.
    refused: dict[str, tuple[int, int]] = {}  # on this page: the status, and how long to wait
    refusals: dict[str, int] = {}  # how many times in a row
    works = frozenset()  # what we got before
    broken = frozenset()  # what never works, so don't wait for that anymore
    kept = None  # the files for everyone that this visitor has, if the app counts each request
    # The port inside the container for each published port, but not for the one that we open.
    container_ports: dict[str, int] = {}
    wrote = False  # True: the page sent something, and not only a question
    accepted = 0  # files that the app took
    chosen = 0  # files that we chose on this page, and that the app didn't take yet
    file = b""  # the last one of those
    set_aside = 0  # files that count as nothing, unless the page still sends them
    saw_file = False  # True: the page sent a file, so our text alone says nothing anymore
    sending = ()  # requests with our file that have no answer yet
    dropped = False  # True: the page was gone before the app answered one of those
    canary = ""
    texts_taken = 0  # how many times the app took our text
    texts_before_file = 0  # the same, at the last time that we chose a file
    add_places = frozenset()  # each kind of page, with the places of its buttons to add something
    menu_links = ()  # links in the menus that those opened
    sign_up_page = login_page = None  # where we found them
    asked_out = False  # True: the page sent a request to log out
    status = 200  # of the last answer to `open`, and 0 if there was none
    app_failed = False  # True: it gave an error instead of a page, or for something that we sent
    too_many = False  # True: that error was "too many requests"
    busy = 0  # seconds to wait before we may send the last form again
    judged = False  # True: the app really looked at the last login
    went_out = False  # True: the page sent something since the last button, but not for a file
    sent_form = False  # True: at least one form to get in was sent
    silent = frozenset()  # the forms to get in that sent nothing, each with its button
    password = ""  # of our own account
    login = None  # the name and password that we are sending now
    login_statuses = ()  # the answers to the requests with those in it
    statuses = ()  # the status of everything that the page sent since the last form
    other_failure = 0  # the status of something else that failed, while we were sending a login
    got_error = False  # True: at least one open() got 0, 429 or 5xx
    got_page = False  # True: at least one open() got a real answer (< 500 and != 429)
    only_failed = None  # the first status if every page gave an error, and 0 after a normal page
    was_closed = False  # True: the app answered something with 401 or 403
    # Only for an app where we found no login. Then every page can still show that there is one.
    watching = False
    saw_login = False
    seen_at = ""  # the page that shows our text
    password_page = ""  # the page with a field for a password that can't be a login
    wants_email_verification = False  # True: after submitting, it asked to verify an email
    saw_captcha = False  # True: the sign-up page had a captcha (never solved)
    unclear = False  # True: after a login or a sign-up, we could not tell if it worked
    pages_left = False  # True: there was no time to open every page
    more_pages = False  # True: the last time that we looked around, there were too many pages
    sent_at = frozenset()  # the pages where we made something, or sent a file
    noting = False  # tell each step, for the file that people can share when we can't get in
    https_port = None  # the one of those where the pages send us with https://
    https = ()  # the addresses of the app, such as `localhost:8443`, where it speaks HTTPS itself

    def new_context(self, **options):
        context = self.browser.new_context(
            locale="en-US",
            viewport={"width": 1366, "height": 900},
            # A service worker would answer requests itself, and the proxy would never see them.
            service_workers="block",
            bypass_csp=self.config.get("no_policy", False),  # see first_look
            **options,
        )
        context.set_default_timeout(4000)
        context.set_default_navigation_timeout(15000)
        context.on("page", self.on_page)
        # Not for each page, because a new window can fail before we know that it is there.
        context.on("requestfailed", self.on_failure)
        return context

    def on_page(self, page):
        page.on("request", self.on_request)
        page.on("response", self.on_response)
        page.on("requestfinished", self.on_answer)
        page.on("websocket", self.on_socket)
        page.on("dialog", self.on_dialog)
        page.on("filechooser", lambda chooser: self.choose_files(chooser))

    def on_dialog(self, dialog):
        # Say no to every question, except "Do you want to leave this page?".
        if dialog.type == "beforeunload":
            dialog.accept()
        else:
            dialog.dismiss()

    def on_socket(self, socket):
        self.remember_server(socket.url)
        socket.on("framesent", self.on_frame)

    def on_frame(self, payload):
        self.wrote = self.went_out = True  # some apps save everything through such a connection
        body = payload.encode() if type(payload) is str else payload
        self.texts_taken += self.has_our_text(body)
        if not (self.chosen or self.set_aside):
            return
        if self.has_file(body):
            self.forget_files()  # we never see the answer
            self.set_aside = 0
        elif not self.saw_file and self.has_our_text(body):
            self.forget_files()

    def on_request(self, request):
        self.wrote |= request.method not in ("GET", "HEAD", "OPTIONS")
        # Not a picture of a logout button.
        path = unquote(request.url.partition("//")[2].partition("/")[2])
        ends = LOG_OUT.search(path) and not self.is_file(request.url)
        if request.method == "DELETE":  # the same idea as in replay.py
            ends = ends or re.search(r"session|login|token|auth(?!or)", path, re.I)
        self.asked_out |= bool(ends)
        if (self.chosen or self.set_aside) and self.sends_file(request):
            self.sending = (*self.sending, request)
        self.remember_part(request.url)
        if shape(request.url) not in self.endless:
            self.waiting.add(request)
            self.last_change = time.monotonic()
            self.went_out |= not self.is_file(request.url)

    def on_response(self, response):
        if blocked := response.headers.get("x-unlatched-blocked"):
            self.remember_part(blocked)
            self.remember_https_port(blocked)
            with suppress(ValueError):  # an app can have broken links
                if self.is_container(urlsplit(blocked).hostname):
                    self.remember_server(blocked)
        request = response.request
        self.sending = tuple(other for other in self.sending if other is not request)
        wrote = request.method not in ("GET", "HEAD", "OPTIONS")
        if not wrote and self.is_ours(response.url) and not request.is_navigation_request():
            self.on_file(shape(response.url), response)
        if self.noting and wrote:
            self.sent.append((response.url, response.status))
        if response.status in (401, 403) and not blocked and self.is_ours(response.url):
            self.was_closed = True
        if wrote and response.status < 400 and self.canary:
            self.texts_taken += self.has_our_text(request.post_data_buffer or b"")
        if wrote and (self.chosen or self.set_aside):
            if self.sends_file(request):
                self.saw_file = True
                self.remember_refusal(shape(response.url), response.status)
                # Some apps save the text first, and send the file after it.
                self.uploads += self.set_aside
                self.chosen += self.set_aside
                self.set_aside = 0
                if response.status < 400:
                    # In a body that we can read, we only know this of the last file that we chose.
                    sent = self.chosen if request.post_data_buffer is None else 1
                    self.accepted += sent
                    self.chosen -= sent
            elif response.status < 400 and not self.saw_file:
                if self.has_our_text(request.post_data_buffer or b""):
                    self.forget_files()
        is_login = bool(self.login) and has_login(request, *self.login)
        if is_login:
            self.login_statuses = (*self.login_statuses, response.status)
        if wrote:
            self.statuses = (*self.statuses, response.status)
            if response.status == 429:
                self.busy = told_to_wait(response.headers) or 1
        if response.status == 429 or response.status >= 500:
            if is_login or request.is_navigation_request() or (wrote and not self.login):
                self.app_failed, self.too_many = True, response.status == 429
            elif wrote:
                self.other_failure = response.status
        # Live updates stay open for as long as the page does, so don't wait for the end.
        if "event-stream" in response.headers.get("content-type", ""):
            self.on_answer(request)

    def on_file(self, place: str, response):
        """Remember if the app gives this part of a page, or first wants us to wait."""
        if response.status in (429, 502, 503):
            wait = response.status, told_to_wait(response.headers)
            self.refused = {**self.refused, place: wait}
            if response.status == 429 and place in self.works:
                self.keep_files()
            return
        if place in self.refusals or place in self.refused:
            # Some pages ask once more themselves.
            self.refused = {other: wait for other, wait in self.refused.items() if other != place}
            self.refusals = {**self.refusals, place: 0}
            self.broken -= {place}
        if response.status < 400 and len(self.works) < MAX_PLACES:
            self.works |= {place}
        counts = any(name.endswith("ratelimit-remaining") for name in response.headers)
        if counts and for_everyone(response):
            self.keep_files()

    def keep_files(self):
        """Don't ask for the same files on each page, because this app allows only so many requests.

        Only what the app calls public, as with a file that a browser may keep for a day. And only
        for this visitor: whoever is new has to load it, or it is not in the recording.
        """
        if self.kept is None:
            self.kept = {}
            self.context.route("**/*", self.use_kept_file)

    def keep_file(self, request):
        if request.method != "GET" or request.is_navigation_request():
            return
        with suppress(Exception):  # the page can be gone by now
            answer, size = request.response(), sum(len(f["body"]) for f in self.kept.values())
            # Not from a visit that is not in the recording.
            ours = request.frame.page.context == self.context
            if ours and for_everyone(answer) and size < MAX_KEPT:
                lost = ("content-encoding", "content-length", "set-cookie")
                headers = {name: text for name, text in answer.headers.items() if name not in lost}
                self.kept[request.url] = {"headers": headers, "body": answer.body()}

    def give_kept_file(self, route) -> bool:
        file = self.kept and route.request.method == "GET" and self.kept.get(route.request.url)
        if file:
            with suppress(Exception):  # the page can be closed by now
                route.fulfill(**file)
        return bool(file)

    def use_kept_file(self, route):
        if not self.give_kept_file(route):
            with suppress(Exception):
                route.continue_()

    def to_wait_for(self) -> list[int]:
        """Return how long each part that this page misses wants us to wait.

        A part that never works says nothing about the page. It can be turned off, or ask another
        server. But if it worked before and there are too many requests now, the page is not whole.
        """
        left = []
        for place, (status, seconds) in self.refused.items():
            if place in self.broken:
                continue
            self.refusals = {**self.refusals, place: self.refusals.get(place, 0) + 1}
            most = 9 if status != 429 else float("inf") if place in self.works else 1
            if self.refusals[place] > most:
                self.broken |= {place}
            else:
                left.append(seconds)
        return left

    def wait(self, seconds: int, page) -> bool:
        """Wait as long as the app wants. Without `seconds`, it only said that it is too busy."""
        if self.watching:
            return False  # this app may be open to everyone, so don't let it take our time
        if (seconds or 1) <= self.patience:
            self.patience -= seconds or 1
        elif 0 < seconds <= self.told[0]:
            self.told[0] -= seconds
        else:
            return False
        page.wait_for_timeout((seconds or 1) * 1000)
        self.deadline += seconds or 1  # this is not our own time
        return True

    def on_failure(self, request):
        self.on_answer(request)
        if any(other is request for other in self.sending) and "ABORTED" in (request.failure or ""):
            # Some apps open another page right away. Then they can have our file, or not.
            self.dropped = True
            self.forget_files()
        # "csp" means that the app itself doesn't allow this, so no browser would send it.
        if "csp" not in (request.failure or "").lower():
            self.remember_server(request.url)
            if request.url.startswith("https:") and request.is_navigation_request():
                self.remember_https_port(request.url)

    def remember_https_port(self, address: str):
        """Many apps have a port that only sends everyone to another one, which speaks HTTPS."""
        with suppress(ValueError):  # an app can have broken links
            url = urlsplit(address)
            if url.scheme == "https" and url.hostname in ("127.0.0.1", "localhost"):
                port = self.container_ports.get(str(url.port or 443))
                self.https_port = port or self.https_port

    def remember(self, places: set[str], place: str):
        """Add this to a list for the report, but not all of a very long address."""
        if len(places) < MAX_PLACES:
            places.add(place[:300])

    def remember_server(self, address: str):
        url = urlsplit(address)
        if url.scheme in ("http", "https", "ws", "wss"):
            # Without a name and password.
            place = f"{url.scheme}://{url.netloc.rpartition('@')[2]}"
            if url.hostname not in (None, "127.0.0.1", "localhost"):
                if self.is_container(url.hostname):
                    self.remember(self.not_reached, place + url.path)
                else:
                    self.remember(self.contacted, url.hostname)
            elif url.hostname and not self.is_ours(address):
                if self.is_ours(on_http(address)):
                    self.remember(self.not_loaded, place + url.path)
                else:
                    self.remember(self.missing, place)

    def is_container(self, name: str) -> bool:
        """Tell if this name or address leads to a container of the app.

        Docker gives each one a few names, so ask it. Other names only go to our own DNS server.
        """
        with suppress(OSError, ValueError):
            return ipaddress.ip_address(socket.gethostbyname(name)) in self.network
        return False

    def remember_part(self, address: str):
        address = on_http(address)
        if self.is_ours(address) and not (address + "/").startswith(self.base + "/"):
            self.asked.add(urlsplit(address).netloc.rpartition("@")[2].lower())

    def is_ours(self, address: str) -> bool:
        """Tell if this address leads to the app. It can have more than one part."""
        try:
            url = urlsplit(address)
        except ValueError:  # an app can have broken links
            return False
        host = url.netloc.rpartition("@")[2].lower()
        return url.scheme in ("http", "ws") and f"http://{host}" in self.places

    def on_answer(self, request):
        if self.kept is not None:
            self.keep_file(request)
        if request in self.waiting:
            self.waiting.discard(request)
            self.last_change = time.monotonic()

    # --- Small steps --------------------------------------------------------

    def settle(self, page=None):
        """Wait until the page is quiet, but not for long: some pages never are.

        Playwright's own "networkidle" is no help after a click. It looks at the page load, so it is
        already true while a form that uses JavaScript is still being sent.
        """
        page = page or self.page
        with suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        limit = time.monotonic() + 6
        self.last_change = time.monotonic()
        with suppress(Exception):
            while time.monotonic() < limit:
                page.wait_for_timeout(50)
                if not self.waiting and time.monotonic() - self.last_change > 0.35:
                    break
        # Whatever is still open now is probably never answered, so don't wait for it again.
        self.endless |= {shape(request.url) for request in self.waiting}
        self.waiting.clear()
        for other in self.context.pages:
            if other != self.page:
                with suppress(Exception):
                    other.close()

    def open(self, address: str, page=None) -> bool:
        page = page or self.page
        if page == self.page:
            self.start_files()  # a file that was not sent yet is lost now
        answer, error, failed_before = None, "", (self.app_failed, self.too_many)
        try:
            address = urljoin(self.base, address)
            # Some apps restart after their setup. The proxy answers 502 until they are back. And
            # some allow only so many requests per minute, and can say how long to wait.
            while True:
                self.refused = {}
                answer = page.goto(address, wait_until="domcontentloaded")
                if answer and answer.status in (429, 502, 503):
                    waits = [told_to_wait(answer.headers)]
                else:
                    self.settle(page)
                    waits = self.to_wait_for()
                if not waits or not self.wait(max(waits), page):
                    break
            if answer and answer.status in (429, 502, 503):
                self.settle(page)
        except Exception as problem:
            error = re.search(r"net::\w+|$", str(problem))[0] or "it did not load"
        # Without an error or an answer, this page was already open.
        self.status = 0 if error else answer.status if answer else 200
        # What such a page shows is an error, and it can look very different from the real one.
        lost = {place for place, (status, _) in self.refused.items() if status == 429}
        if self.status < 400 and lost & self.works - self.broken:
            self.status, self.app_failed, self.too_many = 429, True, True
        if not self.is_down():
            self.app_failed, self.too_many = failed_before  # it only failed for a moment
        if page == self.page:
            if self.is_down():
                self.got_error = True
            else:
                self.got_page = True
            status = answer and answer.status
            blocked = answer and answer.headers.get("x-unlatched-blocked")
            if status and (status < 400 or blocked):
                self.only_failed = 0
            elif status and self.only_failed is None:
                self.only_failed = status
            self.note(opened=address, status=status, blocked=blocked, error=error)
            self.watch()
        return not error

    def is_down(self) -> bool:
        """Tell if the last page that we opened is no page of the app, but an error."""
        return self.status in (0, 429) or self.status >= 500

    def note(self, **step):
        """Tell what we just did. Not at the end, because then it is lost if this browser stops.

        This has text of the app in it. help.py decides what a person may share.
        """
        if self.noting:
            with suppress(Exception):
                step = {key: value for key, value in step.items() if value is not None}
                print(json.dumps({"step": {**step, "at": self.page.url}}), flush=True)

    def lines(self) -> list[str]:
        with suppress(Exception):
            return self.page.locator("body").evaluate(READ_TEXT, timeout=1000).splitlines()
        return []

    def note_answer(self, pressed: str, before: list[str], **step):
        """Tell what the app said about the form that we just sent."""
        texts = []
        with suppress(Exception):
            texts = self.page.evaluate(READ_ERRORS, bool(self.sent))
        # Some pages call every field that is still empty "invalid", and then its label looks like
        # an error. So what is new goes first, also if it doesn't look like one.
        new = [line for line in self.lines() if line.strip() and line not in before]
        known = {line.strip() for line in before}
        errors = [t for t in texts if {line.strip() for line in t.splitlines()} - known - {""}]
        texts = errors or new or texts
        self.note(pressed=pressed, sent=self.sent, says=[t[:200] for t in texts[:3]], **step)

    def label(self, control) -> str:
        with suppress(Exception):
            return control.evaluate(READ_LABEL, timeout=1000)[:200]
        return ""

    def controls(self, root=None):
        return self.read(CONTROLS, READ_CONTROLS, root)

    def fields(self, root=None):
        return self.read(FIELDS, READ_FIELDS, root)

    def read(self, selector: str, script: str, root):
        """Read all matching elements at once, because asking them one by one is slow."""
        locator = (root or self.page).locator(selector)
        with suppress(Exception):
            found = locator.evaluate_all(script, list(self.https))
            return [(info, locator.nth(info["index"])) for info in found]
        return []

    def find(self, pattern, root=None, visible=True, avoid=None, icons=True):
        return next(self.find_all(pattern, root, visible, avoid, icons), None)

    def find_all(self, pattern, root=None, visible=True, avoid=None, icons=True):
        """Find the controls with these words. `icons`: after those, also icons with such a clue."""
        controls = list(self.controls(root))
        for by_icon in (False, True) if icons else (False,):
            for info, control in controls:
                href = info["href"] or self.base
                if not href.startswith("javascript:") and not self.is_ours(href):
                    continue  # another website, and the sandbox can't reach that
                path = unquote(urlsplit(href).path)
                text = f"{info['label']} {path}"
                own = f"{info.get('own', info['label'])} {path}"
                if by_icon:
                    text = own = info.get("hint", "")
                    if info["label"] or says_other(info):
                        continue
                if (info["visible"] or not visible) and pattern.search(own):
                    if not (avoid and avoid.search(text)):
                        yield info, control

    def click(self, control, sends: bool = False) -> bool:
        # After the click it can be gone.
        label = self.label(control) if self.noting or sends else ""
        before, self.sent = self.lines() if self.noting else [], []
        clicked = silent = False
        with suppress(Exception):
            form, self.went_out = self.this_form() if sends else (), False
            control.click()
            self.settle()
            clicked = True
            silent = sends and self.is_silent(form, label)
        failed = None if clicked else True
        if self.noting and sends:
            self.note_answer(label, before, failed=failed, silent=silent or None)
        else:
            self.note(pressed=label, failed=failed)
        self.watch()
        return clicked

    def passwords(self, page=None) -> int:
        return len(self.password_fields(page, in_frames=self.login_in_frame))

    def here(self) -> str:
        return self.short(self.page.url)

    def short(self, url: str) -> str:
        """Return the address of a page, without the host if it is in the part that we open."""
        return (
            url.removeprefix(self.base) or "/" if (url + "/").startswith(self.base + "/") else url
        )

    def asks_for_code(self) -> bool:
        return any(info["visible"] and self.is_for_code(info) for info, _ in self.fields())

    def asks_for_our_code(self) -> bool:
        return bool(self.setup_code) and self.asks_for_code()

    def is_for_code(self, info: dict) -> bool:
        kinds = ("text", "password", "textarea", "tel", "number")
        name = info["name"]
        return info["kind"] in kinds and bool(CODE.search(name) and not OTHER_CODE.search(name))

    def time_left(self) -> bool:
        return time.monotonic() < self.deadline

    # --- Forms --------------------------------------------------------------

    last_field = None  # the last one of one line that we filled in, where Enter can send the form

    def fill(
        self,
        root,
        text: str,
        user: str | None = None,
        password: str | None = None,
        loose: bool = False,
    ) -> int:
        """Fill in every empty field with something that fits. Return how many we filled.

        With a user, this is a login page: also replace what is already in the fields. With
        `loose`, only fill in the text fields that are not in a form.
        """
        filled, done, self.last_field = 0, {}, None
        fields = self.fields(root)
        choices = [info for info, _ in fields if info["kind"] == "radio" and info["visible"]]
        # A setup can ask to choose something, such as a database, before you can go on.
        first = choices[0] if choices and self.in_setup() else None
        if any(info["checked"] for info in choices):
            first = None
        for info, field in fields:
            kind, name = info["kind"], info["name"].lower()
            if not info["visible"] or info["search"] or self.is_captcha(info):
                continue
            if loose and not is_loose(info):
                continue
            with suppress(Exception):
                if info is first:
                    # Often the label is made to look like a button, on top of the real field.
                    field.evaluate("e => e.click()")
                    done[info["index"]] = "chosen"
                elif kind in ("checkbox", "radio"):
                    if not info["checked"] and (info["required"] or TERMS.search(name)):
                        field.check(force=True)
                        done[info["index"]] = "chosen"
                elif kind == "select":
                    choices = [value for value in info["options"] if value]
                    if info["empty"] and choices:
                        field.select_option(choices[0])
                        done[info["index"]] = "chosen"
                elif kind == "editor":
                    # Not with our name: that is for a sign-up, and this is already the app itself.
                    if info["empty"] and text != self.full_name:
                        field.click()
                        self.page.keyboard.type(text)
                        done[info["index"]] = "a text"
                        filled += 1
                elif (
                    info["empty"]
                    or info["value"] in self.taken
                    or (user and kind in ("text", "email", "password"))
                ):
                    value = self.value_for(kind, name, text, user, password)
                    if self.setup_code and not user and self.is_for_code(info):
                        value = self.setup_code
                    if value is not None:
                        field.fill(value, timeout=1000)
                        done[info["index"]] = self.kind_of_value(value, kind, user)
                        filled += 1
                        if kind != "textarea":  # there, Enter makes a new line
                            self.last_field = info, field
        # Some apps only check a field, or enable their button, after you leave it.
        with suppress(Exception):
            self.page.evaluate(LEAVE_FIELD)
            self.page.wait_for_timeout(100)
        self.note_fields([info for info, _ in fields], done)
        return filled

    def note_fields(self, fields: list[dict], done: dict[int, str]):
        """Tell what we did with each field. Never what we filled in."""
        if self.noting:
            seen = [info for info in fields if info["visible"]]
            told = [(i["kind"], i["label"][:200], done.get(i["index"], "")) for i in seen]
            self.note(filled=told)

    def kind_of_value(self, value: str, kind: str, user: str | None) -> str:
        if value == self.setup_code:
            return "the setup code"
        if kind == "password":
            return "our password" if value == self.password else "the password of the account"
        names = {user: "the name of the account", self.email: "our email", self.user: "our name"}
        return names.get(value, "a text")

    def was_refused(self, address: str) -> bool:
        """Tell if the form that we just sent from this address has something wrong in it."""
        if self.page.url != address:
            return False
        return {*self.statuses} <= {400, 422} if self.statuses else not self.wrote

    def choose(self, root) -> bool:
        """Fill in numbers and choose from lists, because the app did not take our text there.

        Not the first time: many of these fields can also take a text, and then a leak is easier to
        see. Tell if anything changed.
        """
        changed = False
        for info, field in self.fields(root):
            with suppress(Exception):
                if info["kind"] == "number":
                    ours = info["wrong"]
                else:  # leave what was there before us
                    ours = info["kind"] == "text" and info["value"] in ("", self.canary)
                if not ours or not info["visible"] or info["search"]:
                    continue
                value = info["choices"][0] if info["choices"] else None
                if info["kind"] == "number" or info["numeric"] or AMOUNT.search(info["name"]):
                    value = info["least"] or info["most"] or "1"
                if value is not None:
                    field.fill(value, timeout=1000)
                    changed = True
                elif info["suggests"]:
                    changed |= self.pick(field, info["value"])
        with suppress(Exception):
            for button in root.locator(LISTS).all()[:5]:
                changed |= self.pick(button)
        return changed

    def pick(self, field, text: str | None = None) -> bool:
        """Choose from the list that this button opens, or this field with `text` in it."""
        # Some lists can make what we typed, and some are only there after the first letter.
        for typed in (None,) if text is None else (text, "", "a"):
            field.click(timeout=1000)
            if typed is not None:
                field.fill(typed, timeout=1000)
            self.settle()
            options = [
                (self.canary not in info["label"], info["index"], option)
                for info, option in self.read("[role=option]", READ_CONTROLS, None)
                if info["visible"] and info["label"] and not DANGER.search(info["label"])
            ]
            if options:
                min(options, key=lambda option: option[:2])[2].click(timeout=1000)
                return True
        if text is not None:
            field.fill(text, timeout=1000)
        return False

    def value_for(self, kind, name, text, user, password) -> str | None:
        if kind == "password":
            return password or self.password
        if user:
            return user
        if kind == "email" or "mail" in name or "correo" in name:
            return self.email
        if kind == "url" or WEB_ADDRESS.search(name):
            return f"https://example.com/{text}"
        special = {"tel": "5550100", "number": "1", "date": "2026-01-02", "time": "12:00"}
        special |= {"datetime-local": "2026-01-02T12:00", "month": "2026-01", "week": "2026-W02"}
        if kind in special:
            return special[kind]
        if kind in ("text", "textarea"):
            if USER_NAME.search(name):
                return self.user
            return text
        return None

    def send(self, root, sign_up: bool = False) -> bool:
        """Press the button that sends this form."""
        body = self.page.locator("body")
        button = self.send_button(root, sign_up=sign_up)
        button = button or self.send_button(body, outside=True, clear=True)
        if not button:
            if self.press_enter():
                return True
            button = self.send_button(body, outside=True)
        return self.click(button, sends=True) if button else True

    def press_enter(self) -> bool:
        """Send a form without a button, as in many lists. Tell if the page really sent something.

        Without a form around the field, JavaScript can wait for Enter.
        """
        if not self.last_field or self.enter_is_dangerous():
            return False
        field, address, wrote = self.last_field[1], self.page.url, self.wrote
        before, self.sent = self.lines() if self.noting else [], []
        self.wrote = self.went_out = silent = False
        with suppress(Exception):
            form = self.this_form()
            # Some pages already save it when we leave the field, and make it empty.
            if not field.input_value(timeout=1000):
                self.wrote = wrote
                return True
            field.press("Enter", timeout=1000)
        self.settle()
        with suppress(Exception):
            silent = self.is_silent(form, "Enter")
        if self.noting:
            self.note_answer("Enter", before, silent=silent or None)
        sent = self.wrote or self.page.url != address
        self.wrote |= wrote
        return sent

    def enter_is_dangerous(self) -> bool:
        """Tell if Enter could press a button that we leave alone, such as "Delete list".

        The browser presses the first button of the form, also one that nobody can see. It never
        presses a link. Without a form it presses nothing, but JavaScript can still do the same as
        a button to delete something right next to the field.
        """
        info, field = self.last_field
        controls = [found for found, _ in self.controls(self.around(field))]
        if info["form"] is not None:
            # A button can also be outside its form.
            controls += [found for found, _ in self.controls() if found["form"] == info["form"]]
        for found in controls:
            name = name_of(found)
            if found["href"] is not None:
                continue
            if is_dangerous(found) or DANGER.search(name):
                return True
            if info["form"] is None:
                continue
            if LOG_OUT.search(name):
                return True
            if found["submit"] and (NOT_SEND.search(name) or OTHER_LOGIN.search(name)):
                return True
        return False

    def around(self, field):
        """Return the form or the dialog around a field, or otherwise what is right around it."""
        if places := self.out_of_part(field):
            every = self.page.locator("*")
            return every.nth(places["form"] if places["form"] >= 0 else places["near"][0])
        near = "ancestor::*[self::form or self::dialog or @role='dialog'][1]"
        found = field.locator(f"xpath={near}")
        return found if found.count() else field.locator("xpath=..")

    def out_of_part(self, field) -> dict | None:
        """Tell what is around a field that is in a web component, or None for all other fields."""
        with suppress(Exception):
            if field.evaluate("e => !!e.getRootNode().host", timeout=1000) is True:
                element = field.element_handle(timeout=1000)
                places = self.page.locator("*").evaluate_all(AROUND, element)
                return places if places["near"] else None
        return None

    def send_button(self, root, outside: bool = False, sign_up: bool = False, clear: bool = False):
        """Find the best button. With `outside`, it is not in the form, so be more careful.

        `clear`: its words have to say that it sends something, because "Menu" doesn't. The same for
        "Add" if that opens a menu.
        """
        options, setup = [], self.in_setup()
        # The button of a form that we filled in can say more, but here is nothing to fill in.
        empty = setup and not self.count_fields()
        for info, control in self.controls(root):
            label = info["label"]
            # In a setup, "Get started" goes on too.
            goes_on = NEXT.search(label) or (setup and SIGN_UP.search(label))
            if not info["visible"] or is_dangerous(info) or OTHER_LOGIN.search(label):
                continue
            # "Save and log out" can be the button of our form, but not one outside of it.
            if (outside or not label) and LOG_OUT.search(name_of(info)):
                continue
            if (empty or (outside and not info["submit"])) and DANGER.search(label):
                continue
            if NOT_SEND.search(label) or (info["href"] and not NEXT.search(label)):
                continue
            if not info["submit"] and PASSWORD_WORD.search(label):
                continue  # this shows the password
            if outside and (LOG_IN.search(label) or label in self.old_labels):
                continue
            if clear and (info["menu"] or not (SEND.search(label) or goes_on)):
                continue
            if info["submit"] or SEND.search(label) or goes_on:
                # A link such as "Next step" is only used if there is no real button.
                old = label in self.old_labels
                # In a setup, other buttons add something optional and only "Next" moves on.
                other = setup and not NEXT.search(label)
                last = setup and bool(RESTORES.search(label))
                rank = (bool(info["href"]), old, last, other, not info["submit"])
                rank = (*rank, not SEND.search(label))
                # One form can have a button to log in and another one to sign up.
                login = sign_up and bool(LOG_IN.search(label))
                options.append((login, *rank, info["index"], control))
        return min(options, key=lambda option: option[:-1])[-1] if options else None

    def own_frames(self, page=None) -> list:
        """Return child frames that belong to the app itself."""
        return [frame for frame in (page or self.page).frames[1:] if self.is_ours(frame.url)]

    def form_with_password(self):
        """Return the form around the password field, or the page if there is no form."""
        for scope in (self.page, *(self.own_frames() if self.login_in_frame else ())):
            for index in range(scope.locator("form").count()):
                form = scope.locator("form").nth(index)
                if self.password_fields(form):
                    return form
            if scope is not self.page and self.password_fields(scope):
                return scope.locator("body")
        return self.page.locator("body")

    # --- Getting in ---------------------------------------------------------

    def first_look(self) -> dict:
        """Open the start page, only to see which addresses the app uses."""
        self.open("/")
        with suppress(Exception):
            # With this in a page, the browser goes to https:// after a redirect, and that part of
            # the app never loads. We can only ignore the whole policy, so other servers that it
            # doesn't allow can then be in the report too.
            if self.page.evaluate(READ_POLICY):
                self.config["no_policy"] = True
                # These load from now on. What really needs https:// comes back in the next steps.
                self.not_loaded.clear()
        return {"ok": True}

    def start_over(self, address: str | None, setup_code: str, https: list[str]) -> dict:
        """Become a new visitor, and open the app on this address from now on, if there is one.

        With a setup code, this is the visitor who may do the setup. `https` lists the addresses
        where the app speaks HTTPS itself.

        A browser keeps files, and then only asks if they are still the same. After the first look
        it would not really load them anymore, and then they don't count as public.
        """
        self.context.close()
        if address:
            self.config["address"] = address
            self.base = f"http://{address}"
        self.setup_code = setup_code
        self.https = https
        self.context, self.kept = self.new_context(), None
        self.page = self.context.new_page()
        self.waiting.clear()
        return {"ok": True}

    def before(self) -> dict:
        """Open everything that is meant for people without an account."""
        self.deadline = time.monotonic() + 60
        if not self.open("/"):
            return self.explain("the start page did not open")
        title, start, public = self.page.title(), self.page.url, []
        setup = self.in_setup()
        for pattern in (LOG_IN, SIGN_UP):
            public += self.links()
            found = self.find(pattern, avoid=OTHER_LOGIN)
            # Without a link it can be the button of the login form itself, so leave that alone.
            if found and (found[0]["href"] or not self.passwords()) and self.click(found[1]):
                public += self.links()
                self.open(start)
        # Whatever these pages link to is public too, such as "About" or "Help".
        seen = self.visit_pages(public, create=False, limit=15)
        # And what is in a closed menu. That comes last, so it takes no time from the others.
        if self.time_left() and self.open(start):
            hidden = [*self.open_menus(), *self.menu_links]
            self.visit_pages([x for x in hidden if x not in seen], False, limit=15, skip=seen)
        return {"ok": True, "title": title, "setup": setup}

    def before_again(self) -> dict:
        """Look around as a new visitor, now that the app is ready for use."""
        other = self.someone_else()
        try:
            return other.before()
        finally:
            other.context.close()

    home = "/"  # the page that shows if we are logged in

    known = None  # what we could press and tick on the page where we sent the login

    def remember_page(self):
        with suppress(Exception):
            shown = [*self.controls(), *self.fields()]
            self.known = {info["label"] for info, _ in shown if info["visible"]} - {""}

    def finish_login(self):
        """Do what an app can still ask right after the login, such as to accept something.

        That has to be now, because the app can forget the login if we open another page. This never
        says that we are in.
        """
        known, self.known = self.known, None
        answers = self.login_statuses[-1:] or self.statuses
        # Some apps answer the right login with a 403 until this is done.
        if known is None or (answers and min(answers) >= 400 and 403 not in answers):
            return
        for _ in range(3):  # there can be more than one of these steps
            before = self.look(self.page), self.page.url
            dialogs = self.page.locator(DIALOGS)
            roots = [dialogs.nth(number) for number in reversed(range(dialogs.count()))]
            if not any(self.do_step(root, known) for root in [*roots, None]):
                return
            if (self.look(self.page), self.page.url) == before:
                return

    def do_step(self, root, known: set[str]) -> bool:
        """Tick the boxes and press the button that goes on. `root`: a dialog, or None for the page.

        Its words can be about anything, so look at what is there: nothing to fill in, and only a
        few things that the login page didn't have. The app itself has more than that.
        """
        fields = self.read(f"{FIELDS}, [role=checkbox]", READ_FIELDS, root)
        fields = [(info, field) for info, field in fields if info["visible"]]
        if any(info["kind"] not in ("checkbox", "radio", "select") for info, _ in fields):
            return False
        if self.has_captcha():
            return False
        boxes = [
            (info, field)
            for info, field in fields
            if info["kind"] == "checkbox" and not info["checked"] and info["label"] not in known
        ]
        before = [i for i, _ in self.controls(root) if i["visible"] and not i.get("box")]
        new = [info for info in before if info["label"] not in known]
        if root is None and (len(new) > (5 if boxes else 3) or any(map(adds_something, new))):
            return False
        done = {}
        for info, field in boxes:
            about = f"{info['name']} {info.get('beside', '')}"
            if DANGER.search(about) or (CAPTCHA_FIELD.search(about) and not info["required"]):
                continue
            with suppress(Exception):
                field.evaluate("e => e.click()")  # the real one is often behind a picture
                done[info["index"]] = "chosen"
        if done:
            self.page.wait_for_timeout(100)
            self.note_fields([info for info, _ in fields], done)
        button = self.step_button(root, known, {info["label"] for info in before})
        return button is not None and self.click(button, sends=True)

    def step_button(self, root, known: set[str], awake: set[str]):
        """Find the button that goes on. `awake`: the ones that already worked before we ticked."""
        options = {}
        for info, control in self.controls(root):
            label = info["label"]
            if not info["visible"] or not label or label in known or info["href"]:
                continue
            if info["menu"] or info.get("box") or is_dangerous(info) or adds_something(info):
                continue
            wrong = (DANGER, LOG_OUT, LOG_IN, OTHER_LOGIN, NOT_SEND, GO_AWAY, MENU)
            if any(pattern.search(label) for pattern in wrong):
                continue
            goes_on = any(pattern.search(label) for pattern in (SEND, NEXT, TERMS))
            rank = label in awake, not goes_on, not info["submit"]
            options.setdefault(rank, []).append((len(label), info["index"], control))
        if not options:
            return None
        rank = min(options)
        best = options[rank]
        if len(best) > 1 and rank[1]:
            return None  # one of them can be "Decline", in words that we don't know
        # "I do not agree" is longer than "I agree".
        return min(best, key=lambda option: option[:2])[2]

    def got_in(self) -> bool:
        """Tell if the form that we just sent let us in."""
        self.finish_login()
        landed = "" if self.wants_password() else self.here()
        if not landed.startswith(("/", "http")):
            landed = ""  # the connection was lost, and this is a page of the browser itself
        answers = [self.logged_in()]
        # Some start pages are the same for everyone. Then look at the page where we ended up. If
        # that is the start page, a "no" only means that we saw no sign there, so look closer.
        if landed and not answers[0] and (landed != "/" or answers[0] is False):
            answers.append(self.logged_in(landed))
            if answers[1]:
                self.home = landed
        got_in = any(answers)
        # Whoever asked has to know that this is not a "no". For an error, `app_failed` says it.
        self.unclear |= not got_in and None in answers and not self.app_failed
        return got_in

    def let_in(self, with_password: bool, new_account: bool = False) -> bool:
        """Tell the same after a whole login or sign-up. Without a password, the answer is no.

        A page that asks for the code from an email is also only for us, and later it would still
        look like a login. But some apps really make a new account with only a name.
        """
        home = self.home
        got_in = self.got_in()
        if got_in and not with_password and not (new_account and self.only_we_can_log_out()):
            self.unclear, self.home = True, home
            self.forget()
            return False
        return got_in

    def only_we_can_log_out(self) -> bool:
        """Look for the strongest proof that we are in, on a page that wants nothing more from us.

        "Check your mail" can have a button to log out too.
        """
        self.open(self.home)
        self.wait_for_content(self.page)
        if self.is_down() or self.must_finish():
            return False
        stranger = self.new_context()
        stranger.route("**/*", self.keep_out)
        try:
            page = stranger.new_page()
            self.open(self.home, page)
            if self.is_down():
                return False
            self.wait_for_content(page)
            # In words that we don't know, it can still be a message.
            if self.is_small(self.page) and not self.new_fields(page):
                return False
            return bool(self.shows_log_out(self.page)) and not self.shows_log_out(page)
        finally:
            stranger.close()

    def shows_log_out(self, page) -> bool:
        found = self.find(SURE_LOG_OUT, page, visible=False) or self.find_log_out(page, sure=True)
        return bool(found)

    def must_finish(self) -> bool:
        """Tell if the app first wants a code, or a click on a link in an email."""
        fields = [info for info, _ in self.fields() if info["visible"]]
        if any(info.get("short") or MAILED_CODE.search(info["name"]) for info in fields):
            return True
        words = " ".join([urlsplit(self.page.url).path, *self.lines()])
        asks = self.wants_email_verification or VERIFY_EMAIL_TEXT.search(words)
        return bool(asks) or self.asks_for_code()

    def wants_password(self) -> bool:
        """Tell if this page is for logging in, or for choosing a new password.

        Where you can log out, a password field is for something else, such as a new email address.
        """
        if self.asks_new_password():
            return True
        return bool(self.passwords()) and not self.find(SURE_LOG_OUT, visible=False)

    def logged_in(self, landed: str | None = None) -> bool | None:
        """Tell if we are logged in, or None if the app doesn't show it, also not after a while."""
        failed_before = self.app_failed
        for seconds in (0, 1, 2):
            if seconds:
                self.page.wait_for_timeout(seconds * 1000)
            answer = self.compare(landed, wait=not seconds)
            if answer is not None:
                self.app_failed = failed_before
                return answer
        return None

    def compare(self, landed: str | None, wait: bool) -> bool | None:
        """Compare what we see with what a new visitor sees.

        None: the pages differ, but that proves nothing. For example, one of us got an error, or we
        got only a message. It also doesn't prove that we are out.
        """
        self.open(landed or self.home)
        if self.is_down():
            return None
        if wait:
            self.wait_for_content(self.page)
        if self.wants_password():
            return False
        mine, status = self.look(self.page), self.status
        stranger = self.new_context()
        stranger.route("**/*", self.keep_out)
        try:
            page = stranger.new_page()
            self.open(landed or self.home, page)
            if self.is_down():
                return None
            if wait:
                self.wait_for_content(page)
            if self.find(SURE_LOG_OUT, visible=False):
                if not self.find(SURE_LOG_OUT, page, visible=False):
                    return True
            theirs = self.look(page)
            # The address alone says nothing: some login pages get a new one for every visit.
            if mine[1] == theirs[1] or self.passwords():
                return False
            # The app can also refuse only us. But a page that doesn't exist is only for us if a
            # visitor has to log in first.
            refused = status >= 400 and status not in (404, self.status)
            logins = self.logins(self.page)
            # We are out if we still get the same buttons to log in as a visitor, or nothing else.
            # Another link with such words can also be for who is in, such as "Login settings".
            only_logins = logins and len(logins) == self.count_shown(self.page)
            out = not refused and (self.same_login(page) or only_logins)
            message = self.is_small(self.page) and not self.new_fields(page)
            if not (refused or message):
                if self.passwords(page) and not landed:
                    return True
                if out:
                    return False
                if not logins:
                    # On some start pages, only a button to log in shows that you are a visitor.
                    if self.logins(page) or self.passwords(page):
                        return True
                    if not landed:
                        return mine[0] != theirs[0]
            # A page about a wrong password can also be only for us, so now we need a proof.
            return self.proves_login(landed or self.home, page) or (False if out else None)
        finally:
            stranger.close()

    def logins(self, page) -> list[str]:
        """List the buttons and links to log in, and others with such words."""
        return [info["label"].lower() for info, _ in self.find_all(LOG_IN, page, icons=False)]

    def same_login(self, page) -> bool:
        """Tell if we still get everything with which a visitor can log in.

        One of them is not enough: "Login help" can be at the bottom of every page.
        """
        theirs = set(self.logins(page))
        return bool(theirs) and theirs <= set(self.logins(self.page))

    def new_fields(self, page) -> bool:
        """Tell if we can fill in something that a visitor can't. A message doesn't have that."""
        ours, theirs = (
            {info["name"] for info, _ in self.fields(which) if info["visible"]}
            for which in (self.page, page)
        )
        # With a code, we may still have to prove who we are.
        return bool(ours - theirs) and not self.asks_for_code()

    def is_small(self, page) -> bool:
        """Tell if a page is empty, or has only a few words and almost nothing to click on.

        That can be a message such as "You are blocked", in any words and any language.
        """
        return self.count_shown(page) <= 3 and len(self.look(page)[1]) < 300

    def proves_login(self, address: str, page) -> bool:
        """Look for something that only someone with an account can have. `page` is a visitor's."""
        start = self.look(self.page)
        links = [
            info["href"]
            for info, _ in self.controls()
            if info["visible"]
            and info["href"]
            and self.is_ours(info["href"])
            # Look at the address too: "Bye" can lead to /logout.
            and not (is_dangerous(info) or UNSAFE.search(unquote(info["href"])))
            and not LOG_OUT.search(f"{name_of(info)} {unquote(info['href'])}")
        ]
        if self.find_log_out(sure=True) and not self.find_log_out(page, sure=True):
            # On another page, that button says nothing about this one.
            if self.look(self.page)[0] == start[0]:
                return True
        try:
            return any(self.is_private(link, start[1], page) for link in links[:3])
        finally:
            self.open(address)

    def is_private(self, link: str, start: str, page) -> bool:
        """Tell if we can open this link, while a visitor has to log in there."""
        self.open(link)
        if not 200 <= self.status < 300 or self.wants_password():
            return False
        ours = self.look(self.page)[1]
        if not ours.strip() or ours == start:
            return False  # if the app blocks us, every page says the same
        self.open(link, page)
        if self.status in (401, 403):
            return True  # some apps only say "Unauthorized", without a way to log in
        asks = self.passwords(page) or self.logins(page)
        return bool(asks and not self.is_down() and not self.same_login(page))

    def count_shown(self, page) -> int:
        """Count what you can click on or fill in."""
        return sum(info["visible"] for info, _ in [*self.controls(page), *self.fields(page)])

    def can_load_more(self, page) -> bool:
        """Tell if this page has scripts, frames or a refresh tag that can still change it.

        A static answer such as a plain-text 401 can never fill itself in by waiting.
        """
        with suppress(Exception):
            return bool(
                page.evaluate(
                    "() => !!document.querySelector("
                    "'script, meta[http-equiv=refresh i], iframe, [onload]')"
                )
            )
        return True

    def wait_for_content(self, page):
        """Some pages are empty at first, until a slow part of the app has answered."""
        if not self.can_load_more(page):
            return
        for _ in range(20):
            if self.count_shown(page) or not self.is_small(page):
                break
            page.wait_for_timeout(500)

    def keep_out(self, route):
        """Keep a request out of the recording, because this visit is not ours.

        Only our proxy may see the header, or the app could hide its own requests with it. A
        redirect takes it along, but the proxy blocks each one that leads somewhere else.
        """
        if self.give_kept_file(route):
            return
        ours = {"X-Unlatched-Replay": self.config["not_recorded"]}
        changes = {}
        if self.is_ours(route.request.url):
            changes["headers"] = {**route.request.headers, **ours}
        with suppress(Exception):  # the page can be closed by now
            route.continue_(**changes)

    def look(self, page) -> tuple[str, str]:
        with suppress(Exception):
            text = re.sub(r"[\d\s]+", " ", page.locator("body").evaluate(READ_TEXT))
            return urlsplit(page.url).path, text
        return "", ""

    def enter(self) -> dict:
        answer = self.find_a_way_in()
        if not answer["ok"]:
            fields = self.fields() if self.noting else []
            self.note(fields=[(i["kind"], i["label"][:200]) for i, _ in fields if i["visible"]])
            no_login = answer["why"] == NO_LOGIN and not self.in_doubt()
            answer = self.explain(answer["why"])
            if no_login:
                answer["no_login"] = self.watching = True
        self.noting = not answer["ok"] and self.noting
        # The app itself can also have forms that ask for a code, and those would save this one.
        self.setup_code = ""
        if self.changed:
            answer["changed"] = self.changed
            if answer["ok"]:
                answer["how"] += ", and chose a new password"
        return answer

    def explain(self, why: str) -> dict:
        """Add the addresses that didn't work, because one of those can be the reason."""
        if port := self.https_port:
            why += f". This port sends visitors to HTTPS on port {port}. "
            return {
                "ok": False,
                "why": f"{why}Choose that one with --port {port}",
                "other_port": True,
            }
        if self.missing:
            needs = ", ".join(sorted(self.missing))
            why += f". Its pages also need {needs}, which is not in the compose file"
        if self.not_loaded:
            why += f". It needs {min(self.not_loaded)}, and https:// doesn't work in the sandbox"
            if not self.https:
                why += ". If the app has another port for HTTPS, choose that one with --port"
        if self.not_reached:
            place = min(self.not_reached)
            why += f". It needs {place}, and a browser normally can't reach a container"
        return {"ok": False, "why": why}

    def has_captcha(self) -> bool:
        """Tell if this page has a captcha. Never try to solve one."""
        if any(info["visible"] and self.is_captcha(info) for info, _ in self.fields()):
            return True
        with suppress(Exception):
            return bool(self.page.evaluate(HAS_CAPTCHA))
        return False

    def is_captcha(self, info: dict) -> bool:
        """Tell if this field wants an answer. "I am not a robot" is only a box to tick."""
        return info["kind"] != "checkbox" and bool(CAPTCHA_FIELD.search(info["name"]))

    def check_verify_email(self, before_url: str, before_lines: list[str], login: bool = False):
        """Notice when a submitted form leads to an email-verification or sign-in-link message.

        After a `login`, a line about a password is about the one that we just filled in.
        """
        lines = [line for line in self.lines() if line.strip()]
        if self.page.url != before_url and not self.passwords():
            lines.append(self.look(self.page)[0])  # an address such as /verify-email
        else:
            lines = [line for line in lines if line not in before_lines]
        lines = [line for line in lines if not (login and PASSWORD_WORD.search(line))]
        text = " ".join(line for line in lines if not NOT_VERIFIED.search(line))
        self.wants_email_verification |= bool(VERIFY_EMAIL_TEXT.search(text))

    def find_a_way_in(self) -> dict:
        self.deadline = time.monotonic() + 180
        self.got_error, self.got_page, self.only_failed = False, False, None
        self.wants_email_verification = self.saw_captcha = False
        for user, password in self.given_logins:
            self.note(tries="a login that we got, or that we found in the settings or the log")
            if self.log_in(user, password):
                return {"ok": True, "how": f"logged in as {user}"}
        if self.only_given:
            if self.got_error and not self.got_page:
                return {"ok": False, "why": TOO_MANY_REQUESTS if self.too_many else ONLY_ERRORS}
            if self.wants_email_verification:
                return {"ok": False, "why": VERIFY_EMAIL}
            if self.too_many:
                return {"ok": False, "why": TOO_MANY_REQUESTS}
            if self.only_failed and not self.login_page:
                return {"ok": False, "why": f"{EVERY_PAGE_FAILED}: {self.only_failed}"}
            if self.silent and not self.sent_form:
                return {"ok": False, "why": NOTHING_SENT}
            why = "the app did not accept this --user and --password"
            if self.unclear or self.app_failed:
                why = f"{UNCLEAR} this --user and --password works"
            return {"ok": False, "why": why}
        self.note(tries="a login that is already filled in")
        if self.use_filled_in_login():
            return {"ok": True, "how": "used the login that the app had already filled in"}
        self.note(tries="signing up")
        if how := self.create_account():
            return {"ok": True, "how": how}
        for user, password in self.common_logins:
            self.note(tries="a well-known login")
            if self.time_left() and self.log_in(user, password):
                return {"ok": True, "how": f"logged in with the well-known login {user}/{password}"}
        if self.logged_in():
            return {"ok": True, "how": "got in"}
        if self.got_error and not self.got_page:
            return {"ok": False, "why": TOO_MANY_REQUESTS if self.too_many else ONLY_ERRORS}
        if self.wants_email_verification:
            return {"ok": False, "why": VERIFY_EMAIL}
        if self.saw_captcha:
            return {"ok": False, "why": CAPTCHA}
        if self.too_many:
            return {"ok": False, "why": TOO_MANY_REQUESTS}
        if self.asks_for_code() and not self.find(LOG_IN):
            why = "found no login page, but a field for a secret or code that we don't have"
            return {
                "ok": False,
                "why": f"{why}. If its setup needs one, its log may say where it is",
            }
        if self.silent and not self.sent_form:
            return {"ok": False, "why": NOTHING_SENT}
        if self.unclear:
            return {"ok": False, "why": f"{UNCLEAR} a login or a new account works"}
        on_page = self.passwords() or self.has_login_step() or self.find(LOG_IN)
        # We may have found the login on an address that no page leads to.
        if not on_page and not self.login_page:
            if self.only_failed:
                return {"ok": False, "why": f"{EVERY_PAGE_FAILED}: {self.only_failed}"}
            return {"ok": False, "why": NO_LOGIN}
        return {"ok": False, "why": "could not create an account or log in"}

    def create_account(self) -> str | None:
        """Sign up. Return how that went, or None if we didn't get in."""
        if self.sign_up():
            return "created an account"
        # That can have been a setup page, which leads to the sign-up page.
        if self.tried_sign_up:
            self.wait_for_restart()
            if self.sign_up():
                return "created an account"
        for user in dict.fromkeys([*self.names, self.user, self.email]):
            # Some apps ask to log in after signing up. Without a sign-up this can't work.
            if self.tried_sign_up and self.log_in(user, self.password):
                return "created an account and logged in"
        return None

    def wait_for_restart(self):
        """Some apps start again after their setup, for example because they make a database."""
        end = min(self.deadline, time.monotonic() + 90)
        while not self.open("/") and time.monotonic() < end:
            self.page.wait_for_timeout(1000)

    def use_filled_in_login(self) -> bool:
        if not self.go_to_login():
            return False
        root = self.form_with_password()
        fields = [info for info, _ in self.fields(root)]
        secrets = [info for info in fields if info["kind"] == "password"]
        if not secrets or any(info["empty"] for info in secrets):
            return False
        names = [info["value"] for info in fields if info["kind"] in ("text", "email")]
        self.last_field = self.password_fields(root)[-1]
        self.remember_page()
        self.send(root)
        if not self.got_in():
            return False
        self.account = next(iter(names), None)
        return True

    account = None  # the name that we logged in with

    def known_as(self) -> list[str]:
        """Return the names that our account can have in the app, the most likely one first."""
        return [name for name in dict.fromkeys([self.account, *self.names]) if name]

    def send_login(self, root, user: str | None, password: str, sign_up: bool = False):
        """Send a login or a sign-up, and remember what the app says about that request.

        The page can send other things at the same time, such as statistics. Those say nothing about
        our login, but we can't always see which request is which: some pages hide the password.
        """
        self.wrote, self.busy, self.other_failure = False, 0, 0
        self.statuses = self.login_statuses = ()
        self.login = user, password
        self.remember_page()
        try:
            self.fill_and_send(root) if sign_up else self.send(root)
        finally:
            self.login = None
        if self.login_statuses:
            if self.login_statuses[-1] != 429:
                self.busy = 0
        elif self.other_failure:
            self.app_failed, self.too_many = True, self.other_failure == 429

    def is_silent(self, form: tuple, button: str) -> bool:
        """Tell if the page sent nothing after this button, and first give it more time.

        Some pages say "One moment, please" before they send the form. But the page can also refuse
        what we filled in, so wait only once for the same form. Without a field, we filled in
        nothing, and then it can be any button.
        """
        if not self.login or len(form) < 2:
            return False
        looks, waited = 0 if (form, button) in self.silent else MAX_SILENCE * 4, 0
        while not self.went_out:
            now = self.this_form()
            if now != form and len(now) > 1:
                return False  # the next step, and that one only needs the page itself
            if waited == looks:
                self.silent |= {(form, button)}
                return True
            self.page.wait_for_timeout(250)
            waited += 1
        self.sent_form = True
        if waited:
            self.settle()
        return False

    def may_send_again(self) -> bool:
        """Wait if the app was too busy to look at the form that we just sent, and said so."""
        seconds, self.busy = self.busy, 0
        return bool(seconds) and self.wait(seconds, self.page)

    def was_judged(self, names: list[dict], user: str) -> bool:
        """Tell if the app compared this login with its accounts, by what happened to the form."""
        answers = {*(self.login_statuses[-1:] or self.statuses)}
        if not answers and not self.wrote:
            return False  # the page did not even send it
        if {400, 422} & answers:
            return False  # some apps say this for a wrong password too, but we can't tell
        if answers and answers <= {401, 403}:
            return True
        return "@" in user or not any(only_takes_email(info) for info in names)

    def log_in(self, user: str, password: str, again: bool = False) -> bool:
        failed_before, self.judged = (self.app_failed, self.too_many), False
        if not self.go_to_login():
            return False
        self.login_page = self.here()
        root = self.form_with_password()
        if not self.passwords():
            # Some apps ask for the name first and the password on the next page.
            before_url, before_lines = self.page.url, self.lines()
            self.fill(root, user, user=user)
            self.send_login(root, None, user)
            self.wait_for_password()
            if not self.passwords() and not again and self.may_send_again():
                self.app_failed, self.too_many = failed_before
                return self.log_in(user, password, again=True)
            if not self.passwords():
                self.check_verify_email(before_url, before_lines, login=True)
                before, self.account = self.account, user
                self.let_in(with_password=False)
                self.account = before
                self.unclear = True  # nobody refused this password, because we never sent it
                return False
            root = self.form_with_password()
        asked = self.asks_new_password()
        before_url, before_lines = self.page.url, self.lines()
        names = [i for i, _ in self.fields(root) if i["visible"] and i["kind"] in ("text", "email")]
        self.fill(root, user, user=user, password=password)
        self.send_login(root, user, password)
        # Without JavaScript, a form can also send with GET.
        self.wrote |= self.page.url != before_url
        self.judged = not self.app_failed and self.was_judged(names, user)
        # Check before got_in() navigates back to "/".
        self.check_verify_email(before_url, before_lines, login=True)
        self.finish_login()
        # With our own password, this account doesn't need a new one.
        if self.asks_new_password() and not asked and password != self.password:
            return self.change_password(user, password)
        before, self.account = self.account, user  # a menu can have this name
        # Whoever is in can't log in again, so look at that first. Then a login that works is never
        # lost, also if something else on the page was too busy.
        busy = self.busy
        if self.got_in():
            return True
        self.account, self.busy = before, busy
        if not again and self.may_send_again():
            self.app_failed, self.too_many = failed_before
            return self.log_in(user, password, again=True)
        return False

    def wait_for_password(self):
        """Some pages take a moment to show this field, for example because it slides in."""
        for _ in range(8):
            if self.passwords():
                break
            self.page.wait_for_timeout(250)

    def forget(self):
        """Forget what the app knows about us, so that we are a visitor again."""
        with suppress(Exception):
            self.context.clear_cookies()
            self.page.evaluate("localStorage.clear(), sessionStorage.clear()")

    def password_fields(self, root=None, in_frames: bool = False) -> list:
        found = [(i, f) for i, f in self.fields(root) if i["kind"] == "password" and i["visible"]]
        if found or not in_frames:
            return found
        for frame in self.own_frames(root):
            found += [
                (i, f) for i, f in self.fields(frame) if i["kind"] == "password" and i["visible"]
            ]
        return found

    def asks_new_password(self) -> bool:
        fields = self.password_fields(in_frames=self.login_in_frame)
        return len(fields) > 1 or any(NEW_PASSWORD.search(info["name"]) for info, _ in fields)

    changed = None  # the account that we had to give a new password

    def change_password(self, user: str, old: str) -> bool:
        """Give this account our own password. Some apps want that right after the first login."""
        root = self.form_with_password()
        fields = self.password_fields(root)
        for_old = [
            (info, field)
            for info, field in fields
            if OLD_PASSWORD.search(info["name"]) and not NEW_PASSWORD.search(info["name"])
        ]
        if not for_old and len(fields) == 3:
            for_old = fields  # whatever its name is, the first one is for the old password
        for _, field in for_old[:1]:
            with suppress(Exception):
                field.fill(old)
                self.note(filled=[("password", "for the old password", "the old password")])
        known = len(self.names)
        self.remember_page()
        self.fill_and_send(root)  # this fills in our own password in the fields that are left
        # Some apps want a new name too, and that one comes first here.
        users = list(dict.fromkeys([*self.names[known:], user]))
        logins = [(name, self.password) for name in users]
        if not self.asks_new_password():
            # The old one doesn't work anymore, and we need this one if we have to start over.
            self.changed = " or ".join(users)
            self.given_logins = [*logins, *self.given_logins]
        self.account = users[0]
        # Some apps want you to log in again after this.
        return self.got_in() or any(self.log_in(*login) for login in logins)

    def has_login_step(self) -> bool:
        """Tell if this page is step 1 of a two-step login (email or name, then password)."""
        if self.passwords() or self.find(LOG_OUT):
            return False
        fields = [info for info, _ in self.fields() if info["visible"] and not info["search"]]
        if any(info["kind"] == "textarea" for info in fields):
            return False
        texts = [info for info in fields if info["kind"] in ("email", "text")]
        if not texts or len(texts) > 2:
            return False
        if any(NOT_LOGIN_FORM.search(info["name"]) for info in texts):
            return False
        has_id = any(
            info["kind"] == "email"
            or (LOGIN_FIELD.search(info["name"]) and not self.is_for_code(info))
            for info in texts
        )
        if not has_id:
            return False
        controls = [info for info, _ in self.controls() if info["visible"]]
        has_button = any(
            not info["href"]
            and (info["submit"] or SEND.search(info["label"]) or NEXT.search(info["label"]))
            and not NOT_LOGIN_FORM.search(info["label"])
            and not OTHER_LOGIN.search(info["label"])
            for info in controls
        )
        if not has_button:
            return False
        path = unquote(urlsplit(self.page.url).path).lower()
        title = ""
        with suppress(Exception):
            title = self.page.title()
        if LOG_IN.search(path) or LOG_IN.search(title):
            return True
        # Without a login path or title, only accept if the page asks to log in and has no
        # separate login link or newsletter/contact wording.
        has_login_link = any(info["href"] and LOG_IN.search(info["label"]) for info in controls)
        body = self.look(self.page)[1]
        return not has_login_link and bool(LOG_IN.search(body)) and not NOT_LOGIN_FORM.search(body)

    # Frames only count if the login form itself is in one. Any page can have a frame with a
    # password field, for example to open a locked note.
    login_in_frame = False
    other_login = None  # the page with a login that isn't a normal form, if there is no other one

    def look_in_frames(self):
        in_frame = not self.password_fields() and self.password_fields(in_frames=True)
        self.login_in_frame = bool(in_frame)

    def has_other_login(self) -> bool:
        """Tell if this page has a login form in a frame, or one that asks for the name first."""
        return bool(self.password_fields(in_frames=True)) or self.has_login_step()

    def go_to_login(self) -> bool:
        if self.other_login and self.open(self.other_login) and self.has_other_login():
            return True
        self.open("/")
        if self.passwords():
            return True
        # A normal form is the best one, so look everywhere for that first. A form that only asks
        # for a name or an email can also be there to join a waiting list.
        others = [self.here()] if self.has_other_login() else []
        found = self.find(LOG_IN, avoid=OTHER_LOGIN)
        if found and self.click(found[1]):
            self.look_in_frames()
            if self.passwords() or any(i["visible"] for i, _ in self.fields()):
                return True
        for path in LOGIN_PATHS:
            if self.open(path):
                if self.passwords():
                    return True
                if self.has_other_login():
                    others.append(self.here())
        if not others or not self.open(others[0]):
            return False
        self.other_login = others[0]
        self.look_in_frames()
        return True

    tried_sign_up = False
    answered = frozenset()  # sign-up forms that didn't let us in, and would say the same again

    def sign_up(self) -> bool:
        if not self.go_to_sign_up():
            return False
        self.tried_sign_up = True
        self.sign_up_page = self.here()
        secret = False  # True: the app wanted a password from us, or the code for its setup
        waited, failed_before = False, (self.app_failed, self.too_many)
        if self.this_form() in self.answered:
            return False  # it would only say the same again
        sent, answered = set(), set()
        for _ in range(8):  # some apps have a setup with several pages
            form = self.this_form()
            # The page can say something else now, but we would only send the same once more.
            if form in sent and self.passwords():
                break
            if form in sent and not self.wrote and self.is_filled_in():
                answered.add(form)  # only the page itself looked at it, such as "Not a valid name"
                break
            secret = secret or bool(self.passwords()) or self.asks_for_our_code()
            if self.has_captcha():
                # Never solve a captcha, and leave its field empty. Still send the form, because
                # a captcha badge or optional field may not block sign-up in the sandbox.
                self.saw_captcha = True
            before = self.look(self.page), self.page.url
            before_lines = self.lines()
            root = self.form_with_password() if self.passwords() else self.page.locator("body")
            self.send_login(root, None, self.password, sign_up=True)
            busy = self.busy
            if busy and not self.login_statuses and self.got_in():
                break
            self.busy = busy
            if not waited and self.may_send_again():
                waited, (self.app_failed, self.too_many) = True, failed_before
                if self.go_to_sign_up():
                    continue
                break
            sent.add(form)
            if any(status < 500 and status != 429 for status in self.login_statuses[-1:]):
                answered.add(form)
            self.check_verify_email(before[1], before_lines)
            now = self.look(self.page), self.page.url
            if now == before or not self.time_left():
                break
            if self.passwords() == 1 and not (self.is_sign_up() or self.starts_setup()):
                break  # we have an account, and now the app wants us to log in
            more = self.find(SEND, avoid=NOT_SEND, icons=False)
            more = more or self.find(NEXT, avoid=NOT_SEND, icons=False)
            # In a setup, the button can be off until you choose something.
            if not (self.passwords() or more or self.is_sign_up() or self.starts_setup()):
                break
            if self.find(LOG_OUT, visible=False):
                break
        got_in = self.let_in(with_password=secret, new_account=True)
        if not got_in:
            self.answered |= answered
        return got_in

    def fill_and_send(self, root):
        self.fill(root, self.full_name)
        # Some apps choose the account name themselves. We need it to log in later.
        for info, _ in self.fields(root):
            if not info["value"] or info["kind"] == "password":
                continue
            if ANY_NAME.search(info["name"]):
                self.names.append(info["value"])
        if not self.send(root, sign_up=True):
            self.clear_the_way()  # a message can cover the button
            self.send(root, sign_up=True)

    def in_setup(self) -> bool:
        if self.asks_for_our_code():
            return True
        url = urlsplit(self.page.url)
        # In some apps, the address of a page is after the `#`. Otherwise that is a place on it.
        page = url.fragment if url.fragment.startswith(("/", "!")) else ""
        return bool(SETUP.search(f"{self.page.title()} {url.path} {page}"))

    def this_form(self) -> tuple:
        """Return the same for a form that we already saw, also if the text around it changed."""
        fields = [info for info, _ in self.fields() if info["visible"] and not info["search"]]
        return self.page.url, *((info["kind"], info["name"]) for info in fields)

    def is_filled_in(self) -> bool:
        """Tell if there are text fields here, and each of them has something in it."""
        kinds = ("text", "email", "tel", "url", "number", "textarea")
        fields = [i for i, _ in self.fields() if i["visible"] and i["kind"] in kinds]
        return bool(fields) and not any(info["empty"] for info in fields)

    def finish_setup(self):
        """Go through the setup that some apps show after the first login."""
        sent = set()
        for _ in range(8):
            if not self.in_setup():
                return
            # A step can have no fields. But a form that comes back is no setup, such as the one for
            # a comment below a page about it.
            form = self.this_form()
            if form in sent and len(form) > 1:
                return
            sent.add(form)
            before = self.look(self.page), self.page.url
            root = self.form_with_password() if self.passwords() else self.page.locator("body")
            self.fill_and_send(root)
            if (self.look(self.page), self.page.url) == before:
                return

    def go_to_sign_up(self) -> bool:
        self.open("/")
        if self.is_sign_up() or self.starts_setup():
            return True
        found = self.find(SIGN_UP, avoid=OTHER_LOGIN)
        if found and self.click(found[1]) and any(i["visible"] for i, _ in self.fields()):
            return True
        if self.go_to_login():
            found = self.find(SIGN_UP, avoid=OTHER_LOGIN)
            if found and self.click(found[1]) and any(i["visible"] for i, _ in self.fields()):
                return True
        return any(self.open(path) and self.is_sign_up() for path in SIGNUP_PATHS)

    def starts_setup(self) -> bool:
        """Tell if this is a page of a setup with only a button that goes on, such as "Get started".

        Only for the page where the app itself sends every visitor. If we choose an address such as
        /setup, many apps show their normal page there.
        """
        if not self.in_setup() or self.find(LOG_IN) or LOG_IN.search(self.look(self.page)[1]):
            return False
        button = self.send_button(self.page.locator("body"), outside=True, clear=True)
        return bool(button) and not RESTORES.search(self.label(button))

    def is_sign_up(self) -> bool:
        if self.passwords() > 1 or self.asks_for_our_code():
            return True
        # The first page of a setup often only asks for a language, or to choose something first.
        # But an app can also have "setup" in its name, and then this is on its login page too.
        login = self.passwords() == 1 and self.find(LOG_IN, self.form_with_password())
        if self.in_setup() and (not login or login[0]["href"]):
            sends = [i["label"] for i, _ in self.controls() if i["submit"] and i["visible"]]
            if not self.count_fields():
                return any(not DANGER.search(label) for label in sends)
            kinds = {info["kind"] for info, _ in self.fields() if info["visible"]}
            return bool(sends) or "radio" in kinds
        words = self.look(self.page)[1]
        # A button outside the form can switch from logging in to signing up.
        button = self.find(SIGN_UP, self.form_with_password())
        return self.passwords() == 1 and bool(
            button and not button[0]["href"] and SIGN_UP.search(words)
        )

    # --- Using the app ------------------------------------------------------

    def use(self, seconds: int = 180) -> dict:
        """Click around, save the canary wherever we can, and look at what we made."""
        self.deadline = time.monotonic() + seconds
        self.open(self.home)
        self.finish_setup()
        self.open(self.home)
        self.clear_the_way()
        self.start = self.page.url
        seen = self.visit_pages([self.start, *self.open_menus()], create=True, limit=25)
        # Once more, because the lists now show what we made.
        again = self.visit_pages([self.start, *seen], create=False, limit=60)
        refused = self.uploads - self.accepted  # or never sent
        counts = {"uploads": self.accepted, "failed_uploads": self.failed_uploads + refused}
        counts["dropped_upload"] = self.dropped
        counts["pages_left"] = self.pages_left or self.more_pages
        counts["opened"] = [
            self.short(address) + " (sent something)" * (address in self.sent_at)
            for address in dict.fromkeys([*seen, *again])
        ]
        return {"ok": True, "pages": len(seen), "made": self.made, **counts}

    def clear_the_way(self):
        """Close welcome messages and finish or skip an introduction."""
        for _ in range(6):
            # An icon can also close something for everyone, such as a poll.
            found = self.find(GO_AWAY, avoid=NOT_AWAY, icons=False)
            if not found or not self.click(found[1]):
                return

    def close_tour(self):
        """Close a dialog with only something to read, such as an introduction to this page.

        Everything below only looks in an open dialog, so the page itself would stay unused. Only
        a button in the dialog counts, because "Close" on the page can be for what it shows. Some
        apps show a whole page in a dialog, so one with something to add or to fill in stays open.
        """
        dialogs = self.page.locator("[role=dialog]:visible, dialog[open]")
        if not dialogs.count():
            return
        if any(info["visible"] or info["kind"] == "file" for info, _ in self.fields(dialogs.last)):
            return
        if any(adds_something(info) for info, _ in self.controls(dialogs.last)):
            return
        if found := self.find(GO_AWAY, dialogs.last, avoid=NOT_AWAY, icons=False):
            self.click(found[1])

    def open_menus(self) -> list[str]:
        """Return the links to the main parts that are only in the page after we open a menu.

        The ones about settings and the account are for later, with the links in small menus.
        """
        start, before, main, places = self.page.url, self.links(), {}, {}
        for info, _ in self.controls():
            if opens_menu(info):
                places.setdefault(info.get("place"), info)  # not the menu of every line in a list
        # The one that says "menu" goes first, because there can be a lot of others.
        openers = sorted(places.values(), key=lambda i: not MAIN_MENU.search(name_of(i)))
        for info in openers[:8]:
            button = self.same_button(info, self.controls())
            if not button or not self.time_left():
                continue
            if not self.click(button):
                # Often a welcome message is on top of the whole page, and not all of those close.
                with suppress(Exception):
                    button.evaluate("e => e.click()")
                    self.settle()
            links = self.links()
            if set(before) - set(links) and self.page.url == start:
                self.click(button)  # it was open already
                continue
            names = {i["href"]: name_of(i) for i, _ in self.controls() if i["href"]}
            for link in links:
                if link not in before:
                    words = f"{names.get(link, '')} {unquote(link.removeprefix(self.base))}"
                    main.setdefault(link, not MENU.search(words))
            if self.page.url != start:
                self.open(start)
            else:
                with suppress(Exception):
                    self.page.keyboard.press("Escape")  # this menu can cover the next one
        self.menu_links = [*self.menu_links, *(link for link in main if not main[link])]
        return [link for link in main if main[link]]

    def visit_pages(self, queue: list[str], create: bool, limit: int, skip=()) -> list[str]:
        seen, alike, opened = [], Counter(), Counter()

        def turn(link: str) -> tuple:
            # Pages with the canary first: those are ours, so they matter most. Then one of each
            # kind. After that they take turns, because there can be a lot of one kind: a list in
            # many ways, or a page for each tag.
            before = opened[page_of(link, names=False)]
            return self.canary not in unquote(link), before or alike[shape(link)] // 4, before

        left = dict.fromkeys(queue)  # every address once, in the order that we found them
        while left and len(seen) < limit and self.time_left():
            address = min(left, key=turn)
            del left[address]
            # A calendar or a long list has endless pages that are all alike.
            kind = page_of(address)
            if opened[kind] >= 4:
                left = {link: None for link in left if opened[page_of(link)] < 4}
                continue
            # Later, we still have to open everything once more to see what we made.
            if create and alike[shape(address)] >= 4 and self.deadline - time.monotonic() < 90:
                continue
            seen.append(address)
            alike[shape(address)] += not opened[kind]  # only other pages, and not this one again
            opened.update({kind, page_of(address, names=False)})
            if self.is_file(address):
                self.fetch(address)
                continue
            if not self.open(address):
                continue
            links = self.links()
            if create:
                before = self.made, self.accepted
                self.create_things(address)
                if before != (self.made, self.accepted):
                    self.sent_at |= {address}
                # Some links are only there while there is nothing yet, and others only after that.
                links += self.links()
            links += self.menu_links
            left |= {link: None for link in links if link not in seen and link not in skip}
        if left and not self.time_left():
            self.pages_left = True
        self.more_pages = any(not opened[page_of(link)] for link in left)
        return seen

    def links(self) -> list[str]:
        """Return the links on this page that stay in the app and are harmless to open."""
        links = {}
        for info, _ in self.controls():
            href = info["href"]
            if not href or not self.is_ours(href):
                continue
            if "#" in href and "#/" not in href and "#!" not in href:
                href = href.partition("#")[0]
            path = unquote(href.removeprefix(self.base))
            words = f"{name_of(info)} {path}"
            if not (is_dangerous(info) or UNSAFE.search(path) or LOG_OUT.search(words)):
                # Links named after the canary lead to what we made.
                links[href] = self.canary in words
        return sorted(links, key=lambda link: not links[link])

    def is_file(self, address: str) -> bool:
        name = urlsplit(address).path.rpartition("/")[2]
        suffix = name.rpartition(".")[2].lower() if "." in name else ""
        return bool(suffix) and suffix not in ("html", "htm", "php", "aspx", "jsp", "cgi", "pl")

    def fetch(self, address: str):
        """Open a file the way a page would, so it doesn't become a download."""
        # On another port, the page may not read the answer, but the proxy still sees everything.
        other = not address.startswith(self.base + "/")
        options = {"credentials": "include", "mode": "no-cors"} if other else {}
        with suppress(Exception):
            self.page.evaluate(
                "([url, options]) => fetch(url, options).then(r => r.arrayBuffer()).then(() => 1)",
                [address, options],
            )

    def create_things(self, address: str):
        """Fill in the forms on this page, and the ones behind buttons such as "New note"."""
        accepted, self.texts_before_file, self.file_keys = self.accepted, self.texts_taken, set()
        self.close_tour()
        self.use_forms(address)
        self.use_loose_files(address)
        self.use_loose_texts(address)
        self.use_loose_fields(address)
        kind = page_of(address)
        buttons = [info for info, _ in self.controls() if adds_something(info)]
        self.add_places |= {(None, kind), *((self.place(info), kind) for info in buttons)}
        # Another page can have another button with the same words. It comes after the one in the
        # menu that is on every page, so take that one last.
        for info in sorted(buttons, key=self.is_everywhere):
            name, place = name_of(info), self.place(info)
            if ("page", name.lower(), kind) in self.tried or self.made > 12 or not self.time_left():
                continue
            pressed = Counter(key[1] for key in self.tried if key[0] == "button")
            if pressed[place] >= (1 if self.is_everywhere(info) else 4):
                continue
            # Each button once, but only a few of them again, whatever their words are.
            again = sum(count - 1 for other, count in pressed.items() if other[1] == place[1])
            if pressed[place] and again >= 8:
                continue
            self.tried |= {("page", name.lower(), kind), ("button", place, kind)}
            if self.press_add(info):
                # Making something can take a while without any request, and leaving stops it.
                self.wait_for_content(self.page)
                if items := self.menu_items():
                    self.use_menu(address, info, items)
                else:
                    self.use_forms(self.page.url, opened_by=name, page=kind)
            self.old_labels = set()
            if self.page.url != address or self.page.locator("[role=dialog]").count():
                self.open(address)
                self.wait_for_content(self.page)
        # Some apps only take a file if there is something that it can belong to.
        if self.accepted == accepted and self.texts_taken > self.texts_before_file:
            if self.time_left() and any(info["kind"] == "file" for info, _ in self.fields()):
                self.tried -= self.file_keys
                self.try_files_again()
                self.use_forms(address, only_files=True)
                self.use_loose_files(address)

    def place(self, info: dict) -> tuple:
        """Return the same for a button that is on more than one page."""
        return name_of(info).lower(), info.get("place", ""), info["href"] and page_of(info["href"])

    def is_everywhere(self, info: dict) -> bool:
        """Tell if this button is on every page that we saw, such as in a menu."""
        pages = {kind for _, kind in self.add_places}
        place = self.place(info)
        return len(pages) > 1 and pages == {kind for p, kind in self.add_places if p == place}

    def same_button(self, info: dict, controls: list):
        same = (c for i, c in controls if i["visible"] and self.place(i) == self.place(info))
        return next(same, None)

    def press_add(self, info: dict) -> bool:
        """Press this button. The page may have changed since we read it, so look it up again."""
        controls = self.controls()
        button = self.same_button(info, controls)
        if button is None and info["label"]:
            found = self.find(re.compile(rf"^\W*{re.escape(info['label'])}\W*", re.I))
            button = found and found[1]
        self.old_labels = {i["label"] for i, _ in controls if i["visible"]}
        self.old_fields = self.count_fields()
        return button is not None and self.click(button)

    old_fields = 0  # that we could fill in before we pressed a button

    def count_fields(self) -> int:
        return sum(info["visible"] and not info["search"] for info, _ in self.fields())

    def menu_items(self) -> list[dict]:
        """Return the buttons to add something in the small menu that we just opened, if it is one.

        Its links are for later, like all other links.
        """
        dialogs = self.page.locator("[role=dialog]:visible, dialog[open]")
        if dialogs.count() or self.count_fields() > self.old_fields:
            return []
        new = [i for i, _ in self.controls() if i["visible"] and i["label"] not in self.old_labels]
        if new:
            self.menu_links = list(dict.fromkeys([*self.menu_links, *self.links()]))
        here = self.page.url.partition("#")[0]
        # The menu itself can have new words now too: those of what is in it.
        items = [i for i in new if adds_something(i) and not i["menu"]]
        return [i for i in items if (i["href"] or here).partition("#")[0] == here]

    def use_menu(self, address: str, opener: dict, items: list[dict]):
        for number, item in enumerate(items[:3]):
            if self.made > 12 or not self.time_left():
                return
            if number and not (self.open(address) and self.press_add(opener)):
                return
            if self.press_add(item):
                self.use_forms(self.page.url, opened_by=name_of(item))

    def use_loose_files(self, address: str):
        """Use a file field that is not in a form. Those often upload as soon as you choose."""
        if self.page.locator("form").count() or ("files", page_of(address)) in self.tried:
            return
        if any(info["kind"] == "file" for info, _ in self.fields()):
            self.tried.add(("files", page_of(address)))
            self.file_keys |= {("files", page_of(address))}
            self.files_on = address
            for picture in (False, True):
                files = [info for info, _ in self.fields() if info["kind"] == "file"]
                if any(self.wants_file(info, picture) for info in files):
                    self.set_files(self.page.locator("body"), picture)
                    self.open(address)

    def use_loose_texts(self, address: str):
        """Use the big text fields that are not in a form, such as the one for a new note.

        Each of them once: it can also be a chat or a comment, and that is on more than one page.
        """
        if self.page.locator("[role=dialog]:visible, dialog[open]").count():
            return
        for info, field in self.fields():
            big = info["kind"] in ("textarea", "editor") and info["form"] is None
            key = "text", info["name"] or page_of(address)
            if not (big and info["visible"] and info["empty"]) or info["search"]:
                continue
            if key in self.tried or self.made > 12 or not self.time_left():
                continue
            self.tried.add(key)
            self.wrote, before = False, self.page.url
            with suppress(Exception):
                if info["kind"] == "editor":
                    field.click()
                    self.page.keyboard.type(self.canary)
                else:
                    field.fill(self.canary, timeout=1000)
            self.page.wait_for_timeout(300)  # the button can be off until there is a text
            if near := self.with_button(field):
                self.fill(near, self.canary, loose=True)  # such as a title
                self.click(self.send_button(near, outside=True, clear=True), sends=True)
            else:
                self.page.wait_for_timeout(1500)  # some save by themselves after a moment
            self.made += self.wrote or self.page.url != before
            self.open(address)

    def with_button(self, field):
        """Return the smallest part of the page with this field and a button to save it."""
        if places := self.out_of_part(field):
            around = [self.page.locator("*").nth(place) for place in places["near"]]
        else:
            up = "xpath=ancestor::*[not(self::body or self::main)]"
            around = [field.locator(f"{up}[{step}]") for step in range(1, 7)]
        for near in around:
            if not near.count():
                return None
            if self.send_button(near, outside=True, clear=True):
                return near
        return None

    def use_loose_fields(self, address: str):
        """Use text fields that are not in a form. In many lists, JavaScript waits for Enter."""
        names = tuple(sorted(info["name"] for info, _ in self.fields() if is_loose(info)))
        dialogs = self.page.locator("[role=dialog]:visible, dialog[open]")
        if not names or dialogs.count() or ("fields", names) in self.tried or not self.time_left():
            return
        self.tried.add(("fields", names))
        self.wrote, before = False, self.page.url
        if self.fill(self.page.locator("body"), self.canary, loose=True) and self.last_field:
            # Other buttons on the page have nothing to do with this field.
            near = self.around(self.last_field[1])
            button = self.send_button(near, outside=True, clear=True)
            if not button and not self.press_enter():
                button = self.send_button(near, outside=True)
            if button:
                self.click(button, sends=True)
            self.made += self.wrote or self.page.url != before
        self.open(address)

    file_keys = frozenset()  # what is in `tried` for the fields for a file on this page

    def use_forms(
        self, address: str, opened_by: str = "", page: str = "", only_files: bool = False
    ):
        self.files_on = address
        dialogs = self.page.locator("[role=dialog]:visible, dialog[open]")
        roots = [dialogs.last] if dialogs.count() else []
        forms = self.page.locator("form")
        roots += [forms.nth(index) for index in range(min(forms.count(), 6))]
        if opened_by and not roots:
            roots = [self.page.locator("body")]
        for root in roots:
            fields = self.fields(root)
            usable = [i for i, _ in fields if i["visible"] and not i["search"]]
            files = [i for i, _ in fields if i["kind"] == "file"]
            kinds = {i["kind"] for i in usable}
            if "password" in kinds or not (files or kinds & {"text", "textarea", "editor"}):
                continue
            key = (tuple(sorted(i["name"] for i in usable + files)), opened_by, page)
            if key in self.tried or not self.time_left() or (only_files and not files):
                continue
            self.tried.add(key)
            if files and not opened_by:
                self.file_keys |= {key}
            for picture in (False, True) if files else (False,):
                wanted = any(self.wants_file(info, picture) for info in files)
                if not wanted and (picture or not kinds & {"text", "textarea", "editor"}):
                    break
                if picture and not self.open(address):
                    break
                self.wrote, before, self.statuses = False, self.page.url, ()
                self.set_files(root, picture)
                if (self.fill(root, self.canary) or files) and self.send(root):
                    if self.was_refused(before) and self.choose(root):
                        self.send(root)
                    # Without a button that we may press, or with a field that is wrong, the page
                    # stays as it is and nothing was sent.
                    self.made += self.wrote or self.page.url != before
            # Editors often save by themselves after a moment.
            if "editor" in kinds:
                self.page.wait_for_timeout(1500)
            # Another form with an empty field for files looks the same as one with our file.
            if self.saw_file or self.set_aside:
                self.start_files()
            if self.page.url != address and not opened_by:
                self.open(address)

    # --- Files --------------------------------------------------------------

    def canary_file(self, picture: bool) -> dict:
        kind = "png" if picture else "txt"
        # Not through a proxy, because Docker can put one in here from the settings of the user.
        address = f"{self.base}/__unlatched__/canary.{kind}"
        with build_opener(ProxyHandler({})).open(address, timeout=10) as response:
            content = response.read()
        mime = "image/png" if picture else "text/plain"
        return {"name": f"{self.canary}.{kind}", "mimeType": mime, "buffer": content}

    def start_files(self):
        """Whatever the page sends from now on has nothing to do with the files from before."""
        self.chosen = self.set_aside = 0
        self.saw_file = False
        self.chosen_for = ()

    files_on = ""  # the page where we choose files now
    picked = None  # if we chose a file in the last window that asked for one
    chosen_for = ()  # the fields that got a file now, each with which file
    sends_to = {}  # for each field: the address that its file went to
    no_files_at = frozenset()  # each address that refused a file, with which file
    tried_again = frozenset()  # the ones that got our files once more, after we made something

    def file_field(self, info: dict) -> tuple:
        """Return the same for a field for files that we already saw.

        A field with the same name on another page can send its file to another address. But if none
        of our files fits, it is enough to try that once in the whole app.
        """
        name = re.sub(r"\S*\d\S*", "", info.get("name", ""))  # some pages make up a new one
        place = (page_of(self.files_on), info.get("index")) if fitting(info["accept"]) else ()
        return name, info["accept"], *place

    def is_refused(self, info: dict) -> bool:
        """Tell if the address that gets the files of this field already refused all of ours."""
        to = self.sends_to.get(self.file_field(info))
        return {(to, picture) for picture in files_for(info["accept"])} <= self.no_files_at

    def wants_file(self, info: dict, picture: bool) -> bool:
        """Tell if this field still needs a file. With `picture`, if it needs a second one."""
        return len(files_for(info["accept"])) > picture and not self.is_refused(info)

    def try_files_again(self):
        """Forget which addresses refused the files of this page, but only once for each."""
        files = [info for info, _ in self.fields() if info["kind"] == "file"]
        again = {self.sends_to.get(self.file_field(info)) for info in files}
        self.no_files_at = {
            pair for pair in self.no_files_at if pair[0] not in again - self.tried_again
        }
        self.tried_again |= again

    def remember_refusal(self, address: str, status: int):
        for field, picture in self.chosen_for:
            self.sends_to = {**self.sends_to, field: address}
            # The other errors are from an app that is too busy to look at it.
            if status >= 400 and status not in (429, 502, 503):
                self.no_files_at |= {(address, picture)}

    def set_files(self, root, picture: bool):
        self.start_files()
        for info, field in self.fields(root):
            if info["kind"] == "file" and not self.is_refused(info):
                file = files_for(info["accept"])[-1 if picture else 0]
                self.chosen_for += ((self.file_field(info), file),)
                if self.upload(field.set_input_files, file):
                    self.settle()

    def choose_files(self, chooser):
        """Answer the window that a button such as "Upload" opens."""
        info = {"accept": "", "name": ""}
        for name in info:
            with suppress(Exception):
                info[name] = chooser.element.get_attribute(name) or ""
        field, self.picked = self.file_field(info), False
        for picture in files_for(info["accept"]):
            if (self.sends_to.get(field), picture) not in self.no_files_at:
                self.chosen_for = ((field, picture),)
                self.picked = self.upload(chooser.set_files, picture)
                break

    def upload(self, choose, picture: bool) -> bool:
        """Choose our file. Count what fails, because without any upload a leak can stay hidden."""
        self.texts_before_file = self.texts_taken
        self.chosen += 1  # before we choose it, because many pages send it right away
        self.uploads += 1
        try:
            file = self.canary_file(picture)
            self.file = file.get("buffer", b"")
            choose(file)
        except Exception:
            self.chosen = max(self.chosen - 1, 0)
            self.uploads -= 1
            self.failed_uploads += 1
            return False
        return True

    def has_file(self, body: bytes) -> bool:
        """Tell if this is our file, or has it in it, as it is or as base64."""
        encoded = base64.b64encode(self.file)
        if body == self.file or encoded in body or quote(encoded, safe="").encode() in body:
            return True
        # The text file has only our text in it, and we type that everywhere.
        return self.file in body and self.file != self.canary.encode()

    def has_our_text(self, body: bytes) -> bool:
        """Tell if our text is in here, but not only as the name of our file.

        Some pages read a text file and send what is in it. But we also type that text everywhere.
        """
        return bool(re.search(rb"%s(?!\.(txt|png)\b)" % re.escape(self.canary.encode()), body))

    def forget_files(self):
        """Count the files that we just chose as nothing: no upload that worked, and no failure.

        Set them aside, because the page can still send them after our text.
        """
        self.uploads -= self.chosen
        self.set_aside += self.chosen
        self.chosen = 0

    def sends_file(self, request) -> bool:
        """Tell if our file is in this request, and not only its name."""
        body = request.post_data_buffer
        if body is not None:
            return self.has_file(body)
        # Playwright shows no body if there is a file in it, and then there is a type.
        kind = request.headers.get("content-type", "")
        return bool(kind) and not re.search(r"json|urlencoded", kind)

    # --- Getting out --------------------------------------------------------

    def find_log_out(self, page=None, nameless=False, sure=False):
        """Find the button to log out. It is usually in a menu behind a name or a picture.

        `nameless`: also try buttons that don't say what they do. `sure`: it has to prove that
        someone is in.
        """
        page, pattern = page or self.page, SURE_LOG_OUT if sure else LOG_OUT
        if found := self.find(pattern, page):
            return found
        names = "|".join(map(re.escape, filter(None, [self.user, self.email, *self.known_as()])))
        own_name = re.compile(rf"(?<![\w-])({names})(?![\w-])", re.I)
        # Icons that seem to do something else come last.
        for info, control in sorted(self.controls(page), key=lambda found: says_other(found[0])):
            label = info["label"]
            opens_menu = info["menu"] or MENU.search(label) or own_name.search(label)
            opens_menu = opens_menu or (icon_says(MENU, info) and not icon_says(ICON_ADD, info))
            # A plain <button> with only a picture counts as a submit button, also without a form.
            opens_menu = opens_menu or (nameless and not label)
            # What only opens a menu deletes nothing yet.
            danger = DANGER.search(label if info["menu"] else name_of(info))
            if info["visible"] and opens_menu and not danger:
                if self.time_left() and self.click(control):
                    if found := self.find(pattern, page):
                        return found
                    page.keyboard.press("Escape")  # this menu can cover the next one
        return None

    def leave(self) -> dict:
        self.deadline = time.monotonic() + 60
        start, still_in = getattr(self, "start", "/"), True
        self.open(start)
        self.clear_the_way()
        self.asked_out = False
        found = self.find_log_out(nameless=True)
        if found:
            self.click(found[1])
            confirm = self.find(LOG_OUT, self.page.locator("[role=dialog], dialog[open]"))
            if confirm:
                self.click(confirm[1])
            still_in = self.logged_in()
        if still_in is not False and not self.asked_out:
            # A click can miss, or the button is in a menu that we can't open. Then use its link.
            if found:
                self.open(start)
            links = [info["href"] for info, _ in self.find_all(LOG_OUT, visible=False)]
            if link := next(filter(None, links), None):
                self.open(link)
                still_in = self.logged_in()
            elif not found:
                return {"ok": False, "why": "found no logout button"}
        if still_in is None:
            why = "the app gave no normal page after the logout button"
        elif still_in and not self.asked_out:
            why = "we could not log out"
        elif still_in:
            why = "the app still showed private pages after the logout button"
        else:
            return {"ok": True}
        return {"ok": False, "why": why}

    # --- An app without a login ---------------------------------------------

    def in_doubt(self) -> bool:
        """Tell if there can be a login that we did not find."""
        return bool(
            (self.saw_login or self.was_closed or self.got_error or self.unclear)
            or (self.tried_sign_up or self.saw_captcha or self.setup_code or self.given_logins)
            # The login can be in the part that did not load.
            or (self.https_port or self.missing or self.not_loaded or self.not_reached)
        )

    def watch(self):
        """Look for our text on this page, and for everything that has to do with a login."""
        if not self.watching:
            return
        if self.canary and self.canary not in unquote(self.page.url):
            if self.canary in " ".join(self.lines()):
                self.seen_at = self.seen_at or self.here()
        # Also what is in a closed menu.
        signs = "|".join(p.pattern for p in (LOG_IN, SIGN_UP, LOG_OUT, ACCOUNT))
        self.saw_login |= bool(self.find(re.compile(signs, re.I), visible=False))
        others = self.find_all(OTHER_LOGIN, visible=False)
        self.saw_login |= any(is_other_login(info) for info, _ in others)
        fields = [info for info, _ in self.fields()]
        for info in fields:
            if info["kind"] == "password":
                if self.can_be_login(info, fields):
                    self.saw_login = True
                elif not (CODE.search(info["name"]) or API_KEY.search(info["name"])):
                    self.password_page = self.password_page or self.here()
        framed = [info for frame in self.own_frames() for info, _ in self.fields(frame)]
        in_frame = any(info["kind"] == "password" for info in framed)
        self.saw_login |= in_frame or self.has_login_step() or self.has_captcha()

    def can_be_login(self, info: dict, fields: list[dict]) -> bool:
        """Tell if this field for a password can be a login, and not only a setting."""
        nothing = ("password", "hidden", "submit", "button", "reset", "image")
        others = [other for other in fields if other["kind"] not in nothing]
        if info["form"] is not None:
            others = [other for other in others if other["form"] == info["form"]]
        # An example such as http://user:pass@host doesn't make it a field for a user.
        names = [re.sub(r"\S+://\S+", " ", other["name"]) for other in others]
        if any(other["kind"] == "email" for other in others) or any(map(LOGIN_FIELD.search, names)):
            return True
        return len(others) < 3 and not NEW_PASSWORD.search(info["name"])

    def visit(self) -> dict:
        """See what someone else gets who opens this app, if we found no login.

        Only we know our text. So if another visitor sees it, everyone can see what we saved. But if
        one of us came across a login, or was sent away somewhere, that says nothing about the app.
        """
        guest = self.someone_else()
        guest.watching, guest.deadline = True, time.monotonic() + 60
        guest.open("/")
        guest.clear_the_way()
        guest.visit_pages([guest.page.url, *guest.open_menus()], create=False, limit=20)
        guest.context.close()
        answer = {"ok": True, "open": False, "page": "", "password_page": ""}
        if guest.seen_at and not self.in_doubt() and not guest.in_doubt():
            password_page = guest.password_page or self.password_page
            answer |= {"open": True, "page": guest.seen_at, "password_page": password_page}
        return answer

    # --- Someone without an account -----------------------------------------

    def someone_else(self):
        """Return a new visitor, who has none of our cookies and doesn't know our password."""
        other = Visitor(self.browser, self.config)
        name = f"guest{secrets.token_hex(3)}"
        other.user, other.email, other.full_name = name, f"{name}@example.com", f"{name} test"
        # With our password, it could end up in our account and look like someone new.
        other.password = f"Unlatched-{secrets.token_hex(6)}-8"
        other.taken = {self.user, self.email, self.full_name, *self.names}
        other.endless, other.contacted = self.endless, self.contacted
        other.told, other.works, other.broken = self.told, self.works, self.broken
        other.https, other.not_loaded = self.https, self.not_loaded
        other.not_reached = self.not_reached
        other.other_login, other.login_in_frame = self.other_login, self.login_in_frame
        other.deadline = time.monotonic() + 90
        return other

    def pause(self) -> dict:
        """Leave the app, but stay logged in.

        An open page can keep asking for news. While someone else looks around, that would look as
        if they did it, with our login.
        """
        self.page.goto("about:blank")
        return {"ok": True}

    def second_account(self) -> dict:
        """Sign up as someone else and look around, while the first account is still logged in.

        Making the first account is how many apps are set up, but if the next visitor can make one
        too, then anyone can.
        """
        answer = {"ok": True, "sign_up": "", "no_sign_up": ""}
        guest = self.someone_else()
        if guest.create_account():
            answer["sign_up"] = "a second visitor could create an account"
            guest.look_around()
        elif guest.sign_up_page:
            # An app that fails did not refuse anything, and "can't tell" is not a "no".
            answer["no_sign_up"] = why_failed(guest) if guest.app_failed else REFUSED
            if guest.saw_captcha:
                answer["no_sign_up"] = f"not tested: {CAPTCHA}"
            elif guest.unclear:
                answer["no_sign_up"] = f"not tested: {UNCLEAR} it made a second account"
        else:
            answer["no_sign_up"] = "found no sign-up page"
        answer["sign_up_page"] = guest.sign_up_page or "/"
        guest.context.close()
        return answer

    def look_around(self):
        """See what a new account comes across by itself. This only opens pages."""
        self.deadline = time.monotonic() + 60
        self.open(self.home)
        self.finish_setup()  # some apps show nothing until this is done
        self.open(self.home)
        self.clear_the_way()
        # The same parts as the first account, or what the app shares there looks like a leak.
        self.visit_pages([self.page.url, *self.open_menus()], create=False, limit=20)

    def stranger(self) -> dict:
        """Try to get in with a login that many apps start with."""
        answer = {"ok": True, "login": "", "no_login": "", "tried": 0}
        guest, unclear = self.someone_else(), ""
        if not guest.go_to_login():
            answer["no_login"] = "not tested: found no login page"
        else:
            for user, password in self.common_logins:
                if not guest.time_left():
                    break
                guest.app_failed = guest.unclear = False
                if guest.log_in(user, password):
                    answer["tried"] += 1
                    answer["login"] = f"{user} / {password}"
                    break
                if guest.unclear:
                    unclear = unclear or f"not tested: {UNCLEAR} {user} / {password} works"
                else:
                    answer["tried"] += guest.judged and not guest.app_failed
            if unclear and not answer["login"]:
                answer["no_login"] = unclear
            elif not answer["tried"]:
                answer["no_login"] = "not tested: it took too long"
                if guest.app_failed:
                    answer["no_login"] = why_failed(guest)
                elif guest.time_left():
                    answer["no_login"] = f"not tested: {UNCLEAR} a well-known login works"
        answer["login_page"] = guest.login_page or "/"
        guest.context.close()

        if answer["login"]:
            # Some apps accept every login, or make an account for every new name. Then this login
            # is nothing special, and the problem is that anyone can make one up.
            guest = self.someone_else()
            made_up = guest.user, guest.password
            got_in = guest.log_in(*made_up)
            if not got_in and (guest.app_failed or guest.unclear):
                got_in = guest.log_in(*made_up)
            if got_in:
                answer["login"] = ""
                answer["no_login"] = "every name and password works"
                answer["sign_up"] = "a made-up name and password got in"
                answer["no_sign_up"] = ""
                answer["sign_up_page"] = answer["login_page"]
            guest.context.close()
        return answer


def main(more=lambda visitor: {}):  # driver.py has more commands
    from playwright.sync_api import sync_playwright  # only exists inside the browser container

    config = json.loads(sys.stdin.readline())
    forward_all(config["address"], config["places"], (config["proxy"], config["proxy_port"]))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=ARGUMENTS)
        visitor = Visitor(browser, config)
        visitor.noting = True
        commands = {
            "first look": visitor.first_look,
            "start over": visitor.start_over,
            "before": visitor.before,
            "enter": visitor.enter,
            "before again": visitor.before_again,
            "use": visitor.use,
            "visit": visitor.visit,
            "pause": visitor.pause,
            "second": visitor.second_account,
            "leave": visitor.leave,
            "stranger": visitor.stranger,
            **more(visitor),
        }
        print(json.dumps({"ok": True}), flush=True)
        for line in sys.stdin:
            values = json.loads(line)
            try:
                answer = commands[values.pop("do")](**values)
            except Exception as error:
                why = f"the automatic browser failed: {str(error)[:2000]}"
                answer = {"ok": False, "why": why, "broken": True}
            answer["contacted"] = sorted(visitor.contacted)
            answer["asked"] = sorted(visitor.asked)
            answer["not_loaded"] = sorted(visitor.not_loaded)
            answer["not_reached"] = sorted(visitor.not_reached)
            answer["names"] = visitor.known_as()
            print(json.dumps(answer), flush=True)


if __name__ == "__main__":
    main()
