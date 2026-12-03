"""Deterministic, private-data-free retrieval benchmark for Prompt History."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import resource
import sqlite3
import statistics
from time import perf_counter
from uuid import UUID

from prompt_history.embeddings import LocalEmbedder
from prompt_history.search import Filters, _has_index, refresh, search
from prompt_history.store import init_db, upsert_prompt

# One message per fictional conversation. The labels identify the answer to
# each task. Neighbouring distractors share topics and often vocabulary.
DOCUMENTS = {
    'restore': 'Per recuperare i documenti perduti, monta la copia cifrata e ripristina la versione precedente dei file.',
    'rotation': 'Il timer mantiene sette copie incrementali. La rotazione cancella gli archivi scaduti e libera spazio.',
    'ssd': 'El Samsung T7 se desmontó durante la copia; revisa SMART y el cable USB antes de volver a montar el disco.',
    'calendar': 'Il calendario prenota uno spazio comune per gli incontri e invia un promemoria ai partecipanti.',
    'git-undo': 'Use git revert to create an inverse commit on the shared branch. Preserve history and existing commits.',
    'git-branch': 'Il worktree isola un ramo locale per modifiche concorrenti. Pubblica il ramo solo a test superati.',
    'git-backup': 'Il mirror Git conserva le referenze remote per recupero. Il backup include tag, branch e oggetti.',
    'fts': 'L’indice FTS5 SQLite usa tokenizzazione unicode61 e BM25 per ordinare corrispondenze lessicali.',
    'sqlite-wal': 'Correggi SQLITE_BUSY separando le transazioni di lettura dal writer e impostando il busy timeout.',
    'sqlite-maint': 'VACUUM compatta il database e recupera le pagine libere. Verifica spazio e integrità prima di eseguirlo.',
    'dashboard': 'The dashboard charts show daily message volume and a rolling seven-day average for each source.',
    'search': 'La ricerca semantica usa un modello multilingue on-device per trovare messaggi con concetti affini.',
    'import': 'Il checkpoint legge solo nuove righe JSONL e riparte dall’ultimo offset verificato.',
    'duplicate': 'Unisci le copie che condividono l’identificatore canonico del prompt, conservando la provenienza.',
    'alerts': 'Più avvisi ripetuti vengono raggruppati in un solo evento finché il controllo torna verde.',
    'notification': 'Disattiva le notifiche dei messaggi durante le ore di riposo configurando il profilo silenzioso.',
    'android-perf': 'Measure frozen frames with Android Perfetto and inspect long main-thread spans before optimizing Compose.',
    'restart': 'systemd user registra il servizio caduto e lo riavvia dopo una pausa di dieci secondi.',
    'stall': 'Examine Fedora pressure-stall metrics to tell CPU contention from blocked I/O and memory reclaim.',
    'access': 'La dashboard privata è raggiungibile da altri dispositivi sul tailnet tramite Tailscale Serve.',
    'auth': 'The user signs in again when the web session expires. Browser password suggestions remain private.',
    'privacy': 'La query e i passaggi delle chat entrano dalla pipe in un processo isolato dalla rete, senza traffico verso servizi esterni.',
    'encryption': 'I file locali vengono cifrati con una chiave custodita fuori dalla copia. Testa l’apertura con la chiave di recupero.',
    'relevance': 'Si confronta la precisione delle risposte con un insieme di domande e giudizi di rilevanza già fissati.',
    'video': 'ffmpeg concatena i filmati consecutivi della telecamera e taglia gli estremi in base agli orari richiesti.',
    'audio': 'L’inferenza Whisper trascrive una registrazione audio locale, mantenendo lingua e riferimenti temporali.',
    'reboot': 'Roll back the Fedora kernel from the boot menu if the new version breaks Wi-Fi after a reboot.',
    'pixel': 'Sincronizza sul Pixel i file recenti tramite USB, dopo aver verificato l’identità del dispositivo.',
    'evidence': 'Usa il permalink al thread di origine e verifica il riferimento al messaggio prima di citare la conversazione.',
    'cpu': 'Il profilo energetico performance mantiene alta la frequenza della CPU a costo di consumo maggiore.',
}
QUERIES = (
    ('exact-sqlite', 'SQLITE_BUSY', 'sqlite-wal', Filters()),
    ('exact-network', 'Tailscale Serve', 'access', Filters()),
    ('exact-video', 'ffmpeg', 'video', Filters()),
    ('it-paraphrase-restore', 'Come riavere i miei dati dopo una perdita?', 'restore', Filters()),
    ('it-paraphrase-import', 'Riprendere la lettura delle aggiunte invece di ricominciare da zero', 'import', Filters()),
    ('it-paraphrase-private', 'Impedire che il contenuto venga spedito a un provider', 'privacy', Filters()),
    ('en-to-it', 'Do not count multiple versions of one request as separate', 'duplicate', Filters()),
    ('it-to-en', 'Annullare una modifica già pubblicata senza riscrivere il passato', 'git-undo', Filters()),
    ('it-to-es', 'Verificare perché la periferica esterna si scollega mentre salvo', 'ssd', Filters()),
    ('it-to-en-perf', 'Capire perché l’interfaccia Android va a scatti', 'android-perf', Filters()),
    ('project-filter', 'Come tornare a un nucleo precedente del sistema?', 'reboot', Filters(project='fedora')),
    ('date-filter', 'Collegamento alla discussione sorgente', 'evidence', Filters(after='2026-12-02', before='2026-12-03')),
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('prepare', 'lexical', 'semantic', 'hybrid'))
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--embedder', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--repeats', type=int, default=3)
    args = parser.parse_args()
    embedder = LocalEmbedder(args.embedder, args.model, measure_rss=True)
    start = perf_counter()
    if args.mode == 'prepare':
        # Exclusive fixture creation under a caller-created private directory.
        with args.db.open('xb'):
            args.db.chmod(0o600)
        with closing(sqlite3.connect(args.db)) as conn, conn:
            init_db(conn)
            for i, (name, body) in enumerate(DOCUMENTS.items(), start=1):
                upsert_prompt(conn, {'source': 'chatgpt' if i % 2 else 'codex-native-history',
                                    'source_key': name, 'conversation_id': str(UUID(int=i)),
                                    'role': 'user' if i % 3 else 'assistant', 'prompt_text': body,
                                    'metadata': {'activity_version': 1},
                                    'project_id': 'fedora' if name in {'reboot', 'cpu', 'stall', 'restart'} else None,
                                    'created_at': '2026-12-02T08:00:00Z' if i >= 25 else '2026-12-01T08:00:00Z'})
            conn.commit()
            result = refresh(conn, embedder, db=args.db)
            if result['indexed'] != len(DOCUMENTS):
                raise RuntimeError('fixture index has incomplete coverage')
            result['seconds'] = round(perf_counter() - start, 3)
    else:
        samples = []
        ranks = {}
        with closing(sqlite3.connect(args.db.absolute().as_uri() + '?mode=ro', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            if args.mode != 'lexical':
                indexed = 0
                if _has_index(conn):
                    indexed = conn.execute('''SELECT count(*) FROM prompt_vectors JOIN prompts USING(prompt_uid)
                                              WHERE recipe=?''', (embedder.recipe,)).fetchone()[0]
                if indexed != len(DOCUMENTS):
                    raise RuntimeError('fixture index has incomplete coverage')
            for _ in range(args.repeats):
                for name, query, expected, filters in QUERIES:
                    start = perf_counter()
                    hits = search(conn, query, mode=args.mode, embedder=embedder, filters=filters, limit=5)['results']
                    samples.append((perf_counter() - start) * 1000)
                    rank = next((i for i, hit in enumerate(hits, start=1) if hit['source_key'] == expected), 0)
                    if ranks.setdefault(name, rank) != rank:
                        raise RuntimeError('ranking changed across benchmark repetitions')
        result = {'mode': args.mode, 'messages': len(DOCUMENTS), 'queries': len(ranks), 'measurements': len(samples),
                  'recall_at_5': sum(rank > 0 for rank in ranks.values()) / len(ranks),
                  'mrr_at_5': statistics.mean(1 / rank if rank else 0 for rank in ranks.values()),
                  'median_ms': statistics.median(samples), 'p95_ms': statistics.quantiles(samples, n=20, method='inclusive')[18],
                  'ranks': ranks}
    result['max_rss_self_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    result['peak_embedding_rss_kib'] = embedder.peak_rss_kib
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
