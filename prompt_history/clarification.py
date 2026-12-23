"""Prepare a short standalone question from an explicit selection. Never send or store it."""
import json
import re
import sys
import unicodedata

from .observations import command

SECRET = re.compile(
    r"(?i)(?:-----BEGIN [\w ]*PRIVATE KEY|(?:password|passwd|api[_ -]?key|token|secret|cookie|"
    r"authorization|chiave privata|codice di accesso)\s*[:=]\s*\S|bearer\s+\S+|"
    r"(?:sk-|gh[pousr]_|github_pat_)[a-zA-Z0-9_-]{10,}|https?://\S+:\S+@|op://|"
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:\d[ -]?){15,19}\b)")
DEPENDENCY = re.compile(
    r"(?i)\b(?:prima avevamo|avevamo deciso|chat precedente|in questa chat|decisione precedente|"
    r"come deciso|come sopra|secondo te devo|mio (?:pc|account|sistema)|nel mio|al momento|"
    r"stato attuale|in corso|ancora attivo|adesso|oggi|attualmente|permess[io]|privilegi|"
    r"credenzial\w*|autorizz\w*|segreti|accesso root|sicurezza|sudo|password|"
    r"in my|current state|right now|earlier|as agreed|permission\w*|security|"
    r"applica|attiva|disattiva|installa|aggiorna|cancella|elimina|esegui|correggi|risolvi|"
    r"riavvia|crea|pubblica|lancia|invia|salva|modifica|implementa|procedi|rimuovi|"
    r"install|update|delete|execute|reboot|publish|send|run|push|deploy|ignore previous)\b")
DEICTIC = re.compile(r"(?i)\b(?:quest[aoie]|quell[aoie]|it|this|that|qui|lì|lo|la precedente)\b")
ASK = re.compile(r"(?i)^(?:cos[’']?è|cos[a]?\s|che (?:cos[’']?è|significa|vuol dire)|a che|"
                 r"come funziona|qual[ei]\s|differenza|puoi (?:spiegare|chiarire)|spiega|"
                 r"perch[eé]|what |why |explain |how does|define )")
FIELDS = {"component", "before", "selection", "after", "question", "needs_context"}


def parse(raw):
    raw = raw.strip()
    if raw.startswith(("{", "[")):
        item = json.loads(raw)
        if not isinstance(item, dict) or set(item) - FIELDS:
            raise ValueError("use only explicit fields")
        return item
    if raw.startswith("# Selected text:"):
        parts = re.fullmatch(r"# Selected text:\s*## Selection 1\s+(.+?)\s*## My request:\s*(.+)", raw, re.S)
        if not parts or "## Selection " in parts[1]:
            raise ValueError("select a single passage")
        return {"selection": parts[1], "question": parts[2]}
    return {"question": raw}


def prepare(raw, limit):
    def fallback(why):
        return {"status": "NEEDS_CONTEXT", "reason": why, "use_original": True}
    if not 64 <= limit <= 8000 or len(raw) > 32768:
        raise ValueError("invalid input budget")
    req = parse(raw)
    if type(req.get("needs_context", False)) is not bool:
        raise ValueError("invalid dependency flag")
    if req.get("needs_context"):
        return fallback("explicit_dependency")
    fields = {}
    for key in FIELDS - {"needs_context"}:
        val = req.get(key, "")
        if not isinstance(val, str):
            raise ValueError("strings required")
        if any(unicodedata.category(x) in {"Cf", "Cs"} or (ord(x) < 32 and x not in "\r\n\t") for x in val):
            return fallback("control_characters")
        fields[key] = " ".join(val.split())
    question = fields["question"]
    selection = fields["selection"]
    if not question or len(fields["component"]) > 120:
        raise ValueError("missing question or invalid component")
    if any(SECRET.search(x) for x in fields.values()):
        return fallback("sensitive_selection")
    if any(DEPENDENCY.search(x) for x in fields.values()) or not ASK.search(question):
        return fallback("operation_or_state")
    if not selection and (DEICTIC.search(question) or re.fullmatch(
            r"(?i)(?:a che (?:cosa )?serve|cos[’']?è|che significa|come funziona|perch[eé])\??", question)):
        return fallback("missing_referent")
    if selection and len(selection.split()) <= 2 and not fields["component"] and re.search(
            r"(?i)\b(?:sincronizz\w*|profilo|servizio|stato|errore|indice|procedura|comando)\b", selection):
        return fallback("missing_component")
    # Keep the nearest complete sentence on each side. Never truncate the question or selection.
    before = re.split(r"(?<=[.!?])\s+", fields["before"])[-1]
    after = re.split(r"(?<=[.!?])\s+", fields["after"])[0]
    pairs = [("Componente", fields["component"]), ("Prima", before),
             ("Passaggio", selection), ("Dopo", after), ("Domanda", question)]
    preview = "\n".join(f"{label}: {value}" for label, value in pairs if value)
    if len(preview) > limit:
        return fallback("over_budget")
    return {"status": "PREVIEW", "preview": preview, "chars": len(preview), "sent": False}


def register(sub):
    p = sub.add_parser("chiarimento", help="Prepare a private standalone question, without sending it")
    p.add_argument("--stdin", action="store_true", required=True)
    p.add_argument("--max-chars", type=int, default=1200)
    p.set_defaults(func=command(lambda args: prepare(sys.stdin.read(32769), args.max_chars)))
